"""Transcription on top of the fork's own worker: every file with sound, priority
chats, one transcript per audio, speaker labels, and a provider choice.

Voicebox (``/transcribe/file``) stays the default provider; ``openai`` and
``akou`` are opt-in. A transcript records the options it was made with
(``opt=<tag>`` in its prefix) and is copied to the same audio elsewhere only
when the options match.
"""

import json
import shutil
import subprocess
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import update

from src.db.adapter import DatabaseAdapter
from src.db.base import DatabaseManager
from src.db.models import Media
from src.transcription_worker import (
    _TRANSCRIPTION_FAILED_SENTINEL,
    TranscriptionSettings,
    TranscriptionWorker,
    TranscriptResult,
    akou_attempt_key,
    copyable,
    extract_audio,
    format_transcript,
    has_audio_track,
    is_transcribable,
    is_transcript,
    language_tag,
    speaker_turns,
    transcript_tag,
)

# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------


class TestWhatHasSound:
    def test_every_media_with_sound_qualifies(self):
        for media_type in ("voice", "video_note", "audio", "video"):
            assert is_transcribable(media_type, None)
        assert is_transcribable("document", "audio/x-wav")
        assert is_transcribable("document", "VIDEO/x-matroska")

    def test_silent_kinds_do_not(self):
        assert not is_transcribable("animation", "video/mp4")
        assert not is_transcribable("photo", "image/jpeg")
        assert not is_transcribable("document", "application/pdf")
        assert not is_transcribable("document", None)

    def test_types_narrow_the_set(self):
        assert is_transcribable("voice", None, ("voice",))
        assert not is_transcribable("video", None, ("voice",))


class TestSettings:
    def test_defaults_keep_todays_behaviour(self):
        cfg = TranscriptionSettings.from_settings({})
        assert cfg.provider == "voicebox"
        assert cfg.api_url == "http://host.docker.internal:8080"
        assert cfg.types == ("voice",)
        assert cfg.priority_chat_ids == ()
        assert not cfg.diarizes

    def test_unknown_provider_falls_back_to_voicebox(self):
        assert TranscriptionSettings.from_settings({"ai.transcription.provider": "nope"}).provider == "voicebox"

    def test_lists_are_parsed_in_order_without_junk(self):
        cfg = TranscriptionSettings.from_settings({
            "ai.transcription.types": "video, voice, animation, bogus",
            "ai.transcription.priority_chat_ids": "-1003, 7, x, -1003, 5",
            "ai.transcription.max_upload_mb": "-4",
        })
        assert cfg.types == ("video", "voice")
        assert cfg.priority_chat_ids == (-1003, 7, 5)
        assert cfg.max_upload_mb == 0

    def test_diarize_only_reaches_akou(self):
        on = {"ai.transcription.diarize": "true"}
        assert not TranscriptionSettings.from_settings(on).diarizes
        assert TranscriptionSettings.from_settings({**on, "ai.transcription.provider": "akou"}).diarizes


class TestOptionsTag:
    def test_every_option_the_answer_depends_on_changes_the_tag(self):
        base = {"ai.transcription.provider": "openai", "ai.transcription.api_url": "http://a:1"}
        tags = {
            TranscriptionSettings.from_settings(base).tag,
            TranscriptionSettings.from_settings({**base, "ai.transcription.model": "large-v3"}).tag,
            TranscriptionSettings.from_settings({**base, "ai.transcription.language": "tl"}).tag,
            TranscriptionSettings.from_settings({**base, "ai.transcription.api_url": "http://b:1"}).tag,
            TranscriptionSettings.from_settings({**base, "ai.transcription.provider": "voicebox"}).tag,
        }
        assert len(tags) == 5

    def test_akou_tag_names_preset_and_speakers(self):
        akou = {"ai.transcription.provider": "akou"}
        plain = TranscriptionSettings.from_settings(akou).tag
        assert TranscriptionSettings.from_settings({**akou, "ai.transcription.diarize": "true"}).tag != plain
        assert TranscriptionSettings.from_settings({**akou, "ai.transcription.preset": "best"}).tag != plain

    def test_voicebox_sends_no_language_so_it_does_not_count(self):
        a = TranscriptionSettings.from_settings({})
        b = TranscriptionSettings.from_settings({"ai.transcription.language": "en"})
        assert a.tag == b.tag


