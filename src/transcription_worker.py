"""
Background transcription worker for every file with sound.

The fork's own path stays the default: the ``voicebox`` provider posts the
file to a Voicebox/Whisper-compatible ``{api_url}/transcribe/file``. Two more
providers are optional and selected by ``ai.transcription.provider``:
``openai`` (any OpenAI-compatible ``/v1/audio/transcriptions`` server) and
``akou`` (akou's job API, which can label speakers).

Results are stored in messages.ocr_text, the same field as OCR, so FTS5 search
and the embedding pipeline pick transcriptions up automatically. A transcript
reads ``[Voice 12s, en, opt=<tag>] text``: ``opt`` names the provider options
the answer was made with, so the same audio (``media.content_hash``) is
transcribed once and copied to its twins only when it was made with the same
options. A transcript from before the tag existed carries none and is never
copied.

Voice notes are transcribed ahead of time (``ai.transcription.types``, default
``voice``); every other file with sound is transcribed when someone presses its
transcript button (``transcribe_now``). Chats listed in
``ai.transcription.priority_chat_ids`` drain first, in that order.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import urllib.parse
import weakref
from dataclasses import dataclass, field
from typing import Any, BinaryIO

import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# What can be transcribed
# ---------------------------------------------------------------------------

# Every media that carries sound. ``document`` counts only with an audio or
# video mime type (a .wav or .mkv sent as a file); ``animation`` never does.
TRANSCRIBABLE_TYPES = frozenset({"voice", "video_note", "audio", "video", "document"})
TRANSCRIBABLE_DOCUMENT_MIME_PREFIXES = ("audio/", "video/")
DEFAULT_TYPES = ("voice",)

# Voice notes and music are audio already and go out as stored; the rest goes
# out as its audio track alone, extracted by ffmpeg.
SENT_AS_STORED = frozenset({"voice", "audio"})

# Audio types that Whisper can handle when a file goes out as stored.
SUPPORTED_EXTENSIONS = {".ogg", ".mp3", ".wav", ".m4a", ".flac", ".opus", ".webm"}

PROVIDERS = ("voicebox", "openai", "akou")
DEFAULT_PROVIDER = "voicebox"
DEFAULT_API_URL = "http://host.docker.internal:8080"
DEFAULT_OPENAI_MODEL = "whisper-1"
AKOU_PRESETS = frozenset({"lite", "fast", "best", "fusion", "auto"})
DEFAULT_MAX_UPLOAD_MB = 500


def is_transcribable(media_type: Any, mime_type: Any, types: Any = TRANSCRIBABLE_TYPES) -> bool:
    """True when a media of ``media_type`` and ``mime_type`` is in ``types`` and carries sound."""
    if media_type not in TRANSCRIBABLE_TYPES or media_type not in types:
        return False
    if media_type == "document":
        return isinstance(mime_type, str) and mime_type.lower().startswith(TRANSCRIBABLE_DOCUMENT_MIME_PREFIXES)
    return True


# The pending query selects every eligible media whose ocr_text is still NULL,
# so a file that can never be transcribed (a zero-byte download, audio the
# service rejects, a video with no sound) would come back on every poll.
# Count failures, and after a few give the row a sentinel so the queue moves
# on. A transient outage still retries: the count is in memory.
_TRANSCRIPTION_FAILED_SENTINEL = "[transcription_failed]"
_MAX_TRANSCRIPTION_ATTEMPTS = 3

# ---------------------------------------------------------------------------
# Languages and speakers
# ---------------------------------------------------------------------------

# A language is stored as a BCP-47 tag. OpenAI's endpoint answers Whisper's
# English names ("spanish") instead; they map to their codes here. Anything
# else ("unknown") is stored as "unknown", as the fork always did.
_LANGUAGE_TAG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8})*")
# Whisper's language names (openai/whisper tokenizer.py, with its aliases).
WHISPER_LANGUAGE_CODES = {
    "english": "en", "chinese": "zh", "german": "de", "spanish": "es", "russian": "ru", "korean": "ko",
    "french": "fr", "japanese": "ja", "portuguese": "pt", "turkish": "tr", "polish": "pl", "catalan": "ca",
    "dutch": "nl", "arabic": "ar", "swedish": "sv", "italian": "it", "indonesian": "id", "hindi": "hi",
    "finnish": "fi", "vietnamese": "vi", "hebrew": "he", "ukrainian": "uk", "greek": "el", "malay": "ms",
    "czech": "cs", "romanian": "ro", "danish": "da", "hungarian": "hu", "tamil": "ta", "norwegian": "no",
    "thai": "th", "urdu": "ur", "croatian": "hr", "bulgarian": "bg", "lithuanian": "lt", "latin": "la",
    "maori": "mi", "malayalam": "ml", "welsh": "cy", "slovak": "sk", "telugu": "te", "persian": "fa",
    "latvian": "lv", "bengali": "bn", "serbian": "sr", "azerbaijani": "az", "slovenian": "sl", "kannada": "kn",
    "estonian": "et", "macedonian": "mk", "breton": "br", "basque": "eu", "icelandic": "is", "armenian": "hy",
    "nepali": "ne", "mongolian": "mn", "bosnian": "bs", "kazakh": "kk", "albanian": "sq", "swahili": "sw",
    "galician": "gl", "marathi": "mr", "punjabi": "pa", "sinhala": "si", "khmer": "km", "shona": "sn",
    "yoruba": "yo", "somali": "so", "afrikaans": "af", "occitan": "oc", "georgian": "ka", "belarusian": "be",
    "tajik": "tg", "sindhi": "sd", "gujarati": "gu", "amharic": "am", "yiddish": "yi", "lao": "lo",
    "uzbek": "uz", "faroese": "fo", "haitian creole": "ht", "pashto": "ps", "turkmen": "tk", "nynorsk": "nn",
    "maltese": "mt", "sanskrit": "sa", "luxembourgish": "lb", "myanmar": "my", "tibetan": "bo",
    "tagalog": "tl", "malagasy": "mg", "assamese": "as", "tatar": "tt", "hawaiian": "haw", "lingala": "ln",
    "hausa": "ha", "bashkir": "ba", "javanese": "jv", "sundanese": "su", "cantonese": "yue", "burmese": "my",
    "valencian": "ca", "flemish": "nl", "haitian": "ht", "letzeburgesch": "lb", "pushto": "ps",
    "panjabi": "pa", "moldavian": "ro", "moldovan": "ro", "sinhalese": "si", "castilian": "es",
    "mandarin": "zh",
}


def language_tag(value: Any) -> str | None:
    """A BCP-47 tag for ``value``: the tag itself, the code of a Whisper language name, or None."""
    if not isinstance(value, str):
        return None
    # Names first: "lao" is Whisper's name for Lao and would also pass as a tag.
    code = WHISPER_LANGUAGE_CODES.get(value.strip().lower())
    if code is not None:
        return code
    return value if len(value) <= 16 and _LANGUAGE_TAG.fullmatch(value) else None


# Speaker labels that name nobody: akou's "s?" and the OpenAI route's "unknown".
_NO_SPEAKER_LABELS = frozenset({"unknown", "none", "null"})


def real_speaker_label(label: Any) -> str | None:
    """``label`` when it names a speaker (akou's ``s0``, ``SPEAKER_01``), else None."""
    if not isinstance(label, str) or not label.strip() or "?" in label:
        return None
    return None if label.strip().lower() in _NO_SPEAKER_LABELS else label.strip()


def speaker_turns(segments: Any) -> tuple[list[dict[str, Any]], int]:
    """The segments as speaker turns, and how many real speakers they name.

    Speakers are numbered 1, 2, ... in the order they first speak, a run of
    segments by one speaker is one turn, and a segment with no real speaker
    joins the turn before it instead of showing a fake second speaker.
    """
    if not isinstance(segments, list):
        return [], 0
    numbers: dict[str, int] = {}
    turns: list[dict[str, Any]] = []
    for segment in segments:
        text = segment.get("text") if isinstance(segment, dict) else None
        if not isinstance(text, str) or not text.strip():
            continue
        label = real_speaker_label(segment.get("speaker"))
        number = numbers.setdefault(label, len(numbers) + 1) if label else None
        if turns and (number is None or turns[-1]["speaker"] == number):
            turns[-1]["text"] += " " + text.strip()
        else:
            turns.append({"speaker": number, "text": text.strip()})
    return turns, len(numbers)


# ---------------------------------------------------------------------------
# The stored transcript and its options tag
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"^\[Voice[^\]]*\bopt=([0-9a-f]{12})\]")
_SPEAKERS_RE = re.compile(r"^\[Voice[^\]]*\b\d+ speakers?\b[^\]]*\]")


