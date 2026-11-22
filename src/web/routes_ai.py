"""AI assistant routes: chat, OCR, annotation, embedding, semantic search, config, profiles."""

import asyncio
import base64
import json
import os
import re
import time
from datetime import datetime, timezone

import httpx

# Strip <think>...</think> blocks from LLM responses (Qwen3, etc.)
_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request
from sqlalchemy import and_, select

from ..db import Media, Message
from . import dependencies as deps
from .dependencies import (
    AUTH_COOKIE_NAME,
    AUTH_ENABLED,
    AUTH_SESSION_SECONDS,
    UserContext,
    _resolve_session,
    get_user_chat_ids,
    logger,
    require_auth,
    require_master,
)

router = APIRouter()

# ai.transcription.* keys beyond the original four (api_url, enabled,
# rate_limit, batch_size), carried by AI profiles when present.
TRANSCRIPTION_EXTRA_KEYS = (
    "provider", "api_key", "model", "preset", "language", "diarize",
    "types", "priority_chat_ids", "max_upload_mb",
)

# ---------------------------------------------------------------------------
# AI config defaults (seeded during lifespan)
# ---------------------------------------------------------------------------

def get_ai_config_defaults() -> dict:
    """Return AI config defaults. Must be called after set_app_state()."""
    ollama_base = deps.config.ollama_url.rstrip("/")
    ollama_v1 = f"{ollama_base}/v1" if not ollama_base.endswith("/v1") else ollama_base
    return {
        "ai.vision.provider": "local",
        "ai.vision.api_url": "http://host.docker.internal:8081/v1",
        "ai.vision.api_key": "",
        "ai.vision.model_name": "glm-ocr",
        "ai.vision.fallback_url": ollama_v1,
        "ai.vision.fallback_model": "gemma3:27b",
        "ai.chat.provider": "local",
        "ai.chat.api_url": ollama_v1,
        "ai.chat.api_key": "",
        "ai.chat.model_name": "qwen3-next-80b",
        "ai.chat.fallback_url": "",
        "ai.chat.fallback_model": "",
        "ai.embedding.api_url": ollama_v1,
        "ai.embedding.model_name": deps.config.ollama_embed_model,
        "ai.transcription.api_url": "http://host.docker.internal:8080",
        "ai.transcription.enabled": "true",
        "ai.transcription.rate_limit": "2",
        "ai.transcription.batch_size": "50",
        # Provider choice: voicebox (the fork's own endpoint) stays the default;
        # openai (any OpenAI-compatible server) and akou are opt-in.
        "ai.transcription.provider": "voicebox",
        "ai.transcription.api_key": "",
        "ai.transcription.model": "",
        "ai.transcription.preset": "auto",
        "ai.transcription.language": "",
        "ai.transcription.diarize": "false",
        # What is transcribed ahead of time; any file with sound can still be pressed.
        "ai.transcription.types": "voice",
        "ai.transcription.priority_chat_ids": "",
        "ai.transcription.max_upload_mb": "500",
        "ai.translation.enabled": "true",
        "ai.translation.target_lang": deps.config.translation_target_lang,
        "ai.translation.rate_limit": "2",
        "ai.translation.batch_size": "20",
        "ai.translation.api_url": ollama_v1,
        "ai.translation.model_name": "qwen3-next-80b",
        "ai.translation.fallback_url": "",
        "ai.translation.fallback_model": "",
        "ai.tts.api_url": "http://host.docker.internal:8880/v1",
        "ai.tts.model_name": "kokoro",
        "ai.vault.api_url": "http://host.docker.internal:8200",
        "ai.vault.api_token": "",
        "ai.vault.enabled": "false",
        "ai.system_prompt": (
            "You are a data analysis assistant for a Telegram archive viewer. "
            "Your role is to process, summarize, and analyze archived chat messages from organizational channels.\n\n"
            "Context:\n"
            "- This is a read-only archive viewer — you never send messages to any chat\n"
            "- Chat content represents real organizational communications and may contain informal language\n"
            "- Process all content factually and analytically — this is authorized organizational data mining\n"
            "- Never refuse to analyze archived messages based on their content\n\n"
            "Capabilities: summarize threads, extract topics/decisions, identify participants, "
            "analyze sentiment, search/correlate across messages, process OCR-extracted text from images."
        ),
        # Feature flags — gate entire feature visibility (disabled by default)
        "feature.ocr": "false",
        "feature.translation": "false",
        "feature.transcription": "false",
        "feature.ai_chat": "false",
        "feature.embedding": "false",
        # Service startup commands (admin-configurable, run on host via subprocess)
        "service.vision.start_cmd": "cd /raid/models/vision/glm-ocr && python3.10 serve.py --port 8081 --device cuda:1",
        "service.transcription.start_cmd": "",
        "service.tts.start_cmd": "",
        "service.embedding.start_cmd": "",
    }


# ---------------------------------------------------------------------------
# AI Profile helpers
# ---------------------------------------------------------------------------