class TestStoredTranscript:
    def test_format_and_tag_round_trip(self):
        text = format_transcript(TranscriptResult(text=" hi ", language="en", duration=12.4), "a" * 12, diarize=False)
        assert text == f"[Voice 12s, en, opt={'a' * 12}] hi"
        assert transcript_tag(text) == "a" * 12
        assert is_transcript(text)
        assert transcript_tag("[Voice 12s, en] older") is None

    def test_no_speech(self):
        text = format_transcript(TranscriptResult(text="  "), "b" * 12, diarize=False)
        assert text.startswith("[Voice: no speech detected")
        assert transcript_tag(text) == "b" * 12

    def test_speaker_turns_label_more_than_one_speaker(self):
        segments = [
            {"text": "hello", "speaker": "s0"},
            {"text": "there", "speaker": "s0"},
            {"text": "hm", "speaker": "s?"},  # names nobody: joins the turn before it
            {"text": "hi back", "speaker": "s1"},
        ]
        text = format_transcript(TranscriptResult(text="x", segments=segments), "c" * 12, diarize=True)
        assert "2 speakers" in text
        assert text.endswith("] Speaker 1: hello there hm\nSpeaker 2: hi back")

    def test_one_speaker_stays_plain(self):
        turns, speakers = speaker_turns([{"text": "a", "speaker": "s0"}, {"text": "b", "speaker": "unknown"}])
        assert speakers == 1 and len(turns) == 1
        text = format_transcript(
            TranscriptResult(text="a b", segments=[{"text": "a b", "speaker": "s0"}]), "d" * 12, diarize=True
        )
        assert text.endswith("] a b") and "1 speaker" in text

    def test_copy_rule(self):
        tag = "e" * 12
        plain = format_transcript(TranscriptResult(text="x"), tag, diarize=False)
        assert copyable(plain, tag, diarize=False)
        assert not copyable(plain, "f" * 12, diarize=False)
        assert not copyable("[Voice 3s, en] untagged", tag, diarize=False)
        # Speakers were asked for but the answer names none: never copied.
        assert not copyable(plain, tag, diarize=True)
        labelled = format_transcript(
            TranscriptResult(text="x", segments=[{"text": "x", "speaker": "s0"}]), tag, diarize=True
        )
        assert copyable(labelled, tag, diarize=True)

    def test_language_names_become_codes(self):
        assert language_tag("Spanish") == "es"
        assert language_tag("pt-BR") == "pt-BR"
        assert language_tag("unknown") is None
        assert language_tag(None) is None


# ---------------------------------------------------------------------------
# The worker against fake providers
# ---------------------------------------------------------------------------


def _worker(tmp_path, *, twin=None):
    db = SimpleNamespace(
        update_ocr_text=AsyncMock(),
        find_transcript_by_content_hash=AsyncMock(return_value=twin),
    )
    config = SimpleNamespace(backup_path=str(tmp_path), ocr_poll_interval=60)
    return TranscriptionWorker(db, config), db


def _voice(tmp_path, **extra):
    path = tmp_path / "voice.ogg"
    path.write_bytes(b"OggS fake audio")
    return {"chat_id": 9, "message_id": 3, "file_path": str(path), "type": "voice", **extra}


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestVoiceboxDefault:
    @pytest.mark.asyncio
    async def test_the_fork_endpoint_is_used_and_tagged(self, tmp_path):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"text": "hola", "language": "es", "duration": 4})

        worker, db = _worker(tmp_path)
        cfg = TranscriptionSettings(api_url="http://vb:8080")
        async with _client(handler) as client:
            outcome = await worker._process_one(client, _voice(tmp_path), cfg)
        assert outcome.status == "done"
        assert seen[0].url.path == "/transcribe/file"
        assert "authorization" not in seen[0].headers
        db.update_ocr_text.assert_awaited_once_with(9, 3, f"[Voice 4s, es, opt={cfg.tag}] hola")


class TestSameAudioOnce:
    @pytest.mark.asyncio
    async def test_a_twin_made_with_the_same_options_is_copied_without_a_request(self, tmp_path):
        cfg = TranscriptionSettings(api_url="http://vb:8080")
        twin = f"[Voice 4s, es, opt={cfg.tag}] hola"
        worker, db = _worker(tmp_path, twin=twin)

        def handler(request):
            raise AssertionError("no request expected")

        async with _client(handler) as client:
            outcome = await worker._process_one(client, _voice(tmp_path, content_hash="h" * 64), cfg)
        assert outcome.status == "copied"
        db.find_transcript_by_content_hash.assert_awaited_once_with("h" * 64, cfg.tag, exclude=(9, 3))
        db.update_ocr_text.assert_awaited_once_with(9, 3, twin)

    @pytest.mark.asyncio
    async def test_a_twin_with_other_options_is_not_copied(self, tmp_path):
        cfg = TranscriptionSettings(api_url="http://vb:8080")
        worker, db = _worker(tmp_path, twin="[Voice 4s, es, opt=000000000000] hola")
        async with _client(lambda r: httpx.Response(200, json={"text": "fresh"})) as client:
            outcome = await worker._process_one(client, _voice(tmp_path, content_hash="h" * 64), cfg)
        assert outcome.status == "done"
        assert db.update_ocr_text.await_args.args[2].endswith("] fresh")