def options_tag(options: dict[str, Any]) -> str:
    """12 hex characters naming a request's options in a canonical form."""
    canonical = json.dumps(options, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def is_transcript(ocr_text: Any) -> bool:
    """True when ``ocr_text`` holds a transcript (or the worker's failure sentinel), not OCR or a translation."""
    return isinstance(ocr_text, str) and (ocr_text.startswith("[Voice") or ocr_text == _TRANSCRIPTION_FAILED_SENTINEL)


def transcript_tag(ocr_text: Any) -> str | None:
    """The options tag a stored transcript was made with; None for an untagged (older) one."""
    if not isinstance(ocr_text, str):
        return None
    match = _TAG_RE.match(ocr_text)
    return match.group(1) if match else None


def copyable(ocr_text: Any, tag: str, *, diarize: bool) -> bool:
    """True when a twin's transcript may be copied for a request whose options give ``tag``.

    The answer must have been made with the same options; one asked to label
    speakers that names no speaker is never copied.
    """
    if transcript_tag(ocr_text) != tag:
        return False
    return not diarize or bool(_SPEAKERS_RE.match(ocr_text))


@dataclass(frozen=True)
class TranscriptResult:
    """One provider answer, already normalized."""

    text: str
    language: str | None = None
    duration: float | None = None
    segments: list[dict[str, Any]] = field(default_factory=list)


def format_transcript(result: TranscriptResult, tag: str, *, diarize: bool) -> str:
    """The ocr_text a result is stored as."""
    text = (result.text or "").strip()
    speakers = 0
    if diarize:
        turns, speakers = speaker_turns(result.segments)
        if speakers > 1:
            text = "\n".join(
                f"Speaker {t['speaker']}: {t['text']}" if t["speaker"] else t["text"] for t in turns
            )
    if not text:
        return f"[Voice: no speech detected, opt={tag}]"
    parts = [f"{result.duration or 0:.0f}s", result.language or "unknown"]
    if speakers:
        parts.append(f"{speakers} speaker{'s' if speakers > 1 else ''}")
    parts.append(f"opt={tag}")
    return f"[Voice {', '.join(parts)}] {text}"


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _parse_types(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, str) or not raw.strip():
        return DEFAULT_TYPES
    wanted = tuple(sorted({p.strip().lower() for p in raw.split(",") if p.strip().lower() in TRANSCRIBABLE_TYPES}))
    return wanted or DEFAULT_TYPES


def _parse_chat_ids(raw: Any) -> tuple[int, ...]:
    """Comma-separated chat ids, in order, repeats and non-numbers dropped."""
    ids: list[int] = []
    for part in (raw or "").split(",") if isinstance(raw, str) else ():
        try:
            value = int(part.strip())
        except ValueError:
            continue
        if value not in ids:
            ids.append(value)
    return tuple(ids)


def _parse_number(raw: Any, default: float, cast=float):
    try:
        return cast(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class TranscriptionSettings:
    """``ai.transcription.*`` from app_settings, validated."""

    enabled: bool = True
    provider: str = DEFAULT_PROVIDER
    api_url: str = DEFAULT_API_URL
    api_key: str = ""
    model: str = ""
    preset: str = "auto"
    language: str = ""
    diarize: bool = False
    types: tuple[str, ...] = DEFAULT_TYPES
    priority_chat_ids: tuple[int, ...] = ()
    max_upload_mb: int = DEFAULT_MAX_UPLOAD_MB
    rate_limit: float = 2.0
    batch_size: int = 50

    @classmethod
    def from_settings(cls, settings: dict[str, str]) -> TranscriptionSettings:
        def get(name: str) -> str:
            value = settings.get(f"ai.transcription.{name}", "")
            return value.strip() if isinstance(value, str) else ""

        provider = get("provider").lower() or DEFAULT_PROVIDER
        if provider not in PROVIDERS:
            logger.warning("ai.transcription.provider %r is unknown; using %s", provider, DEFAULT_PROVIDER)
            provider = DEFAULT_PROVIDER
        preset = get("preset").lower() or "auto"
        return cls(
            enabled=(get("enabled") or "true") == "true",
            provider=provider,
            api_url=(get("api_url") or DEFAULT_API_URL).rstrip("/"),
            api_key=get("api_key"),
            model=get("model"),
            preset=preset if preset in AKOU_PRESETS else "auto",
            language=get("language"),
            diarize=get("diarize") == "true",
            types=_parse_types(get("types")),
            priority_chat_ids=_parse_chat_ids(get("priority_chat_ids")),
            max_upload_mb=max(0, _parse_number(get("max_upload_mb"), DEFAULT_MAX_UPLOAD_MB, int)),
            rate_limit=_parse_number(get("rate_limit"), 2.0),
            batch_size=max(1, _parse_number(get("batch_size"), 50, int)),
        )

    @property
    def diarizes(self) -> bool:
        """Whether speaker labels are asked for: only akou's job API takes the option."""
        return self.diarize and self.provider == "akou"

    def request_options(self) -> dict[str, Any]:
        """Every option the answer depends on; the base of the stored ``opt=`` tag."""
        host = urllib.parse.urlsplit(self.api_url).netloc.lower()
        if self.provider == "akou":
            return {
                "provider": "akou", "host": host, "preset": self.preset,
                "language": self.language or "auto", "diarize": self.diarizes,
            }
        if self.provider == "openai":
            return {
                "provider": "openai", "host": host, "model": self.model or DEFAULT_OPENAI_MODEL,
                "language": self.language or "auto",
            }
        # Voicebox gets the file and nothing else, as it always did.
        return {"provider": "voicebox", "host": host}

    @property
    def tag(self) -> str:
        return options_tag(self.request_options())


# ---------------------------------------------------------------------------
# Errors and HTTP
# ---------------------------------------------------------------------------


class TranscriptionError(Exception):
    """A request that failed. ``reason`` is safe to log (no URL, no key).

    ``permanent``: an answer about this file, retrying it is pointless.
    ``setup``: a refusal about the server or its configuration (a wrong key,
    a missing route, a rate limit); every other file would get the same, so
    the cycle ends and nothing is marked failed.
    """

    def __init__(self, reason: str, *, permanent: bool = False, setup: bool = False, status: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.permanent = permanent
        self.setup = setup
        self.status = status


_SETUP_STATUSES = frozenset({401, 402, 403, 404, 429})


def _check(response: httpx.Response) -> None:
    """Raise for a non-2xx answer, classified per ``TranscriptionError``."""
    status = response.status_code
    if status < 300:
        return
    if status in _SETUP_STATUSES:
        raise TranscriptionError(f"HTTP {status}", setup=True, status=status)
    if 300 <= status < 500:
        # 4xx: this file will be refused again however often it is sent.
        # 3xx lands here too: redirects are never followed, the key would go along.
        raise TranscriptionError(f"HTTP {status}", permanent=status >= 400, status=status)
    raise TranscriptionError(f"HTTP {status}", status=status)


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        raise TranscriptionError("invalid_json") from None
    if not isinstance(payload, dict):
        raise TranscriptionError("invalid_json")
    return payload


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _segments(raw: Any, *, start: str, end: str) -> list[dict[str, Any]]:
    return [
        {
            "s": _number(seg.get(start)),
            "e": _number(seg.get(end)),
            "text": seg.get("text") if isinstance(seg.get("text"), str) else "",
            "speaker": seg.get("speaker") if isinstance(seg.get("speaker"), str) else None,
        }
        for seg in _dicts(raw)
    ]


def _headers(cfg: TranscriptionSettings) -> dict[str, str]:
    return {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key and cfg.provider != "voicebox" else {}


async def _post(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    try:
        return await client.post(url, follow_redirects=False, **kwargs)
    except httpx.HTTPError as e:
        # The exception string carries the URL: log the class name only.
        raise TranscriptionError(type(e).__name__) from None


async def _get(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    try:
        return await client.get(url, follow_redirects=False, **kwargs)
    except httpx.HTTPError as e:
        raise TranscriptionError(type(e).__name__) from None


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


async def _voicebox_transcribe(
    client: httpx.AsyncClient, cfg: TranscriptionSettings, upload: BinaryIO, filename: str
) -> TranscriptResult:
    """The fork's default: ``POST {api_url}/transcribe/file`` with the file only."""
    files = {"file": (filename, upload, "audio/ogg")}
    response = await _post(client, f"{cfg.api_url}/transcribe/file", files=files)
    _check(response)
    data = _json(response)
    text = data.get("text")
    language = data.get("language")
    return TranscriptResult(
        text=text.strip() if isinstance(text, str) else "",
        language=language_tag(language) or (language if isinstance(language, str) and language else None),
        duration=_number(data.get("duration")),
        segments=_segments(data.get("segments"), start="start", end="end"),
    )


async def _openai_transcribe(
    client: httpx.AsyncClient, cfg: TranscriptionSettings, upload: BinaryIO, filename: str
) -> TranscriptResult:
    """Any OpenAI-compatible server: ``POST {api_url}/v1/audio/transcriptions``, ``verbose_json``.

    A server that refuses ``verbose_json`` with a 400 (OpenAI's gpt-4o
    transcribe models take only ``json``) is asked once more for ``json``.
    """
    base = cfg.api_url[:-3] if cfg.api_url.endswith("/v1") else cfg.api_url
    url = f"{base}/v1/audio/transcriptions"
    data: dict[str, Any] = {"model": cfg.model or DEFAULT_OPENAI_MODEL, "response_format": "verbose_json"}
    if cfg.language:
        data["language"] = cfg.language
    response = await _post(
        client, url, headers=_headers(cfg), data=data,
        files={"file": (filename, upload, "application/octet-stream")},
    )
    if response.status_code == 400:
        upload.seek(0)
        response = await _post(
            client, url, headers=_headers(cfg), data={**data, "response_format": "json"},
            files={"file": (filename, upload, "application/octet-stream")},
        )
    _check(response)
    payload = _json(response)
    text = payload.get("text")
    return TranscriptResult(
        text=text.strip() if isinstance(text, str) else "",
        language=language_tag(payload.get("language")),
        duration=_number(payload.get("duration")),
        segments=_segments(payload.get("segments"), start="start", end="end"),
    )


def akou_attempt_key(audio_hash: str, earlier_attempts: int, options: dict[str, Any]) -> str:
    """The ``Idempotency-Key`` of one akou submit: ``<sha256>.<options>``, then ``.<n>`` on a retry.

    akou answers the same job for the same key whatever options the repeat
    sends, so the key names the options too: the same audio asked with
    speakers on, another preset or another language gets a new job instead
    of the old answer. A failed job would come back on every retry, so each
    later attempt names a new one.
    """
    key = f"{audio_hash}.{options_tag(options)}"
    return key if earlier_attempts <= 0 else f"{key}.{earlier_attempts}"


def akou_options_disagree(job: dict[str, Any], options: dict[str, Any]) -> bool:
    """True when akou's job names other options than the request sent.

    ``auto`` is accepted whatever preset akou resolved it to; an answer that
    carries neither field (an older akou) never disagrees.
    """
    answered = job.get("diarize")
    if isinstance(answered, str):
        answered = answered.strip().lower() == "true"
    if isinstance(answered, bool) and answered != bool(options["diarize"]):
        return True
    preset = job.get("preset")
    return options["preset"] != "auto" and isinstance(preset, str) and preset != options["preset"]


def _akou_flat(job: dict[str, Any]) -> dict[str, Any]:
    """A job answer flat: the nested ``result`` beside ``job_id`` and ``status``."""
    result = job.get("result")
    flat = dict(result) if isinstance(result, dict) else {}
    flat["job_id"] = job.get("id") if isinstance(job.get("id"), str) else job.get("job_id")
    flat["status"] = job.get("status")
    return flat


def _akou_result(data: dict[str, Any]) -> TranscriptResult:
    return TranscriptResult(
        text=data["text"].strip(),
        language=language_tag(data.get("language")),
        duration=_number(data.get("duration_s")),
        segments=_segments(data.get("segments"), start="s", end="e"),
    )


class AkouJob:
    """akou's job API: submit once, then read the job until it ends."""

    def __init__(self, client: httpx.AsyncClient, cfg: TranscriptionSettings):
        self.client = client
        self.cfg = cfg
        self.options = cfg.request_options()

    def _job_url(self, job_id: str, suffix: str = "") -> str:
        return f"{self.cfg.api_url}/v1/jobs/{urllib.parse.quote(job_id, safe='')}{suffix}"

    async def submit(
        self, upload: BinaryIO, filename: str, *, audio_hash: str, content_hash: str, earlier_attempts: int
    ) -> tuple[str, TranscriptResult | None]:
        """``POST /v1/jobs``; the job id and its result when it is done already."""
        data = {
            "preset": self.options["preset"],
            "language": self.options["language"],
            # Always stated: the archive's setting must win over a server default.
            "diarize": "true" if self.options["diarize"] else "false",
            "metadata": json.dumps({"content_hash": content_hash}),
        }
        response = await _post(
            self.client, f"{self.cfg.api_url}/v1/jobs",
            headers={**_headers(self.cfg), "Idempotency-Key": akou_attempt_key(audio_hash, earlier_attempts, self.options)},
            data=data, files={"file": (filename, upload, "application/octet-stream")},
        )
        _check(response)
        return await self._outcome(_json(response))

    async def poll(self, job_id: str) -> TranscriptResult | None:
        """``GET /v1/jobs/{id}``: the result when the job is done, None while it is open."""
        response = await _get(self.client, self._job_url(job_id), headers=_headers(self.cfg))
        if response.status_code == 404:
            # Gone (retention, a restart of a server without storage): resubmit.
            raise TranscriptionError("job_not_found", status=404)
        _check(response)
        return (await self._outcome(_json(response)))[1]

    async def _outcome(self, job: dict[str, Any]) -> tuple[str, TranscriptResult | None]:
        data = _akou_flat(job)
        job_id = data.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise TranscriptionError("invalid_job", permanent=True)
        if akou_options_disagree(job, self.options):
            # An old job under a reused key, made with other options: storing it
            # would label an undiarized answer as diarized, or one preset's as another's.
            raise TranscriptionError("options_mismatch", permanent=True)
        status = data.get("status")
        if status in ("failed", "cancelled"):
            raise TranscriptionError(f"job_{status}", permanent=True)
        if status != "done":
            return job_id, None
        if not isinstance(data.get("text"), str):
            response = await _get(self.client, self._job_url(job_id, "/result"), headers=_headers(self.cfg))
            _check(response)
            data = {**_json(response), "status": "done"}
            if not isinstance(data.get("text"), str):
                raise TranscriptionError("invalid_result", permanent=True)
        return job_id, _akou_result(data)


# ---------------------------------------------------------------------------
# Media tools: ffprobe and ffmpeg
# ---------------------------------------------------------------------------

FFPROBE_TIMEOUT_SECONDS = 30
EXTRACT_TIMEOUT_SECONDS = 900
MEDIA_TOOL_SLOTS = 2
_tool_slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()
_warned: set[str] = set()


def _media_tool_slot() -> asyncio.Semaphore:
    """At most two ffprobe/ffmpeg runs at once per event loop, so a burst of videos keeps executor threads free."""
    loop = asyncio.get_running_loop()
    slot = _tool_slots.get(loop)
    if slot is None:
        slot = _tool_slots[loop] = asyncio.Semaphore(MEDIA_TOOL_SLOTS)
    return slot


def _warn_once(tool: str, message: str) -> None:
    if tool in _warned:
        logger.debug(message)
    else:
        _warned.add(tool)
        logger.warning(message)


def _run_ffprobe(path: str) -> bool | None:
    """True/False: the file has an audio stream; None when ffprobe cannot tell. No shell, fixed argv."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", "-i", path],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=FFPROBE_TIMEOUT_SECONDS, check=False,
    )
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout or b"{}")
    except ValueError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("streams"), list):
        return None
    return any(s.get("codec_type") == "audio" for s in _dicts(payload["streams"]))


async def has_audio_track(path: str) -> bool | None:
    """``_run_ffprobe`` off the event loop. None means unknown: the caller sends the file anyway."""
    try:
        async with _media_tool_slot():
            found = await asyncio.to_thread(_run_ffprobe, path)
        reason = "failed"
    except FileNotFoundError:
        found, reason = None, "not installed"
    except (OSError, subprocess.SubprocessError) as e:
        found, reason = None, type(e).__name__
    if found is None:
        _warn_once("ffprobe", f"Transcription: ffprobe {reason}; sending the file without the audio check")
    return found


def _run_extract(path: str, dest: str) -> bool:
    """ffmpeg writes the audio track of ``path`` to ``dest`` as 16 kHz mono Opus; bit-exact on reruns."""
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-y", "-i", path, "-vn", "-sn", "-dn",
            "-ac", "1", "-ar", "16000", "-c:a", "libopus",
            "-fflags", "+bitexact", "-flags:a", "+bitexact", "-f", "ogg", dest,
        ],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=EXTRACT_TIMEOUT_SECONDS, check=False,
    )
    return result.returncode == 0 and os.path.getsize(dest) > 0


async def extract_audio(path: str) -> str | None:
    """The audio track of ``path`` in a temporary ``.ogg``, or None to send the stored file. The caller deletes it."""
    fd, dest = tempfile.mkstemp(prefix="transcription-", suffix=".ogg")
    os.close(fd)
    kept = False
    try:
        try:
            async with _media_tool_slot():
                extracted = await asyncio.to_thread(_run_extract, path, dest)
            if extracted:
                kept = True
                return dest
            reason = "failed"
        except FileNotFoundError:
            reason = "not installed"
        except (OSError, subprocess.SubprocessError) as e:
            reason = type(e).__name__
        _warn_once("ffmpeg", f"Transcription: ffmpeg {reason}; sending the stored file instead of its audio track")
        return None
    finally:
        # Also on cancellation, which none of the handlers above catch.
        if not kept:
            _remove(dest)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# The worker
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """What one attempt did: ``done``, ``copied``, ``pending`` (an akou job still open),
    ``failed`` (counted towards the sentinel), ``retry`` (transient) or ``refused`` (setup; end the cycle)."""

    status: str
    text: str | None = None
    reason: str = ""


class TranscriptionWorker:
    """Async background worker that transcribes files with sound."""

    def __init__(self, db, config):
        self.db = db
        self.config = config
        self._task: asyncio.Task | None = None
        self._running = False
        self._failure_counts: dict[tuple[int, int], int] = {}
        # akou jobs still open, by message: (job id, options tag, item), read back
        # instead of uploading again, also for a pressed file outside the drain's
        # types. In memory only: after a restart the same Idempotency-Key names
        # the same job.
        self._akou_jobs: dict[tuple[int, int], tuple[str, str, dict]] = {}

    async def start(self):
        """Start the background worker loop."""
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("Transcription worker started (poll=%ds)", self.config.ocr_poll_interval)

    async def stop(self):
        """Stop the background worker."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Transcription worker stopped")

    async def _get_config(self) -> TranscriptionSettings:
        """Read transcription config from app_settings."""
        return TranscriptionSettings.from_settings(await self.db.get_all_settings())

    async def _loop(self):
        """Main worker loop: drains the queue every poll interval."""
        while self._running:
            try:
                await self._process_cycle()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Transcription worker cycle error: {e}")
            await asyncio.sleep(self.config.ocr_poll_interval)

    async def _process_cycle(self):
        """One cycle: find media needing a transcript ahead of time and process them."""
        # Check global feature flag from DB (None/missing → treat as disabled)
        if await self.db.get_setting("feature.transcription") != "true":
            return
        cfg = await self._get_config()
        if not cfg.enabled or not cfg.api_url:
            return

        delay = 1.0 / cfg.rate_limit if cfg.rate_limit > 0 else 1.0
        queued = await self.db.get_messages_needing_transcription(
            limit=cfg.batch_size, types=cfg.types, priority_chat_ids=cfg.priority_chat_ids
        )
        # Open akou jobs first (a press may have started one for a type the
        # drain does not take), then the queue without them.
        open_items = [job[2] for job in self._akou_jobs.values()] if cfg.provider == "akou" else []
        open_keys = set(self._akou_jobs) if open_items else set()
        pending = open_items + [i for i in queued if (i["chat_id"], i["message_id"]) not in open_keys]
        if not pending:
            return

        counts: dict[str, int] = {}
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=30.0)) as client:
            for item in pending:
                if not self._running:
                    break
                outcome = await self._process_one(client, item, cfg)
                counts[outcome.status] = counts.get(outcome.status, 0) + 1
                if outcome.status == "refused":
                    # A wrong key or a missing route: every other file gets the same.
                    logger.warning("Transcription server refused (%s); ending this cycle", outcome.reason)
                    break
                if outcome.status != "copied":
                    await asyncio.sleep(delay)

        done = counts.get("done", 0) + counts.get("copied", 0)
        if done or counts.get("failed"):
            logger.info(
                "Transcription worker: %d done, %d copied, %d pending, %d failed of %d",
                counts.get("done", 0), counts.get("copied", 0), counts.get("pending", 0),
                counts.get("failed", 0), len(pending),
            )

    def _resolve_path(self, file_path: str) -> str | None:
        """Resolve media file path, handling old /home/dgx/ paths."""
        if not file_path:
            return None
        if not os.path.isabs(file_path):
            abs_path = os.path.join(self.config.backup_path, file_path)
        else:
            abs_path = file_path
        # Fallback: extract relative media/ subpath from old absolute paths
        if not os.path.exists(abs_path) and "/media/" in file_path:
            rel = file_path[file_path.index("/media/") + 1:]
            abs_path = os.path.join(self.config.backup_path, rel)
        return abs_path if os.path.exists(abs_path) else None

    async def _mark_failed(self, item: dict, reason: str) -> None:
        """Count a failure and, once it is clearly permanent, stop re-queuing the row."""
        key = (item["chat_id"], item["message_id"])
        self._failure_counts[key] = self._failure_counts.get(key, 0) + 1
        if self._failure_counts[key] >= _MAX_TRANSCRIPTION_ATTEMPTS:
            await self.db.update_ocr_text(item["chat_id"], item["message_id"], _TRANSCRIPTION_FAILED_SENTINEL)
            self._failure_counts.pop(key, None)
            self._akou_jobs.pop(key, None)
            logger.info(
                "Transcription: marked as failed after %d attempts (%s): chat=%s msg=%s",
                _MAX_TRANSCRIPTION_ATTEMPTS, reason, key[0], key[1],
            )

    async def _fail(self, item: dict, reason: str) -> Outcome:
        await self._mark_failed(item, reason)
        return Outcome("failed", reason=reason)

    async def _copy_twin(self, item: dict, cfg: TranscriptionSettings) -> str | None:
        """A twin's transcript of the same audio made with the same options, stored for this message."""
        content_hash = item.get("content_hash")
        if not isinstance(content_hash, str) or not content_hash:
            return None
        found = await self.db.find_transcript_by_content_hash(
            content_hash, cfg.tag, exclude=(item["chat_id"], item["message_id"])
        )
        if not found or not copyable(found, cfg.tag, diarize=cfg.diarizes):
            return None
        await self.db.update_ocr_text(item["chat_id"], item["message_id"], found)
        return found

    async def _process_one(
        self, client: httpx.AsyncClient, item: dict, cfg: TranscriptionSettings, *, allow_copy: bool = True
    ) -> Outcome:
        """Transcribe one media: copy a twin, or prepare the upload and ask the provider."""
        if allow_copy:
            copied = await self._copy_twin(item, cfg)
            if copied is not None:
                return Outcome("copied", text=copied)

        key = (item["chat_id"], item["message_id"])
        open_job = self._akou_jobs.get(key)
        if cfg.provider == "akou" and open_job and open_job[1] == cfg.tag:
            return await self._poll_akou(client, item, cfg, open_job[0])

        abs_path = self._resolve_path(item.get("file_path"))
        if not abs_path:
            return await self._fail(item, "file missing")
        # An interrupted download can leave a zero-byte file that the DB still
        # reports as complete; the service can only refuse it.
        if os.path.getsize(abs_path) == 0:
            return await self._fail(item, "empty file")

        media_type = item.get("type") or "voice"
        ext = os.path.splitext(abs_path)[1].lower()
        if media_type not in SENT_AS_STORED and await has_audio_track(abs_path) is False:
            # A video with no sound is never uploaded.
            await self.db.update_ocr_text(item["chat_id"], item["message_id"], _TRANSCRIPTION_FAILED_SENTINEL)
            return Outcome("failed", reason="no audio track")

        limit = cfg.max_upload_mb * 1024 * 1024 if cfg.max_upload_mb > 0 else None
        over_limit = limit is not None and os.path.getsize(abs_path) > limit
        # A voice note or music file in a container Whisper cannot read, or over
        # the limit, goes out as its audio track too: Opus is a fraction of it.
        extract = media_type not in SENT_AS_STORED or ext not in SUPPORTED_EXTENSIONS or over_limit
        extracted = await extract_audio(abs_path) if extract else None
        try:
            upload_path = extracted or abs_path
            if limit is not None and os.path.getsize(upload_path) > limit:
                return await self._fail(item, "too large")
            stem = os.path.splitext(os.path.basename(abs_path))[0]
            filename = f"{stem}.ogg" if extracted else os.path.basename(abs_path)
            with open(upload_path, "rb") as upload:
                return await self._send(client, item, cfg, upload, filename, upload_path)
        except OSError as e:
            return await self._fail(item, type(e).__name__)
        finally:
            if extracted:
                _remove(extracted)

    async def _send(
        self, client: httpx.AsyncClient, item: dict, cfg: TranscriptionSettings,
        upload: BinaryIO, filename: str, upload_path: str,
    ) -> Outcome:
        key = (item["chat_id"], item["message_id"])
        try:
            if cfg.provider == "akou":
                audio_hash = await asyncio.to_thread(_file_sha256, upload_path)
                content_hash = item.get("content_hash") or audio_hash
                job_id, result = await AkouJob(client, cfg).submit(
                    upload, filename, audio_hash=audio_hash, content_hash=content_hash,
                    earlier_attempts=self._failure_counts.get(key, 0),
                )
                if result is None:
                    self._akou_jobs[key] = (job_id, cfg.tag, item)
                    return Outcome("pending")
            elif cfg.provider == "openai":
                result = await _openai_transcribe(client, cfg, upload, filename)
            else:
                result = await _voicebox_transcribe(client, cfg, upload, filename)
        except TranscriptionError as e:
            return await self._error(item, e)
        return await self._store(item, cfg, result)

    async def _poll_akou(self, client: httpx.AsyncClient, item: dict, cfg: TranscriptionSettings, job_id: str) -> Outcome:
        key = (item["chat_id"], item["message_id"])
        try:
            result = await AkouJob(client, cfg).poll(job_id)
        except TranscriptionError as e:
            if e.status == 404:
                self._akou_jobs.pop(key, None)
                return Outcome("retry", reason=e.reason)
            return await self._error(item, e)
        if result is None:
            return Outcome("pending")
        return await self._store(item, cfg, result)

    async def _error(self, item: dict, e: TranscriptionError) -> Outcome:
        logger.warning("Transcription request failed (%s)", e.reason)
        if e.setup:
            return Outcome("refused", reason=e.reason)
        if e.permanent:
            self._akou_jobs.pop((item["chat_id"], item["message_id"]), None)
            return await self._fail(item, e.reason)
        return Outcome("retry", reason=e.reason)

    async def _store(self, item: dict, cfg: TranscriptionSettings, result: TranscriptResult) -> Outcome:
        key = (item["chat_id"], item["message_id"])
        self._akou_jobs.pop(key, None)
        self._failure_counts.pop(key, None)
        text = format_transcript(result, cfg.tag, diarize=cfg.diarizes)
        await self.db.update_ocr_text(item["chat_id"], item["message_id"], text)
        return Outcome("done", text=text)

    async def transcribe_now(self, item: dict, *, wait_seconds: float = 120.0) -> Outcome:
        """Transcribe one media at once, for the transcript button.

        ``item`` carries ``chat_id``, ``message_id``, ``file_path``, ``type``,
        ``mime_type``, ``content_hash`` and ``ocr_text``. A press on a message
        that already holds a transcript asks the server again instead of
        copying a twin. An akou job is read back until it ends or
        ``wait_seconds`` pass; then it is left to the worker, which reads the
        same job on its next cycle.
        """
        cfg = await self._get_config()
        if not cfg.api_url:
            return Outcome("refused", reason="no transcription URL configured")
        has_transcript = isinstance(item.get("ocr_text"), str) and item["ocr_text"].startswith("[Voice")
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=30.0)) as client:
            outcome = await self._process_one(client, item, cfg, allow_copy=not has_transcript)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait_seconds
            while outcome.status == "pending" and loop.time() < deadline:
                await asyncio.sleep(2.0)
                outcome = await self._process_one(client, item, cfg, allow_copy=False)
        return outcome