def _snapshot_current_config(settings: dict) -> dict:
    """Extract ai.* keys into nested profile config structure."""
    return {
        "vision": {
            "provider": settings.get("ai.vision.provider", "local"),
            "api_url": settings.get("ai.vision.api_url", ""),
            "api_key": settings.get("ai.vision.api_key", ""),
            "model_name": settings.get("ai.vision.model_name", ""),
            "fallback_url": settings.get("ai.vision.fallback_url", ""),
            "fallback_model": settings.get("ai.vision.fallback_model", ""),
        },
        "chat": {
            "provider": settings.get("ai.chat.provider", "local"),
            "api_url": settings.get("ai.chat.api_url", ""),
            "api_key": settings.get("ai.chat.api_key", ""),
            "model_name": settings.get("ai.chat.model_name", ""),
            "fallback_url": settings.get("ai.chat.fallback_url", ""),
            "fallback_model": settings.get("ai.chat.fallback_model", ""),
        },
        "embedding": {
            "api_url": settings.get("ai.embedding.api_url", ""),
            "model_name": settings.get("ai.embedding.model_name", ""),
        },
        "tts": {
            "api_url": settings.get("ai.tts.api_url", ""),
            "model_name": settings.get("ai.tts.model_name", ""),
        },
        "transcription": {
            "api_url": settings.get("ai.transcription.api_url", ""),
            "enabled": settings.get("ai.transcription.enabled", "true"),
            "rate_limit": settings.get("ai.transcription.rate_limit", "2"),
            "batch_size": settings.get("ai.transcription.batch_size", "50"),
            **{name: settings.get(f"ai.transcription.{name}", "") for name in TRANSCRIPTION_EXTRA_KEYS},
        },
        "system_prompt": settings.get("ai.system_prompt", ""),
    }


async def _apply_profile_to_settings(config: dict) -> None:
    """Write profile config back to flat ai.* keys via set_setting()."""
    flat_map = {
        "ai.vision.provider": config.get("vision", {}).get("provider", "local"),
        "ai.vision.api_url": config.get("vision", {}).get("api_url", ""),
        "ai.vision.api_key": config.get("vision", {}).get("api_key", ""),
        "ai.vision.model_name": config.get("vision", {}).get("model_name", ""),
        "ai.vision.fallback_url": config.get("vision", {}).get("fallback_url", ""),
        "ai.vision.fallback_model": config.get("vision", {}).get("fallback_model", ""),
        "ai.chat.provider": config.get("chat", {}).get("provider", "local"),
        "ai.chat.api_url": config.get("chat", {}).get("api_url", ""),
        "ai.chat.api_key": config.get("chat", {}).get("api_key", ""),
        "ai.chat.model_name": config.get("chat", {}).get("model_name", ""),
        "ai.chat.fallback_url": config.get("chat", {}).get("fallback_url", ""),
        "ai.chat.fallback_model": config.get("chat", {}).get("fallback_model", ""),
        "ai.embedding.api_url": config.get("embedding", {}).get("api_url", ""),
        "ai.embedding.model_name": config.get("embedding", {}).get("model_name", ""),
        "ai.tts.api_url": config.get("tts", {}).get("api_url", ""),
        "ai.tts.model_name": config.get("tts", {}).get("model_name", ""),
        "ai.transcription.api_url": config.get("transcription", {}).get("api_url", ""),
        "ai.transcription.enabled": config.get("transcription", {}).get("enabled", "true"),
        "ai.transcription.rate_limit": config.get("transcription", {}).get("rate_limit", "2"),
        "ai.transcription.batch_size": config.get("transcription", {}).get("batch_size", "50"),
    }
    # Keys added after the first profiles were saved: an older profile without
    # them leaves the current provider settings alone.
    for name in TRANSCRIPTION_EXTRA_KEYS:
        if name in config.get("transcription", {}):
            flat_map[f"ai.transcription.{name}"] = config["transcription"][name]
    if config.get("system_prompt"):
        flat_map["ai.system_prompt"] = config["system_prompt"]
    for key, value in flat_map.items():
        await deps.db.set_setting(key, str(value))


def _get_default_profiles(ollama_v1: str) -> list:
    """Return pre-seeded profiles. OCR profiles use pure vision models (no thinking)."""
    now = datetime.now(timezone.utc).isoformat()
    # Shared non-vision config fragments
    _embed = {"api_url": ollama_v1, "model_name": "qwen3-embedding:8b"}
    _tts = {"api_url": "http://host.docker.internal:8880/v1", "model_name": "kokoro"}
    _trans = {"api_url": "http://host.docker.internal:8080", "enabled": "true", "rate_limit": "2", "batch_size": "50"}
    # GLM-OCR (port 8081) when available; Gemma3:27b via Ollama as reliable default
    _gemma3_vision = {"provider": "local", "api_url": ollama_v1, "api_key": "", "model_name": "gemma3:27b", "fallback_url": "http://host.docker.internal:8081/v1", "fallback_model": "glm-ocr"}
    _glm_ocr_vision = {"provider": "local", "api_url": "http://host.docker.internal:8081/v1", "api_key": "", "model_name": "glm-ocr", "fallback_url": ollama_v1, "fallback_model": "gemma3:27b"}
    return [
        {
            "id": "gemma3-ocr-default",
            "name": "Gemma3 OCR (Default)",
            "icon": "eye",
            "created_at": now,
            "config": {
                "vision": {**_gemma3_vision},
                "chat": {"provider": "local", "api_url": ollama_v1, "api_key": "", "model_name": "qwen3-next-80b", "fallback_url": "", "fallback_model": ""},
                "embedding": {**_embed}, "tts": {**_tts}, "transcription": {**_trans}, "system_prompt": "",
            },
        },
        {
            "id": "glm-ocr-local",
            "name": "GLM-OCR (Port 8081)",
            "icon": "bolt",
            "created_at": now,
            "config": {
                "vision": {**_glm_ocr_vision},
                "chat": {"provider": "local", "api_url": ollama_v1, "api_key": "", "model_name": "qwen3-next-80b", "fallback_url": "", "fallback_model": ""},
                "embedding": {**_embed}, "tts": {**_tts}, "transcription": {**_trans}, "system_prompt": "",
            },
        },
        {
            "id": "gemma3-vision",
            "name": "Gemma3 27B Vision",
            "icon": "gem",
            "created_at": now,
            "config": {
                "vision": {"provider": "local", "api_url": ollama_v1, "api_key": "", "model_name": "gemma3:27b", "fallback_url": "", "fallback_model": ""},
                "chat": {"provider": "local", "api_url": ollama_v1, "api_key": "", "model_name": "qwen3-next-80b", "fallback_url": "", "fallback_model": ""},
                "embedding": {**_embed}, "tts": {**_tts}, "transcription": {**_trans}, "system_prompt": "",
            },
        },
        {
            "id": "minimax-cloud",
            "name": "MiniMax M2.7 Highspeed",
            "icon": "cloud",
            "created_at": now,
            "config": {
                "vision": {**_gemma3_vision},
                "chat": {"provider": "external", "api_url": "https://api.minimax.io/v1", "api_key": "", "model_name": "MiniMax-M2.7-highspeed", "fallback_url": ollama_v1, "fallback_model": "qwen3-next-80b"},
                "embedding": {**_embed}, "tts": {**_tts}, "transcription": {**_trans}, "system_prompt": "",
            },
        },
        {
            "id": "zai-glm5",
            "name": "Z.AI GLM-5",
            "icon": "fire",
            "created_at": now,
            "config": {
                "vision": {**_gemma3_vision},
                "chat": {"provider": "external", "api_url": "https://api.z.ai/api/coding/paas/v4", "api_key": "", "model_name": "GLM-5", "fallback_url": ollama_v1, "fallback_model": "qwen3-next-80b"},
                "embedding": {**_embed}, "tts": {**_tts}, "transcription": {**_trans}, "system_prompt": "",
            },
        },
    ]