class TestOpenAICompatible:
    @pytest.mark.asyncio
    async def test_model_key_and_json_fallback(self, tmp_path):
        seen = []

        def handler(request):
            seen.append(request)
            body = request.content.decode("latin-1")
            if "verbose_json" in body:
                return httpx.Response(400, json={"error": "unsupported response_format"})
            return httpx.Response(200, json={"text": "hello", "language": "english", "duration": 2})

        worker, db = _worker(tmp_path)
        cfg = TranscriptionSettings(provider="openai", api_url="https://api.example/v1", api_key="k", model="m1")
        async with _client(handler) as client:
            outcome = await worker._process_one(client, _voice(tmp_path), cfg)
        assert outcome.status == "done"
        assert [r.url.path for r in seen] == ["/v1/audio/transcriptions"] * 2
        assert seen[0].headers["authorization"] == "Bearer k"
        assert 'name="model"\r\n\r\nm1' in seen[0].content.decode("latin-1")
        assert db.update_ocr_text.await_args.args[2].startswith("[Voice 2s, en, opt=")

    @pytest.mark.asyncio
    async def test_a_wrong_key_ends_the_cycle_without_failing_files(self, tmp_path):
        worker, db = _worker(tmp_path)
        worker._running = True
        cfg = TranscriptionSettings(provider="openai", api_url="https://api.example")
        db.get_setting = AsyncMock(return_value="true")
        db.get_all_settings = AsyncMock(return_value={
            "ai.transcription.provider": "openai", "ai.transcription.api_url": cfg.api_url,
            "ai.transcription.rate_limit": "1000",
        })
        items = [_voice(tmp_path), {**_voice(tmp_path), "message_id": 4}]
        db.get_messages_needing_transcription = AsyncMock(return_value=items)
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(401, json={"error": "invalid_api_key"})

        real = httpx.AsyncClient
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
            await worker._process_cycle()
        assert len(calls) == 1
        db.update_ocr_text.assert_not_awaited()
        assert worker._failure_counts == {}


class TestAkou:
    def _cfg(self, **extra):
        return TranscriptionSettings(provider="akou", api_url="http://akou:9000", api_key="ak", **extra)

    @pytest.mark.asyncio
    async def test_job_key_names_the_options_and_speakers_are_labelled(self, tmp_path):
        seen = []
        cfg = self._cfg(diarize=True, preset="best")

        def handler(request):
            seen.append(request)
            return httpx.Response(202, json={
                "id": "job1", "status": "done", "diarize": True, "preset": "best",
                "result": {"text": "a b", "language": "en", "duration_s": 3, "segments": [
                    {"s": 0, "e": 1, "text": "a", "speaker": "s0"},
                    {"s": 1, "e": 2, "text": "b", "speaker": "s1"},
                ]},
            })

        worker, db = _worker(tmp_path)
        async with _client(handler) as client:
            outcome = await worker._process_one(client, _voice(tmp_path, content_hash="c" * 64), cfg)
        assert outcome.status == "done"
        request = seen[0]
        assert request.url.path == "/v1/jobs"
        audio_hash = request.headers["idempotency-key"].split(".")[0]
        assert request.headers["idempotency-key"] == akou_attempt_key(audio_hash, 0, cfg.request_options())
        body = request.content.decode("latin-1")
        assert 'name="diarize"\r\n\r\ntrue' in body and 'name="preset"\r\n\r\nbest' in body
        stored = db.update_ocr_text.await_args.args[2]
        assert "2 speakers" in stored and stored.endswith("] Speaker 1: a\nSpeaker 2: b")

    @pytest.mark.asyncio
    async def test_an_open_job_is_read_back_not_uploaded_again(self, tmp_path):
        seen = []

        def handler(request):
            seen.append((request.method, request.url.raw_path.decode()))
            if request.method == "POST":
                return httpx.Response(202, json={"id": "j/2", "status": "queued"})
            return httpx.Response(200, json={"id": "j/2", "status": "done", "result": {"text": "later"}})

        worker, db = _worker(tmp_path)
        cfg = self._cfg()
        async with _client(handler) as client:
            assert (await worker._process_one(client, _voice(tmp_path), cfg)).status == "pending"
            assert (await worker._process_one(client, _voice(tmp_path), cfg, allow_copy=False)).status == "done"
        assert seen == [("POST", "/v1/jobs"), ("GET", "/v1/jobs/j%2F2")]
        assert worker._akou_jobs == {}
        assert db.update_ocr_text.await_args.args[2].endswith("] later")

    @pytest.mark.asyncio
    async def test_an_answer_made_with_other_options_is_never_stored(self, tmp_path):
        keys = []

        def handler(request):
            keys.append(request.headers["idempotency-key"])
            # An old job under the same key, made without speakers.
            return httpx.Response(200, json={"id": "old", "status": "done", "diarize": False, "result": {"text": "x"}})

        worker, db = _worker(tmp_path)
        cfg = self._cfg(diarize=True)
        async with _client(handler) as client:
            first = await worker._process_one(client, _voice(tmp_path), cfg)
            await worker._process_one(client, _voice(tmp_path), cfg)
        assert first.status == "failed" and first.reason == "options_mismatch"
        # The retry names a new job instead of getting the old answer back.
        assert keys[1] == keys[0] + ".1"
        db.update_ocr_text.assert_not_awaited()


