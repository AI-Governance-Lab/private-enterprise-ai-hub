"""
LiteLLM Custom Provider for Google Gemini Omni 1.2 Flash (Interactions API)
===========================================================================
Bridges OpenAI-compatible `/v1/chat/completions` requests from Open WebUI to the
`gemini-omni-1.2-flash` Interactions API schema (`input` -> `steps` with
`thought` and `model_output` `video/mp4`).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterator, Optional, Union

import httpx
import litellm

try:
    from litellm import CustomLLM
except ImportError:
    class CustomLLM:  # type: ignore[no-redef]
        """Fallback CustomLLM base class for LiteLLM environments < 1.34."""
        pass

try:
    from litellm.types.utils import GenericStreamingChunk, ModelResponse
except ImportError:
    ModelResponse = getattr(litellm, "ModelResponse", object)  # type: ignore[assignment,misc]

    class GenericStreamingChunk(dict):  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            self.__dict__.update(kwargs)

DEFAULT_MODEL_ID = "gemini-omni-1.2-flash"
UPLOADS_DIR = os.getenv("OPENWEBUI_UPLOADS_DIR", "/app/backend/data/uploads")
WEBUI_DB = os.getenv("OPENWEBUI_DB", "/app/backend/data/webui.db")
STUDIO_CATALOG_PATH = os.getenv(
    "STUDIO_CATALOG_PATH", "/app/backend/data/video_studio_catalog.json"
)
POLL_INTERVAL_SECONDS = float(os.getenv("GEMINI_OMNI_POLL_INTERVAL_S", "2.0"))
MAX_POLL_ATTEMPTS = int(os.getenv("GEMINI_OMNI_MAX_POLL_ATTEMPTS", "90"))


def _strip_provider_prefix(model: str) -> str:
    """Strip LiteLLM provider prefix (e.g. 'gemini_interactions/gemini-omni-1.2-flash')."""
    if not model:
        return DEFAULT_MODEL_ID
    if "/" in model:
        return model.split("/", 1)[1]
    return model


def _get_gcp_access_token() -> Optional[str]:
    """Obtain a Google Cloud OAuth2 Bearer token from GOOGLE_APPLICATION_CREDENTIALS."""
    try:
        import google.auth
        from google.auth.transport.requests import Request

        creds, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        if not creds.valid:
            creds.refresh(Request())
        return creds.token
    except Exception:
        return None


def _resolve_webui_file_bytes(file_id: str, user_id: str) -> Optional[tuple[bytes, str, str]]:
    """Return (bytes, mime_type, filename) for an Open WebUI file owned by `user_id` (admins: any file)."""
    if not user_id or user_id == "system" or not os.path.exists(WEBUI_DB):
        return None
    try:
        conn = sqlite3.connect(WEBUI_DB, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT path, filename, meta, user_id FROM file WHERE id = ?", (file_id,)
            ).fetchone()
            if not row:
                return None
            path_str, filename, meta_json, owner_id = row
            if owner_id != user_id:
                role = conn.execute("SELECT role FROM user WHERE id = ?", (user_id,)).fetchone()
                if not role or role[0] != "admin":
                    return None
        finally:
            conn.close()

        if not path_str or not os.path.exists(path_str):
            return None
        mime_type = None
        if meta_json:
            try:
                mime_type = json.loads(meta_json).get("content_type")
            except Exception:
                pass
        if not mime_type:
            mime_type = mimetypes.guess_type(filename or path_str)[0] or "application/octet-stream"
        return Path(path_str).read_bytes(), mime_type, filename or Path(path_str).name
    except Exception:
        return None


def _modality_type_from_mime(mime_type: str) -> str:
    """Map a MIME type to Interactions API input item type ('image', 'video', 'audio')."""
    m = (mime_type or "").lower()
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/"):
        return "audio"
    return "image"


def _parse_data_uri(uri: str) -> Optional[tuple[str, str]]:
    """Parse `data:<mime>;base64,<b64>` into (mime_type, base64_data)."""
    if not uri.startswith("data:") or "," not in uri:
        return None
    header, b64_data = uri.split(",", 1)
    mime_part = header[5:].split(";")[0].strip() or "application/octet-stream"
    return mime_part, b64_data.strip()


def build_interactions_request(
    model: str,
    messages: list[dict[str, Any]],
    optional_params: Optional[dict[str, Any]] = None,
    user_id: str = "system",
) -> dict[str, Any]:
    """
    Convert OpenAI-compatible `messages` (or explicit `input` list) into the
    Gemini Interactions API payload:
    {
      "model": "gemini-omni-1.2-flash",
      "input": [
        {"type": "text", "text": "TEXT_PROMPT"},
        ...
      ]
    }
    """
    clean_model = _strip_provider_prefix(model)
    opt = optional_params or {}

    explicit_input = opt.get("input")
    if isinstance(explicit_input, list) and explicit_input:
        return {
            "model": clean_model,
            "input": explicit_input,
        }

    input_items: list[dict[str, Any]] = []
    system_prompts: list[str] = []

    for msg in messages or []:
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if role == "system" and isinstance(content, str) and content.strip():
            system_prompts.append(content.strip())
            continue

        if isinstance(content, str):
            text_val = content.strip()
            for fid in re.findall(
                r"/api/v1/files/([0-9a-fA-F\-]{36})", text_val
            ):
                resolved = _resolve_webui_file_bytes(fid, user_id)
                if resolved:
                    raw_bytes, mime_type, _fname = resolved
                    input_items.append(
                        {
                            "type": _modality_type_from_mime(mime_type),
                            "data": base64.b64encode(raw_bytes).decode("ascii"),
                            "mime_type": mime_type,
                        }
                    )
            if text_val:
                input_items.append({"type": "text", "text": text_val})

        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type", "")
                if ptype == "text":
                    t = (part.get("text") or "").strip()
                    if t:
                        input_items.append({"type": "text", "text": t})
                elif ptype in ("image", "video", "audio") and part.get("data"):
                    input_items.append(
                        {
                            "type": ptype,
                            "data": part["data"],
                            "mime_type": part.get(
                                "mime_type",
                                "video/mp4"
                                if ptype == "video"
                                else ("audio/mp3" if ptype == "audio" else "image/jpeg"),
                            ),
                        }
                    )
                elif ptype == "image_url":
                    img_obj = part.get("image_url") or {}
                    url = (
                        img_obj.get("url", "")
                        if isinstance(img_obj, dict)
                        else str(img_obj)
                    )
                    parsed = _parse_data_uri(url)
                    if parsed:
                        mime_type, b64_data = parsed
                        input_items.append(
                            {
                                "type": _modality_type_from_mime(mime_type),
                                "data": b64_data,
                                "mime_type": mime_type,
                            }
                        )
                    else:
                        m_fid = re.search(
                            r"/api/v1/files/([0-9a-fA-F\-]{36})", url
                        )
                        if m_fid:
                            resolved = _resolve_webui_file_bytes(m_fid.group(1), user_id)
                            if resolved:
                                raw_bytes, mime_type, _ = resolved
                                input_items.append(
                                    {
                                        "type": _modality_type_from_mime(mime_type),
                                        "data": base64.b64encode(raw_bytes).decode(
                                            "ascii"
                                        ),
                                        "mime_type": mime_type,
                                    }
                                )
                elif ptype == "input_audio":
                    audio_obj = part.get("input_audio") or {}
                    b64_data = audio_obj.get("data", "")
                    fmt = (audio_obj.get("format") or "mp3").lower()
                    mime_type = "audio/wav" if fmt == "wav" else "audio/mpeg"
                    if b64_data:
                        input_items.append(
                            {
                                "type": "audio",
                                "data": b64_data,
                                "mime_type": mime_type,
                            }
                        )

    if system_prompts:
        sys_prefix = "\n".join(system_prompts)
        if input_items and input_items[0].get("type") == "text":
            input_items[0]["text"] = f"{sys_prefix}\n\n{input_items[0]['text']}"
        else:
            input_items.insert(0, {"type": "text", "text": sys_prefix})

    if not input_items:
        input_items.append({"type": "text", "text": "Generate a creative video."})

    return {
        "model": clean_model,
        "input": input_items,
    }


def _decode_video_bytes(raw_data: str) -> bytes:
    """Decode base64 or data-URI video payload into raw MP4 bytes."""
    cleaned = (raw_data or "").strip()
    if cleaned.startswith("data:") and "," in cleaned:
        cleaned = cleaned.split(",", 1)[1].strip()
    try:
        decoded = base64.b64decode(cleaned, validate=False)
        if len(decoded) >= 16:
            return decoded
    except Exception:
        pass
    return cleaned.encode("utf-8")


def _register_video_in_webui(
    video_bytes: bytes,
    filename: str,
    mime_type: str = "video/mp4",
    user_id: str = "system",
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Save generated video into Open WebUI uploads, `webui.db`, and Studio Catalog."""
    file_id = str(uuid.uuid4())
    safe_name = Path(filename).name
    uploads_path = Path(UPLOADS_DIR)
    try:
        uploads_path.mkdir(parents=True, exist_ok=True)
    except Exception:
        uploads_path = Path("/tmp/openwebui-uploads")
        uploads_path.mkdir(parents=True, exist_ok=True)

    disk_path = uploads_path / f"{file_id}_{safe_name}"
    disk_path.write_bytes(video_bytes)

    now_sec = int(time.time())
    file_hash = hashlib.sha256(video_bytes).hexdigest()
    meta_dict = {
        "name": safe_name,
        "content_type": mime_type,
        "size": len(video_bytes),
        "file_hash": file_hash,
        "data": metadata or {},
    }

    registered_in_db = False
    resolved_uid = user_id or "system"
    if os.path.exists(WEBUI_DB):
        try:
            conn = sqlite3.connect(WEBUI_DB, timeout=10.0)
            try:
                if not resolved_uid or resolved_uid == "system":
                    row = conn.execute(
                        "SELECT id FROM user WHERE role = 'admin' ORDER BY created_at ASC LIMIT 1"
                    ).fetchone()
                    if row and row[0]:
                        resolved_uid = row[0]
                conn.execute(
                    "INSERT INTO file (id, user_id, filename, meta, created_at, "
                    "hash, data, updated_at, path) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        file_id,
                        resolved_uid,
                        safe_name,
                        json.dumps(meta_dict),
                        now_sec,
                        file_hash,
                        json.dumps(
                            {
                                "status": "completed",
                                "source": "gemini-omni-1.2-flash",
                                **(metadata or {}),
                            }
                        ),
                        now_sec,
                        str(disk_path),
                    ),
                )
                conn.commit()
                registered_in_db = True
            finally:
                conn.close()
        except Exception:
            registered_in_db = False

    record = {
        "file_id": file_id,
        "user_id": resolved_uid,
        "filename": safe_name,
        "mime_type": mime_type,
        "size_bytes": len(video_bytes),
        "path": str(disk_path),
        "registered_in_db": registered_in_db,
        "content_url": f"/api/v1/files/{file_id}/content",
        "download_url": f"/api/v1/files/{file_id}/content?attachment=true",
        "created_at": datetime.now(timezone.utc).isoformat(),
        **(metadata or {}),
    }

    try:
        cat_path = Path(STUDIO_CATALOG_PATH)
        cat_path.parent.mkdir(parents=True, exist_ok=True)
        existing: list[dict[str, Any]] = []
        if cat_path.exists():
            try:
                existing = json.loads(cat_path.read_text(encoding="utf-8"))
                if not isinstance(existing, list):
                    existing = []
            except Exception:
                existing = []
        existing.insert(0, record)
        cat_path.write_text(
            json.dumps(existing[:200], indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass

    return record


def parse_interactions_response(
    payload: dict[str, Any],
    prompt_hint: str = "",
    user_id: str = "system",
) -> dict[str, Any]:
    """
    Parse an Interactions API response (`object == 'interaction'`) containing:
      - `steps` with `type == 'thought'` and `type == 'model_output'`
      - `usage` with `total_tokens`, `total_input_tokens`, `total_output_tokens`,
        `total_thought_tokens`, `input_tokens_by_modality`
    and register any generated `video/mp4` outputs in Open WebUI's file store.
    """
    interaction_id = payload.get("id") or f"inter_{uuid.uuid4().hex[:16]}"
    model_name = payload.get("model") or DEFAULT_MODEL_ID
    status = payload.get("status") or "completed"
    usage = payload.get("usage") or {}

    total_input_tokens = int(usage.get("total_input_tokens") or 0)
    total_output_tokens = int(usage.get("total_output_tokens") or 0)
    total_thought_tokens = int(usage.get("total_thought_tokens") or 0)
    total_tokens = int(
        usage.get("total_tokens")
        or (total_input_tokens + total_output_tokens + total_thought_tokens)
    )

    thoughts: list[str] = []
    text_outputs: list[str] = []
    videos: list[dict[str, Any]] = []

    for step in payload.get("steps") or []:
        if not isinstance(step, dict):
            continue
        stype = step.get("type")
        if stype == "thought":
            for item in step.get("summary") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    t = (item.get("text") or "").strip()
                    if t:
                        thoughts.append(t)
        elif stype == "model_output":
            for item in step.get("content") or []:
                if not isinstance(item, dict):
                    continue
                ctype = item.get("type")
                if ctype == "text":
                    t = (item.get("text") or "").strip()
                    if t:
                        text_outputs.append(t)
                elif ctype == "video":
                    raw_data = item.get("data") or ""
                    mime_type = item.get("mime_type") or "video/mp4"
                    ext = ".mp4" if "mp4" in mime_type else ".webm"
                    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                    filename = f"gemini_omni_studio_{ts}_{uuid.uuid4().hex[:6]}{ext}"
                    video_bytes = _decode_video_bytes(raw_data)
                    reg = _register_video_in_webui(
                        video_bytes=video_bytes,
                        filename=filename,
                        mime_type=mime_type,
                        user_id=user_id,
                        metadata={
                            "interaction_id": interaction_id,
                            "model": model_name,
                            "prompt": prompt_hint[:500],
                            "thoughts": "\n\n".join(thoughts),
                            "usage": usage,
                        },
                    )
                    videos.append(reg)

    markdown_sections: list[str] = []
    if thoughts:
        thought_block = "\n\n".join(thoughts)
        markdown_sections.append(
            f"<details>\n<summary>🧠 <b>Model Thoughts ({total_thought_tokens} tokens)</b></summary>\n\n{thought_block}\n\n</details>"
        )

    if text_outputs:
        markdown_sections.append("\n\n".join(text_outputs))

    if videos:
        for idx, v in enumerate(videos, start=1):
            label = f"Studio Video #{idx}" if len(videos) > 1 else "Generated Studio Video"
            markdown_sections.append(
                f"🎬 **{label}** (`{v['filename']}`, `{v['mime_type']}`)\n\n"
                f"<video controls preload=\"metadata\" style=\"max-width: 100%; border-radius: 12px;\" "
                f"src=\"{v['content_url']}\"></video>\n\n"
                f"- ▶️ [Open Video Player]({v['content_url']})\n"
                f"- ⬇️ [Download MP4 (`{v['filename']}`)]({v['download_url']})"
            )

    if not markdown_sections:
        markdown_sections.append(
            f"Interaction `{interaction_id}` completed with status `{status}`."
        )

    return {
        "interaction_id": interaction_id,
        "model": model_name,
        "status": status,
        "thoughts": thoughts,
        "text_outputs": text_outputs,
        "videos": videos,
        "usage": {
            "prompt_tokens": total_input_tokens,
            "completion_tokens": total_output_tokens + total_thought_tokens,
            "total_tokens": total_tokens,
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "total_thought_tokens": total_thought_tokens,
            "input_tokens_by_modality": usage.get("input_tokens_by_modality", []),
        },
        "formatted_markdown": "\n\n".join(markdown_sections),
    }


def _build_interactions_urls(
    clean_model: str,
    litellm_params: dict[str, Any],
    api_base: Optional[str] = None,
    api_key: Optional[str] = None,
) -> tuple[str, dict[str, str]]:
    """Build the upstream Interactions API URL and headers for Vertex AI or Gemini API."""
    headers = {"Content-Type": "application/json"}

    explicit_base = (
        api_base
        or litellm_params.get("api_base")
        or os.getenv("GEMINI_INTERACTIONS_API_BASE")
    )
    gemini_key = (
        api_key
        or litellm_params.get("api_key")
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_API_KEY")
    )

    if explicit_base:
        base = explicit_base.rstrip("/")
        if gemini_key:
            headers["x-goog-api-key"] = str(gemini_key)
            headers["Authorization"] = f"Bearer {gemini_key}"
        else:
            token = _get_gcp_access_token()
            if token:
                headers["Authorization"] = f"Bearer {token}"
        url = base if base.endswith("/interactions") else f"{base}/interactions"
        return url, headers

    if gemini_key and not str(gemini_key).startswith("os.environ/"):
        headers["x-goog-api-key"] = str(gemini_key)
        return (
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            headers,
        )

    project = (
        litellm_params.get("vertex_project")
        or os.getenv("GCP_PROJECT_ID")
        or "your-gcp-project-id"
    )
    if str(project).startswith("os.environ/"):
        env_key = str(project).split("/", 1)[1]
        project = os.getenv(env_key, "your-gcp-project-id")

    location = litellm_params.get("vertex_location") or "global"
    token = _get_gcp_access_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    host = (
        "aiplatform.googleapis.com"
        if location == "global"
        else f"{location}-aiplatform.googleapis.com"
    )
    url = (
        f"https://{host}/v1beta1/projects/{project}/locations/{location}/interactions"
    )
    return url, headers


def _header_user_id(headers: Any) -> str:
    if isinstance(headers, Mapping):
        for k, v in headers.items():
            if str(k).lower() == "x-openwebui-user-id" and isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _extract_user_id(
    optional_params: Optional[dict] = None,
    headers: Optional[dict] = None,
    litellm_params: Optional[dict] = None,
) -> str:
    """Resolve the Open WebUI user ID, preferring the X-OpenWebUI-User-Id header."""
    # Open WebUI sets this header server-side; body fields can be overridden by
    # chat users through custom params, so they are only a fallback.
    lmeta = (litellm_params or {}).get("metadata")
    for source in (headers, lmeta.get("headers") if isinstance(lmeta, Mapping) else None):
        uid = _header_user_id(source)
        if uid:
            return uid
    opt = optional_params or {}
    for key in ("webui_user_id", "user"):
        val = opt.get(key)
        if isinstance(val, str) and val.strip() and val.strip() != "system":
            return val.strip()
    meta = opt.get("metadata")
    if isinstance(meta, dict):
        for key in ("webui_user_id", "user_api_key_end_user_id", "user_id"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip() and val.strip() != "system":
                return val.strip()
    return "system"


def _merge_safe_upstream_headers(
    req_headers: dict[str, str], extra_headers: Optional[dict]
) -> None:
    """Merge non-conflicting headers without overwriting upstream GCP auth or forwarding internal WebUI headers."""
    if not isinstance(extra_headers, dict):
        return
    for k, v in extra_headers.items():
        kl = str(k).lower()
        if kl in ("authorization", "host", "content-length") or kl.startswith("x-openwebui-"):
            continue
        req_headers[k] = v


class GeminiInteractionsHandler(CustomLLM):
    """LiteLLM CustomLLM handler for `gemini-omni-1.2-flash` Interactions API."""

    def _prepare_call(
        self,
        model: str,
        messages: list,
        api_base: Optional[str],
        api_key: Optional[str],
        optional_params: Optional[dict],
        litellm_params: Optional[dict],
        user_id: str = "system",
    ) -> tuple[dict[str, Any], str, dict[str, str], str]:
        opt = optional_params or {}
        lparams = litellm_params or {}
        req_body = build_interactions_request(model, messages, opt, user_id)
        url, headers = _build_interactions_urls(
            req_body["model"], lparams, api_base=api_base, api_key=api_key
        )
        prompt_texts = [
            item.get("text", "")
            for item in req_body.get("input", [])
            if item.get("type") == "text"
        ]
        prompt_hint = " ".join(prompt_texts).strip()
        return req_body, url, headers, prompt_hint

    def _build_model_response(
        self,
        parsed: dict[str, Any],
        model_response: Optional[ModelResponse] = None,
    ) -> ModelResponse:
        resp = model_response or litellm.ModelResponse()
        resp.id = parsed["interaction_id"]
        resp.model = parsed["model"]
        resp.object = "chat.completion"
        resp.choices[0].message.role = "assistant"
        resp.choices[0].message.content = parsed["formatted_markdown"]
        resp.choices[0].finish_reason = "stop"
        u = parsed["usage"]
        resp.usage = litellm.Usage(
            prompt_tokens=u["prompt_tokens"],
            completion_tokens=u["completion_tokens"],
            total_tokens=u["total_tokens"],
        )
        resp._hidden_params["interaction_result"] = parsed
        return resp

    def completion(
        self,
        model: str,
        messages: list,
        api_base: Optional[str] = None,
        custom_prompt_dict: dict = {},
        model_response: Optional[ModelResponse] = None,
        print_verbose: Optional[Callable] = None,
        encoding: Any = None,
        api_key: Any = None,
        logging_obj: Any = None,
        optional_params: Optional[dict] = None,
        acompletion: Any = None,
        litellm_params: Optional[dict] = None,
        logger_fn: Any = None,
        headers: Optional[dict] = None,
        timeout: Optional[Union[float, httpx.Timeout]] = None,
        client: Any = None,
    ) -> ModelResponse:
        opt = optional_params or {}
        req_user_id = _extract_user_id(opt, headers, litellm_params)
        if isinstance(opt.get("mock_interaction_response"), dict):
            parsed = parse_interactions_response(
                opt["mock_interaction_response"], prompt_hint="mock", user_id=req_user_id
            )
            return self._build_model_response(parsed, model_response)

        req_body, url, req_headers, prompt_hint = self._prepare_call(
            model, messages, api_base, api_key, opt, litellm_params, req_user_id
        )
        _merge_safe_upstream_headers(req_headers, headers)

        req_timeout = float(timeout) if isinstance(timeout, (int, float)) else 180.0
        with httpx.Client(timeout=req_timeout) as http_client:
            r = http_client.post(url, headers=req_headers, json=req_body)
            r.raise_for_status()
            data = r.json()

            attempts = 0
            while (
                isinstance(data, dict)
                and data.get("status") in ("in_progress", "processing", "queued")
                and data.get("id")
                and attempts < MAX_POLL_ATTEMPTS
            ):
                time.sleep(POLL_INTERVAL_SECONDS)
                attempts += 1
                poll_url = f"{url.rstrip('/')}/{data['id']}"
                pr = http_client.get(poll_url, headers=req_headers)
                pr.raise_for_status()
                data = pr.json()

        parsed = parse_interactions_response(
            data, prompt_hint=prompt_hint, user_id=req_user_id
        )
        return self._build_model_response(parsed, model_response)

    async def acompletion(
        self,
        model: str,
        messages: list,
        api_base: Optional[str] = None,
        custom_prompt_dict: dict = {},
        model_response: Optional[ModelResponse] = None,
        print_verbose: Optional[Callable] = None,
        encoding: Any = None,
        api_key: Any = None,
        logging_obj: Any = None,
        optional_params: Optional[dict] = None,
        acompletion: Any = None,
        litellm_params: Optional[dict] = None,
        logger_fn: Any = None,
        headers: Optional[dict] = None,
        timeout: Optional[Union[float, httpx.Timeout]] = None,
        client: Any = None,
    ) -> ModelResponse:
        opt = optional_params or {}
        req_user_id = _extract_user_id(opt, headers, litellm_params)
        if isinstance(opt.get("mock_interaction_response"), dict):
            parsed = parse_interactions_response(
                opt["mock_interaction_response"], prompt_hint="mock", user_id=req_user_id
            )
            return self._build_model_response(parsed, model_response)

        req_body, url, req_headers, prompt_hint = self._prepare_call(
            model, messages, api_base, api_key, opt, litellm_params, req_user_id
        )
        _merge_safe_upstream_headers(req_headers, headers)

        req_timeout = float(timeout) if isinstance(timeout, (int, float)) else 180.0
        async with httpx.AsyncClient(timeout=req_timeout) as http_client:
            r = await http_client.post(url, headers=req_headers, json=req_body)
            r.raise_for_status()
            data = r.json()

            attempts = 0
            while (
                isinstance(data, dict)
                and data.get("status") in ("in_progress", "processing", "queued")
                and data.get("id")
                and attempts < MAX_POLL_ATTEMPTS
            ):
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
                attempts += 1
                poll_url = f"{url.rstrip('/')}/{data['id']}"
                pr = await http_client.get(poll_url, headers=req_headers)
                pr.raise_for_status()
                data = pr.json()

        parsed = parse_interactions_response(
            data, prompt_hint=prompt_hint, user_id=req_user_id
        )
        return self._build_model_response(parsed, model_response)

    def streaming(
        self,
        model: str,
        messages: list,
        api_base: Optional[str] = None,
        custom_prompt_dict: dict = {},
        model_response: Optional[ModelResponse] = None,
        print_verbose: Optional[Callable] = None,
        encoding: Any = None,
        api_key: Any = None,
        logging_obj: Any = None,
        optional_params: Optional[dict] = None,
        acompletion: Any = None,
        litellm_params: Optional[dict] = None,
        logger_fn: Any = None,
        headers: Optional[dict] = None,
        timeout: Optional[Union[float, httpx.Timeout]] = None,
        client: Any = None,
    ) -> Iterator[GenericStreamingChunk]:
        resp = self.completion(
            model=model,
            messages=messages,
            api_base=api_base,
            custom_prompt_dict=custom_prompt_dict,
            model_response=model_response,
            print_verbose=print_verbose,
            encoding=encoding,
            api_key=api_key,
            logging_obj=logging_obj,
            optional_params=optional_params,
            acompletion=acompletion,
            litellm_params=litellm_params,
            logger_fn=logger_fn,
            headers=headers,
            timeout=timeout,
            client=client,
        )
        text = resp.choices[0].message.content or ""
        yield GenericStreamingChunk(
            text=text,
            is_finished=True,
            finish_reason="stop",
            usage={
                "prompt_tokens": resp.usage.prompt_tokens,
                "completion_tokens": resp.usage.completion_tokens,
                "total_tokens": resp.usage.total_tokens,
            },
            index=0,
            tool_use=None,
        )

    async def astreaming(
        self,
        model: str,
        messages: list,
        api_base: Optional[str] = None,
        custom_prompt_dict: dict = {},
        model_response: Optional[ModelResponse] = None,
        print_verbose: Optional[Callable] = None,
        encoding: Any = None,
        api_key: Any = None,
        logging_obj: Any = None,
        optional_params: Optional[dict] = None,
        acompletion: Any = None,
        litellm_params: Optional[dict] = None,
        logger_fn: Any = None,
        headers: Optional[dict] = None,
        timeout: Optional[Union[float, httpx.Timeout]] = None,
        client: Any = None,
    ) -> AsyncIterator[GenericStreamingChunk]:
        resp = await self.acompletion(
            model=model,
            messages=messages,
            api_base=api_base,
            custom_prompt_dict=custom_prompt_dict,
            model_response=model_response,
            print_verbose=print_verbose,
            encoding=encoding,
            api_key=api_key,
            logging_obj=logging_obj,
            optional_params=optional_params,
            acompletion=acompletion,
            litellm_params=litellm_params,
            logger_fn=logger_fn,
            headers=headers,
            timeout=timeout,
            client=client,
        )
        text = resp.choices[0].message.content or ""
        yield GenericStreamingChunk(
            text=text,
            is_finished=True,
            finish_reason="stop",
            usage={
                "prompt_tokens": resp.usage.prompt_tokens,
                "completion_tokens": resp.usage.completion_tokens,
                "total_tokens": resp.usage.total_tokens,
            },
            index=0,
            tool_use=None,
        )


gemini_interactions_handler = GeminiInteractionsHandler()