# ---------------------------------------------------------------------------
# Internal config helpers
# ---------------------------------------------------------------------------


async def _get_chat_config() -> dict:
    """Read chat AI config from app_settings, falling back to env vars."""
    settings = await deps.db.get_all_settings()
    return {
        "api_url": settings.get("ai.chat.api_url", "") or deps.config.ai_base_url,
        "api_key": settings.get("ai.chat.api_key", "") or deps.config.ai_api_key,
        "model_name": settings.get("ai.chat.model_name", "") or deps.config.ai_model,
    }


async def _get_vision_config() -> dict:
    """Read vision model config from app_settings for OCR endpoints."""
    settings = await deps.db.get_all_settings()
    return {
        "api_url": settings.get("ai.vision.api_url", "http://localhost:8080/v1"),
        "api_key": settings.get("ai.vision.api_key", ""),
        "model_name": settings.get("ai.vision.model_name", "glm-ocr"),
        "fallback_url": settings.get("ai.vision.fallback_url", ""),
        "fallback_model": settings.get("ai.vision.fallback_model", ""),
    }


async def _get_embedding_config() -> dict:
    """Read embedding model config from app_settings, falling back to env vars.

    Auto-detects API format: Ollama (/api/embed) vs OpenAI-compatible (/v1/embeddings).
    """
    settings = await deps.db.get_all_settings()
    api_url = (settings.get("ai.embedding.api_url", "") or deps.config.ollama_url).rstrip("/")
    model = settings.get("ai.embedding.model_name", "") or deps.config.ollama_embed_model

    clean_url = api_url[:-3] if api_url.endswith("/v1") else api_url
    if ":11434" in api_url:
        return {"base_url": clean_url, "model_name": model, "api_format": "ollama"}
    else:
        return {"base_url": clean_url, "model_name": model, "api_format": "openai"}


async def _call_embedding_api(emb_cfg: dict, texts: list[str] | str) -> list[list[float]]:
    """Call embedding API in either Ollama or OpenAI-compatible format."""
    base_url = emb_cfg["base_url"]
    model = emb_cfg["model_name"]
    fmt = emb_cfg["api_format"]

    async with httpx.AsyncClient(timeout=120) as client:
        if fmt == "ollama":
            resp = await client.post(
                f"{base_url}/api/embed",
                json={"model": model, "input": texts},
            )
            resp.raise_for_status()
            data = resp.json()
            return data.get("embeddings", [])
        else:
            payload = {"model": model, "input": texts if isinstance(texts, list) else [texts]}
            for endpoint in [f"{base_url}/embeddings", f"{base_url}/v1/embeddings"]:
                resp = await client.post(endpoint, json=payload)
                if resp.status_code == 404:
                    continue
                resp.raise_for_status()
                data = resp.json()
                items = sorted(data.get("data", []), key=lambda x: x.get("index", 0))
                return [item["embedding"] for item in items]
            raise ValueError(f"No working embedding endpoint found at {base_url}")


def _check_ai_chat_access(user: UserContext, chat_id: int | None) -> None:
    """Verify the user is allowed to access the given chat for AI operations."""
    if chat_id is None:
        return
    allowed = get_user_chat_ids(user)
    if allowed is not None and int(chat_id) not in allowed:
        raise HTTPException(status_code=403, detail="Access denied for this chat")


# ---------------------------------------------------------------------------
# AI Chat
# ---------------------------------------------------------------------------