# ---------------------------------------------------------------------------
# Media tools (real ffmpeg when installed)
# ---------------------------------------------------------------------------

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe not installed"
)


def _make_video(path, *, with_audio: bool):
    args = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=32x32:d=1"]
    if with_audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-shortest"]
    subprocess.run([*args, "-pix_fmt", "yuv420p", str(path)], check=True, capture_output=True)


@needs_ffmpeg
class TestMediaTools:
    @pytest.mark.asyncio
    async def test_a_video_without_sound_is_never_uploaded(self, tmp_path):
        video = tmp_path / "silent.mp4"
        _make_video(video, with_audio=False)
        assert await has_audio_track(str(video)) is False
        worker, db = _worker(tmp_path)

        def handler(request):
            raise AssertionError("no upload expected")

        async with _client(handler) as client:
            outcome = await worker._process_one(
                client, {"chat_id": 1, "message_id": 2, "file_path": str(video), "type": "video"},
                TranscriptionSettings(),
            )
        assert outcome.reason == "no audio track"
        db.update_ocr_text.assert_awaited_once_with(1, 2, _TRANSCRIPTION_FAILED_SENTINEL)

    @pytest.mark.asyncio
    async def test_a_video_goes_out_as_its_audio_track(self, tmp_path):
        video = tmp_path / "talk.mp4"
        _make_video(video, with_audio=True)
        assert await has_audio_track(str(video)) is True
        extracted = await extract_audio(str(video))
        assert extracted and extracted.endswith(".ogg")
        uploads = []

        def handler(request):
            uploads.append(request.content)
            return httpx.Response(200, json={"text": "tone", "duration": 1})

        worker, db = _worker(tmp_path)
        async with _client(handler) as client:
            outcome = await worker._process_one(
                client, {"chat_id": 1, "message_id": 2, "file_path": str(video), "type": "video"},
                TranscriptionSettings(),
            )
        assert outcome.status == "done"
        assert b'filename="talk.ogg"' in uploads[0] and b"OggS" in uploads[0]


# ---------------------------------------------------------------------------
# The queries
# ---------------------------------------------------------------------------


@pytest.fixture
async def adapter(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'transcripts.db'}")
    await manager.init()
    try:
        yield DatabaseAdapter(manager)
    finally:
        await manager.close()


async def _seed(adapter, chat_id, msg_id, media_type, *, mime=None, day=1, ocr=None, content_hash=None):
    await adapter.upsert_chat({"id": chat_id, "type": "private", "first_name": f"c{chat_id}"})
    await adapter.insert_message({"id": msg_id, "chat_id": chat_id, "date": datetime(2026, 1, day), "text": ""})
    media_id = f"m{chat_id}_{msg_id}"
    await adapter.insert_media({
        "id": media_id, "message_id": msg_id, "chat_id": chat_id, "type": media_type,
        "file_path": f"media/{media_id}", "mime_type": mime, "downloaded": True,
    })
    if content_hash:
        async with adapter.db_manager.async_session_factory() as session:
            await session.execute(update(Media).where(Media.id == media_id).values(content_hash=content_hash))
            await session.commit()
    if ocr:
        await adapter.update_ocr_text(chat_id, msg_id, ocr)


class TestQueries:
    @pytest.mark.asyncio
    async def test_types_and_sound_decide_what_qualifies(self, adapter):
        await _seed(adapter, 1, 1, "voice")
        await _seed(adapter, 1, 2, "video")
        await _seed(adapter, 1, 3, "document", mime="audio/x-wav")
        await _seed(adapter, 1, 4, "document", mime="application/pdf")
        await _seed(adapter, 1, 5, "voice", ocr="[Voice 1s, en] done")
        voice_only = await adapter.get_messages_needing_transcription(limit=10)
        assert [r["message_id"] for r in voice_only] == [1]
        wide = await adapter.get_messages_needing_transcription(limit=10, types=("voice", "video", "document"))
        assert sorted(r["message_id"] for r in wide) == [1, 2, 3]
        progress = await adapter.get_transcription_progress(("voice", "document"))
        assert progress == {"processed": 1, "total": 3}  # voice 1 and 5, the wav document

    @pytest.mark.asyncio
    async def test_priority_chats_come_first_in_order(self, adapter):
        await _seed(adapter, 1, 1, "voice", day=5)
        await _seed(adapter, 2, 1, "voice", day=1)
        await _seed(adapter, 3, 1, "voice", day=3)
        await _seed(adapter, 4, 1, "voice", day=4)
        rows = await adapter.get_messages_needing_transcription(limit=10, priority_chat_ids=(3, 2))
        assert [r["chat_id"] for r in rows] == [3, 2, 1, 4]

    @pytest.mark.asyncio
    async def test_a_twin_is_found_only_with_the_same_tag(self, adapter):
        tag = "0123456789ab"
        await _seed(adapter, 1, 1, "voice", content_hash="h1", ocr=f"[Voice 2s, en, opt={tag}] hi")
        await _seed(adapter, 2, 7, "voice", content_hash="h1")
        await _seed(adapter, 3, 1, "voice", content_hash="h1", ocr="[Voice 2s, en] untagged")
        found = await adapter.find_transcript_by_content_hash("h1", tag, exclude=(2, 7))
        assert found == f"[Voice 2s, en, opt={tag}] hi"
        assert await adapter.find_transcript_by_content_hash("h1", "ba9876543210", exclude=(2, 7)) is None
        assert await adapter.find_transcript_by_content_hash("h1", tag, exclude=(1, 1)) is None

    @pytest.mark.asyncio
    async def test_the_button_item(self, adapter):
        await _seed(adapter, 1, 1, "video", mime="video/mp4", content_hash="h2")
        item = await adapter.get_transcription_item(1, 1)
        assert item["type"] == "video" and item["content_hash"] == "h2" and item["ocr_text"] is None
        assert await adapter.get_transcription_item(1, 99) is None


# ---------------------------------------------------------------------------
# The transcript button route
# ---------------------------------------------------------------------------


class TestTranscribeOneRoute:
    async def _call(self, monkeypatch, item, outcome=None):
        from src.transcription_worker import Outcome
        from src.web import dependencies as deps
        from src.web import routes_admin_vault

        db = SimpleNamespace(get_transcription_item=AsyncMock(return_value=item))
        monkeypatch.setattr(deps, "db", db, raising=False)
        worker = SimpleNamespace(transcribe_now=AsyncMock(return_value=outcome or Outcome("done", text="[Voice 1s] t")))
        request = SimpleNamespace(
            json=AsyncMock(return_value={"chat_id": 1, "message_id": 2}),
            app=SimpleNamespace(state=SimpleNamespace(transcription_worker=worker)),
        )
        return await routes_admin_vault.transcribe_single_voice_note(request, user=None), worker

    @pytest.mark.asyncio
    async def test_any_file_with_sound(self, monkeypatch):
        result, worker = await self._call(monkeypatch, {"file_path": "x.mp4", "type": "video", "ocr_text": None})
        assert result == {"status": "ok", "text": "[Voice 1s] t"}
        worker.transcribe_now.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_ocr_or_translation_is_never_overwritten(self, monkeypatch):
        result, worker = await self._call(
            monkeypatch, {"file_path": "x.mp4", "type": "video", "ocr_text": "[Translation → en] hi"}
        )
        assert result["status"] == "error"
        worker.transcribe_now.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_silent_kind_is_refused(self, monkeypatch):
        result, _ = await self._call(monkeypatch, {"file_path": "x.gif", "type": "animation", "ocr_text": None})
        assert result["status"] == "error"


def test_settings_snapshot_carries_the_provider_keys():
    from src.web.routes_ai import TRANSCRIPTION_EXTRA_KEYS, _snapshot_current_config

    snap = _snapshot_current_config({"ai.transcription.provider": "akou", "ai.transcription.types": "voice,video"})
    assert snap["transcription"]["provider"] == "akou"
    assert set(TRANSCRIPTION_EXTRA_KEYS) <= set(snap["transcription"])
    assert json.dumps(snap)  # profiles are stored as JSON