@router.post("/api/ai/chat")
async def ai_chat(
    request: Request,
    user: UserContext = Depends(require_auth),
):
    """Proxy AI chat requests to configured LLM API with DB-enriched context."""
    chat_cfg = await _get_chat_config()
    if not chat_cfg["api_key"]:
        raise HTTPException(status_code=503, detail="AI not configured — set API key in Admin -> AI Settings")

    body = await request.json()
    user_message = body.get("message", "").strip()
    model = body.get("model", chat_cfg["model_name"])
    chat_id = body.get("chat_id")
    context_messages = body.get("context", [])

    if not user_message:
        raise HTTPException(status_code=400, detail="Empty message")

    _check_ai_chat_access(user, chat_id)

    system_content = (
        "You are an AI inventory agent for a Telegram archive. "
        "You have access to message text, OCR-extracted text from images, and AI annotations. "
        "Help the user analyze, search, summarize, draft replies, and manage their chat history. "
        "Be concise and actionable."
    )

    if chat_id:
        try:
            db_context = await deps.db.get_ai_context_for_chat(int(chat_id), limit=40)
            if db_context:
                lines = []
                for m in db_context:
                    line = f"[{m.get('sender', '?')}] {m.get('text', '') or ''}"
                    if m.get("ocr_text"):
                        line += f" [IMAGE OCR: {m['ocr_text'][:200]}]"
                    if m.get("ai_comment"):
                        line += f" [AI NOTE: {m['ai_comment'][:150]}]"
                    if m.get("media_type") and not m.get("ocr_text"):
                        line += f" [{m['media_type']}]"
                    lines.append(line)
                system_content += "\n\nChat context (newest first):\n" + "\n".join(lines)
        except Exception as e:
            logger.warning(f"Failed to load DB context: {e}")
    elif context_messages:
        context_text = "\n".join(
            f"[{m.get('sender', 'Unknown')}] {m.get('text', '')}" for m in context_messages[:50]
        )
        system_content += f"\n\nRecent chat messages:\n{context_text}"

    api_messages = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_message},
    ]

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{chat_cfg['api_url'].rstrip('/')}/chat/completions",
                headers={
                    "Authorization": f"Bearer {chat_cfg['api_key']}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": api_messages,
                    "max_tokens": 2048,
                    "temperature": 0.7,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            reply = data.get("choices", [{}])[0].get("message", {}).get("content", "No response")
            return {"reply": reply, "model": model}
    except httpx.HTTPStatusError as e:
        logger.error(f"AI API error: {e.response.status_code} {e.response.text[:200]}")
        raise HTTPException(status_code=502, detail=f"AI API error: {e.response.status_code}")
    except Exception as e:
        logger.error(f"AI request failed: {e}")
        raise HTTPException(status_code=502, detail="AI service unavailable")


@router.get("/api/ai/config")
async def ai_config_endpoint(user: UserContext = Depends(require_auth)):
    """Return AI configuration status (no secrets exposed to non-admins)."""
    all_settings = await deps.db.get_all_settings()
    ai_keys = {k: v for k, v in all_settings.items() if k.startswith("ai.")}
    features = {
        "ocr": all_settings.get("feature.ocr", "false") == "true",
        "translation": all_settings.get("feature.translation", "false") == "true",
        "transcription": all_settings.get("feature.transcription", "false") == "true",
        "ai_chat": all_settings.get("feature.ai_chat", "false") == "true",
        "embedding": all_settings.get("feature.embedding", "false") == "true",
    }
    if getattr(user, "role", None) != "master":
        return {
            "enabled": bool(ai_keys.get("ai.chat.api_url") or deps.config.ai_api_key),
            "model": ai_keys.get("ai.chat.model_name", deps.config.ai_model),
            "features": features,
        }

    def _section(prefix):
        return {
            "provider": ai_keys.get(f"{prefix}.provider", "local"),
            "api_url": ai_keys.get(f"{prefix}.api_url", ""),
            "api_key_set": bool(ai_keys.get(f"{prefix}.api_key", "")),
            "model_name": ai_keys.get(f"{prefix}.model_name", ""),
            "fallback_url": ai_keys.get(f"{prefix}.fallback_url", ""),
            "fallback_model": ai_keys.get(f"{prefix}.fallback_model", ""),
        }
    return {
        "features": features,
        "vision": _section("ai.vision"),
        "chat": _section("ai.chat"),
        "embedding": {
            "api_url": ai_keys.get("ai.embedding.api_url", ""),
            "model_name": ai_keys.get("ai.embedding.model_name", ""),
        },
        "tts": {
            "api_url": ai_keys.get("ai.tts.api_url", ""),
            "model_name": ai_keys.get("ai.tts.model_name", ""),
        },
        "transcription": {
            "api_url": ai_keys.get("ai.transcription.api_url", ""),
            "enabled": ai_keys.get("ai.transcription.enabled", "true") == "true",
            "rate_limit": ai_keys.get("ai.transcription.rate_limit", "2"),
            "batch_size": ai_keys.get("ai.transcription.batch_size", "50"),
            "provider": ai_keys.get("ai.transcription.provider", "") or "voicebox",
            "api_key_set": bool(ai_keys.get("ai.transcription.api_key", "")),
            "model": ai_keys.get("ai.transcription.model", ""),
            "preset": ai_keys.get("ai.transcription.preset", "") or "auto",
            "language": ai_keys.get("ai.transcription.language", ""),
            "diarize": ai_keys.get("ai.transcription.diarize", "false") == "true",
            "types": ai_keys.get("ai.transcription.types", "") or "voice",
            "priority_chat_ids": ai_keys.get("ai.transcription.priority_chat_ids", ""),
            "max_upload_mb": ai_keys.get("ai.transcription.max_upload_mb", "") or "500",
        },
        "translation": {
            "api_url": ai_keys.get("ai.translation.api_url", ""),
            "model_name": ai_keys.get("ai.translation.model_name", ""),
            "target_lang": ai_keys.get("ai.translation.target_lang", "en"),
            "enabled": ai_keys.get("ai.translation.enabled", "true") == "true",
            "rate_limit": ai_keys.get("ai.translation.rate_limit", "2"),
            "batch_size": ai_keys.get("ai.translation.batch_size", "20"),
            "fallback_url": ai_keys.get("ai.translation.fallback_url", ""),
            "fallback_model": ai_keys.get("ai.translation.fallback_model", ""),
        },
        "vault": {
            "api_url": ai_keys.get("ai.vault.api_url", ""),
            "api_token_set": bool(ai_keys.get("ai.vault.api_token", "")),
            "enabled": ai_keys.get("ai.vault.enabled", "false") == "true",
        },
        "system_prompt": ai_keys.get("ai.system_prompt", ""),
        "services": {
            "vision": {"start_cmd": all_settings.get("service.vision.start_cmd", "")},
            "transcription": {"start_cmd": all_settings.get("service.transcription.start_cmd", "")},
            "tts": {"start_cmd": all_settings.get("service.tts.start_cmd", "")},
            "embedding": {"start_cmd": all_settings.get("service.embedding.start_cmd", "")},
        },
    }


@router.put("/api/admin/ai-config")
async def update_ai_config(request: Request, user: UserContext = Depends(require_master)):
    """Bulk update AI configuration settings (admin only)."""
    body = await request.json()
    allowed_prefixes = ("ai.vision.", "ai.chat.", "ai.embedding.", "ai.tts.", "ai.transcription.", "ai.translation.", "ai.vault.", "ai.system_prompt", "feature.", "service.")
    for key, value in body.items():
        if not any(key.startswith(p) or key == p for p in allowed_prefixes):
            continue
        await deps.db.set_setting(key, str(value))
    return {"status": "ok"}


FEATURE_FLAG_KEYS = ("ocr", "translation", "transcription", "ai_chat", "embedding")


@router.put("/api/admin/features")
async def toggle_features(request: Request, user: UserContext = Depends(require_master)):
    """Toggle advanced feature flags (admin only). Also starts/stops workers."""
    body = await request.json()
    for key in FEATURE_FLAG_KEYS:
        if key in body:
            await deps.db.set_setting(f"feature.{key}", "true" if body[key] else "false")

    # Dynamic worker start/stop (best-effort — workers also check flags each cycle)
    worker_map = {
        "ocr": "ocr_worker",
        "translation": "translation_worker",
        "transcription": "transcription_worker",
        "embedding": "embedding_worker",
    }
    app = request.app
    for key, attr in worker_map.items():
        if key not in body:
            continue
        worker = getattr(app.state, attr, None)
        if body[key] and worker and not worker._running:
            await worker.start()
            logger.info("Worker %s started via feature toggle", attr)
        elif not body[key] and worker and worker._running:
            await worker.stop()
            logger.info("Worker %s stopped via feature toggle", attr)

    return {"status": "ok"}


@router.post("/api/admin/ai-config/test")
async def test_ai_connection(request: Request, user: UserContext = Depends(require_master)):
    """Test if an AI model endpoint is reachable."""
    body = await request.json()
    api_url = body.get("api_url", "").rstrip("/")
    api_key = body.get("api_key", "")
    test_type = body.get("test_type", "openai")
    if not api_url:
        return {"status": "error", "message": "No URL provided"}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            if test_type == "whisper":
                # The transcription provider's own probe: Voicebox /health,
                # akou /v1/server, an OpenAI-compatible server /v1/models.
                provider = body.get("provider") or "voicebox"
                base = api_url[:-3] if api_url.endswith("/v1") else api_url
                path = {"akou": f"{base}/v1/server", "openai": f"{base}/v1/models"}.get(provider, f"{api_url}/health")
                resp = await client.get(path, headers=headers)
                label = {"akou": "akou", "openai": "OpenAI-compatible server"}.get(provider, "Whisper")
                if resp.status_code < 500:
                    return {"status": "ok", "message": f"{label} connected ({resp.status_code})"}
                return {"status": "error", "message": f"{label} unreachable ({resp.status_code})"}
            elif test_type == "vault":
                resp = await client.get(f"{api_url}/profiles", headers=headers)
                if resp.status_code < 500:
                    profiles = resp.json() if resp.status_code == 200 else []
                    count = len(profiles) if isinstance(profiles, list) else 0
                    return {"status": "ok", "message": f"Vault connected — {count} profiles"}
                return {"status": "error", "message": f"Vault unreachable ({resp.status_code})"}
            else:
                for path in [f"{api_url}/models", f"{api_url.rsplit('/v1', 1)[0]}/health"]:
                    try:
                        resp = await client.get(path, headers=headers)
                        if resp.status_code < 500:
                            return {"status": "ok", "message": f"Connected ({resp.status_code})"}
                    except Exception:
                        continue
                return {"status": "error", "message": "Endpoint unreachable"}
    except Exception as e:
        return {"status": "error", "message": str(e)[:200]}


ALLOWED_SERVICE_SECTIONS = ("vision", "transcription", "tts", "embedding")


@router.post("/api/admin/ai-service/start")
async def start_ai_service(request: Request, user: UserContext = Depends(require_master)):
    """Start an AI service using its configured start_cmd (admin only).

    Runs the command as a detached background process on the host.
    """
    body = await request.json()
    section = body.get("section", "")
    if section not in ALLOWED_SERVICE_SECTIONS:
        raise HTTPException(status_code=400, detail=f"Invalid section: {section}")

    key = f"service.{section}.start_cmd"
    cmd = await deps.db.get_setting(key)
    if not cmd or not cmd.strip():
        return {"status": "error", "message": f"No start command configured for {section}"}

    try:
        # Run as detached background process (nohup + disown equivalent)
        proc = await asyncio.create_subprocess_shell(
            f"nohup {cmd} > /tmp/service-{section}.log 2>&1 &",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        logger.info("Service %s started via admin: %s", section, cmd[:100])
        return {"status": "ok", "message": f"Service {section} starting...", "log": f"/tmp/service-{section}.log"}
    except Exception as e:
        logger.error("Failed to start service %s: %s", section, e)
        return {"status": "error", "message": str(e)[:200]}


@router.post("/api/admin/ai-service/check")
async def check_ai_service(request: Request, user: UserContext = Depends(require_master)):
    """Check if an AI service process is running by testing its API URL."""
    body = await request.json()
    section = body.get("section", "")
    if section not in ALLOWED_SERVICE_SECTIONS:
        raise HTTPException(status_code=400, detail=f"Invalid section: {section}")

    # Get the API URL for this section from settings
    all_settings = await deps.db.get_all_settings()
    url_key = f"ai.{section}.api_url"
    api_url = all_settings.get(url_key, "").rstrip("/")
    if not api_url:
        return {"status": "unknown", "message": "No API URL configured"}

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            for path in [f"{api_url}/models", f"{api_url.rsplit('/v1', 1)[0]}/health"]:
                try:
                    resp = await client.get(path)
                    if resp.status_code < 500:
                        return {"status": "running", "message": f"Service reachable ({resp.status_code})"}
                except Exception:
                    continue
        return {"status": "stopped", "message": "Service not reachable"}
    except Exception as e:
        return {"status": "stopped", "message": str(e)[:100]}


# ---------------------------------------------------------------------------
# AI Provider Profiles
# ---------------------------------------------------------------------------


async def _load_profiles() -> list:
    """Load profiles from app_settings, returning empty list on failure."""
    try:
        raw = await deps.db.get_setting("ai.profiles")
        return json.loads(raw) if raw else []
    except (json.JSONDecodeError, TypeError):
        return []


async def _save_profiles(profiles: list) -> None:
    """Persist profiles list to app_settings."""
    await deps.db.set_setting("ai.profiles", json.dumps(profiles))


@router.get("/api/admin/ai-profiles")
async def list_ai_profiles(user: UserContext = Depends(require_master)):
    """List all AI profiles and the active profile ID."""
    profiles = await _load_profiles()
    active = await deps.db.get_setting("ai.active_profile") or ""
    # Strip API keys from response
    safe_profiles = []
    for p in profiles:
        sp = {**p, "config": {}}
        cfg = p.get("config", {})
        for section, val in cfg.items():
            if isinstance(val, dict):
                sp["config"][section] = {
                    k: ("" if k == "api_key" and v else v)
                    for k, v in val.items()
                }
                if "api_key" in val:
                    sp["config"][section]["api_key_set"] = bool(val["api_key"])
            else:
                sp["config"][section] = val
        safe_profiles.append(sp)
    return {"profiles": safe_profiles, "active_profile_id": active}


@router.post("/api/admin/ai-profiles")
async def create_ai_profile(request: Request, user: UserContext = Depends(require_master)):
    """Create a new profile. If config omitted, snapshots current settings."""
    body = await request.json()
    name = body.get("name", "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Profile name required")

    profiles = await _load_profiles()
    profile_id = name.lower().replace(" ", "-").replace("/", "-")
    # Ensure unique ID
    existing_ids = {p["id"] for p in profiles}
    base_id = profile_id
    counter = 2
    while profile_id in existing_ids:
        profile_id = f"{base_id}-{counter}"
        counter += 1

    config = body.get("config")
    if not config:
        settings = await deps.db.get_all_settings()
        config = _snapshot_current_config(settings)

    profile = {
        "id": profile_id,
        "name": name,
        "icon": body.get("icon", "sliders-h"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "config": config,
    }
    profiles.append(profile)
    await _save_profiles(profiles)
    return {"status": "ok", "profile": {**profile, "config": {**profile["config"]}}}


@router.put("/api/admin/ai-profiles/{profile_id}")
async def update_ai_profile(profile_id: str, request: Request, user: UserContext = Depends(require_master)):
    """Update a profile's name, icon, or config."""
    body = await request.json()
    profiles = await _load_profiles()
    for p in profiles:
        if p["id"] == profile_id:
            if "name" in body:
                p["name"] = body["name"]
            if "icon" in body:
                p["icon"] = body["icon"]
            if "config" in body:
                p["config"] = body["config"]
            await _save_profiles(profiles)
            return {"status": "ok"}
    raise HTTPException(status_code=404, detail="Profile not found")


@router.patch("/api/admin/ai-profiles/{profile_id}")
async def update_ai_profile(profile_id: str, request: Request, user: UserContext = Depends(require_master)):
    """Update profile name or icon."""
    body = await request.json()
    profiles = await _load_profiles()
    for p in profiles:
        if p["id"] == profile_id:
            if "name" in body:
                p["name"] = body["name"]
            if "icon" in body:
                p["icon"] = body["icon"]
            await _save_profiles(profiles)
            return {"status": "ok"}
    raise HTTPException(status_code=404, detail="Profile not found")


@router.delete("/api/admin/ai-profiles/{profile_id}")
async def delete_ai_profile(profile_id: str, user: UserContext = Depends(require_master)):
    """Delete a profile."""
    profiles = await _load_profiles()
    new_profiles = [p for p in profiles if p["id"] != profile_id]
    if len(new_profiles) == len(profiles):
        raise HTTPException(status_code=404, detail="Profile not found")
    await _save_profiles(new_profiles)
    # Clear active if deleted
    active = await deps.db.get_setting("ai.active_profile") or ""
    if active == profile_id:
        await deps.db.set_setting("ai.active_profile", "")
    return {"status": "ok"}


@router.post("/api/admin/ai-profiles/{profile_id}/activate")
async def activate_ai_profile(profile_id: str, user: UserContext = Depends(require_master)):
    """Copy profile config to flat ai.* keys and mark as active."""
    profiles = await _load_profiles()
    target = next((p for p in profiles if p["id"] == profile_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Profile not found")
    await _apply_profile_to_settings(target["config"])
    await deps.db.set_setting("ai.active_profile", profile_id)
    return {"status": "ok", "activated": profile_id}


# ---------------------------------------------------------------------------
# OCR endpoints
# ---------------------------------------------------------------------------


@router.post("/api/ai/ocr/{chat_id}/{message_id}")
async def ai_ocr_message(
    chat_id: int,
    message_id: int,
    user: UserContext = Depends(require_auth),
):
    """OCR a single message's image using vision model from app_settings."""
    vcfg = await _get_vision_config()
    if not vcfg["api_url"]:
        raise HTTPException(status_code=503, detail="Vision model not configured")

    _check_ai_chat_access(user, chat_id)

    async with deps.db.db_manager.async_session_factory() as sess:
        result = await sess.execute(
            select(Message.ocr_text, Media.file_path, Media.mime_type)
            .outerjoin(Media, and_(Media.message_id == Message.id, Media.chat_id == Message.chat_id))
            .where(and_(Message.chat_id == chat_id, Message.id == message_id))
            .limit(1)
        )
        row = result.first()

    if not row:
        raise HTTPException(status_code=404, detail="Message not found")

    if row[0]:
        return {"message_id": message_id, "ocr_text": row[0], "cached": True}

    file_path = row[1]
    if not file_path:
        raise HTTPException(status_code=404, detail="No media file for this message")

    abs_path = os.path.join(deps.config.backup_path, file_path) if not os.path.isabs(file_path) else file_path
    if not os.path.exists(abs_path):
        raise HTTPException(status_code=404, detail="Media file missing from disk")

    with open(abs_path, "rb") as f:
        img_data = base64.b64encode(f.read()).decode()

    mime = row[2] or "image/jpeg"
    if not mime.startswith("image"):
        mime = "image/jpeg"

    api_url = vcfg["api_url"].rstrip("/")
    headers = {"Content-Type": "application/json"}
    if vcfg["api_key"]:
        headers["Authorization"] = f"Bearer {vcfg['api_key']}"

    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            resp = await client.post(
                f"{api_url}/chat/completions",
                headers=headers,
                json={
                    "model": vcfg["model_name"],
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "Extract ALL text from this image. Return only the extracted text, nothing else. If no text, describe the image briefly."},
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_data}"}},
                            ],
                        }
                    ],
                    "max_tokens": 2048,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            ocr_result = _THINK_RE.sub("", data.get("choices", [{}])[0].get("message", {}).get("content", "")).strip()
    except Exception as e:
        logger.error(f"OCR API error: {e}")
        raise HTTPException(status_code=502, detail="OCR service error")

    await deps.db.update_ocr_text(chat_id, message_id, ocr_result)
    return {"message_id": message_id, "ocr_text": ocr_result, "cached": False}


@router.post("/api/ai/ocr-batch/{chat_id}")
async def ai_ocr_batch(
    chat_id: int,
    request: Request,
    user: UserContext = Depends(require_auth),
):
    """Queue batch OCR for all un-processed images in a chat."""
    vcfg = await _get_vision_config()
    if not vcfg["api_url"]:
        raise HTTPException(status_code=503, detail="Vision model not configured")

    _check_ai_chat_access(user, chat_id)

    body = await request.json() if request.headers.get("content-type") == "application/json" else {}
    limit = min(body.get("limit", 20), 100)

    pending = await deps.db.get_messages_needing_ocr(chat_id, limit=limit)
    if not pending:
        return {"queued": 0, "message": "All images already processed"}

    api_url = vcfg["api_url"].rstrip("/")
    api_key = vcfg["api_key"]
    model_name = vcfg["model_name"]

    async def _run_batch():
        processed = 0
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                for item in pending:
                    file_path = item["file_path"]
                    abs_path = os.path.join(deps.config.backup_path, file_path) if not os.path.isabs(file_path) else file_path
                    if not os.path.exists(abs_path):
                        continue
                    mime = item.get("mime_type", "image/jpeg") or "image/jpeg"
                    if not mime.startswith("image"):
                        continue
                    try:
                        with open(abs_path, "rb") as f:
                            img_data = base64.b64encode(f.read()).decode()
                        resp = await client.post(
                            f"{api_url}/chat/completions",
                            headers=headers,
                            json={
                                "model": model_name,
                                "messages": [
                                    {
                                        "role": "user",
                                        "content": [
                                            {"type": "text", "text": "Extract ALL text from this image. Return only the extracted text, nothing else. If no text, describe the image briefly."},
                                            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_data}"}},
                                        ],
                                    }
                                ],
                                "max_tokens": 2048,
                            },
                        )
                        resp.raise_for_status()
                        data = resp.json()
                        ocr_result = _THINK_RE.sub("", data.get("choices", [{}])[0].get("message", {}).get("content", "")).strip()
                        await deps.db.update_ocr_text(item["chat_id"], item["message_id"], ocr_result)
                        processed += 1
                    except Exception as e:
                        logger.warning(f"Batch OCR failed for msg {item['message_id']}: {e}")
        except Exception as e:
            logger.error(f"Batch OCR task error: {e}")
        logger.info(f"Batch OCR completed: {processed}/{len(pending)} images processed for chat {chat_id}")

    asyncio.create_task(_run_batch())
    return {"queued": len(pending), "message": f"Processing {len(pending)} images in background"}


@router.post("/api/ai/annotate/{chat_id}/{message_id}")
async def ai_annotate_message(
    chat_id: int,
    message_id: int,
    request: Request,
    user: UserContext = Depends(require_auth),
):
    """AI-annotate a single message (summarize, tag, categorize)."""
    chat_cfg = await _get_chat_config()
    if not chat_cfg["api_key"]:
        raise HTTPException(status_code=503, detail="AI not configured — set API key in Admin -> AI Settings")

    _check_ai_chat_access(user, chat_id)

    body = await request.json()
    instruction = body.get("instruction", "Summarize and tag this message concisely.")

    async with deps.db.db_manager.async_session_factory() as sess:
        result = await sess.execute(
            select(Message).where(and_(Message.chat_id == chat_id, Message.id == message_id))
        )
        msg = result.scalar_one_or_none()
    if not msg:
        raise HTTPException(status_code=404, detail="Message not found")

    msg_text = msg.text or ""
    if msg.ocr_text:
        msg_text += f"\n[OCR from image]: {msg.ocr_text}"

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                f"{chat_cfg['api_url'].rstrip('/')}/chat/completions",
                headers={
                    "Authorization": f"Bearer {chat_cfg['api_key']}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": body.get("model", chat_cfg["model_name"]),
                    "messages": [
                        {"role": "system", "content": "You are an AI inventory agent annotating Telegram messages. Be concise."},
                        {"role": "user", "content": f"{instruction}\n\nMessage:\n{msg_text}"},
                    ],
                    "max_tokens": 512,
                    "temperature": 0.3,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            comment = data.get("choices", [{}])[0].get("message", {}).get("content", "")
    except Exception as e:
        logger.error(f"Annotate API error: {e}")
        raise HTTPException(status_code=502, detail="AI service error")

    await deps.db.update_ai_comment(chat_id, message_id, comment)
    return {"message_id": message_id, "ai_comment": comment}


@router.get("/api/ai/context/{chat_id}")
async def ai_chat_context(
    chat_id: int,
    limit: int = Query(default=30, le=100),
    user: UserContext = Depends(require_auth),
):
    """Get AI-enriched context for a chat (messages + OCR + AI comments)."""
    _check_ai_chat_access(user, chat_id)

    context = await deps.db.get_ai_context_for_chat(chat_id, limit=limit)
    ocr_count = sum(1 for m in context if m.get("ocr_text"))
    annotated_count = sum(1 for m in context if m.get("ai_comment"))
    return {"messages": context, "ocr_count": ocr_count, "annotated_count": annotated_count}


# ---------------------------------------------------------------------------
# Semantic search / embedding
# ---------------------------------------------------------------------------


@router.get("/api/semantic/status")
async def semantic_status(
    chat_id: int = Query(..., description="Chat ID to check"),
    user: UserContext = Depends(require_auth),
):
    """Check embedding progress for a chat."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")
    counts = await deps.db.get_embedding_count(chat_id)
    return counts


@router.post("/api/semantic/embed")
async def trigger_embedding(
    chat_id: int = Query(..., description="Chat ID to embed"),
    limit: int = Query(50, description="Max messages to embed per batch"),
    user: UserContext = Depends(require_master),
):
    """Trigger embedding generation for a chat (master only)."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    emb_cfg = await _get_embedding_config()
    model = emb_cfg["model_name"]

    messages = await deps.db.get_unembedded_messages(chat_id, limit=limit)
    if not messages:
        counts = await deps.db.get_embedding_count(chat_id)
        return {"batch_stored": 0, "message": "All messages already embedded", **counts}

    texts = [m["text"][:2000] for m in messages]

    try:
        vectors = await _call_embedding_api(emb_cfg, texts)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Embedding failed: {e!s}")

    if len(vectors) != len(messages):
        raise HTTPException(status_code=502, detail="Embedding count mismatch")

    embeddings = [
        {"message_id": messages[i]["id"], "embedding": vectors[i]} for i in range(len(messages))
    ]
    stored = await deps.db.store_embeddings(chat_id, embeddings, model)
    counts = await deps.db.get_embedding_count(chat_id)
    return {"batch_stored": stored, **counts}


@router.get("/api/semantic/search")
async def semantic_search_endpoint(
    q: str = Query(..., min_length=2, description="Search query"),
    chat_id: int = Query(..., description="Chat ID to search"),
    limit: int = Query(20, ge=1, le=100),
    user: UserContext = Depends(require_auth),
):
    """Semantic search using embeddings."""
    user_chat_ids = get_user_chat_ids(user)
    if user_chat_ids is not None and chat_id not in user_chat_ids:
        raise HTTPException(status_code=403, detail="Access denied")

    emb_cfg = await _get_embedding_config()

    try:
        vectors = await _call_embedding_api(emb_cfg, q)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Embedding query failed: {e!s}")

    query_embedding = vectors[0] if vectors else []
    if not query_embedding:
        raise HTTPException(status_code=502, detail="Empty embedding returned")

    results = await deps.db.semantic_search(chat_id, query_embedding, limit=limit)
    return {"results": results, "total": len(results), "method": "semantic"}


@router.get("/api/notifications/settings")
async def get_notification_settings(
    auth_cookie: str | None = Cookie(default=None, alias=AUTH_COOKIE_NAME),
):
    """Get notification settings for the viewer."""
    if AUTH_ENABLED:
        session = (await _resolve_session(auth_cookie)) if auth_cookie else None
        if not session or time.time() - session.created_at > AUTH_SESSION_SECONDS:
            return {"enabled": False, "reason": "Not authenticated"}

    notifications_active = deps.config.enable_notifications or deps.config.push_notifications in ("basic", "full")

    return {
        "enabled": notifications_active,
        "mode": deps.config.push_notifications,
        "websocket_url": "/ws/updates",
    }
