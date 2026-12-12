"""
LiteLLM Custom Provider for Gemini Image Models
================================================
Bridges OpenAI-compatible `/v1/chat/completions` requests from Open WebUI to the
Vertex AI `generateContent` endpoint for image-capable Gemini models:

  - `gemini-nano-banana-2.1`  (TEXT + IMAGE, with thinking_config + 2K/16:9 image_config)
  - `gemini-2.5-flash-image`  (TEXT + IMAGE)

Generated images (`inlineData`) are decoded, saved into the Open WebUI uploads
volume, registered in `webui.db`, and surfaced back to the chat as inline
markdown image links.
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
        """Fallback CustomLLM base class for older LiteLLM environments."""
        pass

try:
    from litellm.types.utils import GenericStreamingChunk, ModelResponse
except ImportError:
    ModelResponse = getattr(litellm, "ModelResponse", object)  # type: ignore[assignment,misc]

    class GenericStreamingChunk(dict):  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            self.__dict__.update(kwargs)

DEFAULT_MODEL_ID = "gemini-2.5-flash-image"
THINKING_MODELS = {"gemini-nano-banana-2.1"}
UPLOADS_DIR = os.getenv("OPENWEBUI_UPLOADS_DIR", "/app/backend/data/uploads")
WEBUI_DB = os.getenv("OPENWEBUI_DB", "/app/backend/data/webui.db")
IMAGE_STUDIO_CATALOG_PATH = os.getenv(
    "IMAGE_STUDIO_CATALOG_PATH", "/app/backend/data/image_studio_catalog.json"
)


def _strip_provider_prefix(model: str) -> str:
    """Strip the LiteLLM provider prefix (e.g. 'gemini_image/gemini-nano-banana-2.1')."""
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


def _parse_data_uri(uri: str) -> Optional[tuple[str, str]]:
    """Parse `data:<mime>;base64,<b64>` into (mime_type, base64_data)."""
    if not uri.startswith("data:") or "," not in uri:
        return None
    header, b64_data = uri.split(",", 1)
    mime_part = header[5:].split(";")[0].strip() or "application/octet-stream"
    return mime_part, b64_data.strip()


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

def _build_generate_content_request(
    model: str,
    messages: list[dict[str, Any]],
    optional_params: Optional[dict[str, Any]] = None,
    user_id: str = "system",
) -> dict[str, Any]:
    """
    Convert OpenAI-compatible `messages` into the Vertex AI `generateContent`
    payload, with `response_modalities=["TEXT","IMAGE"]` plus per-model extras.
    """
    clean_model = _strip_provider_prefix(model)
    opt = optional_params or {}

    contents: list[dict[str, Any]] = []
    system_prompts: list[str] = []

    for msg in messages or []:
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if role == "system":
            if isinstance(content, str) and content.strip():
                system_prompts.append(content.strip())
            continue

        vrole = "model" if role == "assistant" else "user"
        parts: list[dict[str, Any]] = []

        if isinstance(content, str):
            text_val = content.strip()
            for fid in re.findall(r"/api/v1/files/([0-9a-fA-F\-]{36})", text_val):
                resolved = _resolve_webui_file_bytes(fid, user_id)
                if resolved:
                    raw_bytes, mime_type, _fname = resolved
                    parts.append({
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": base64.b64encode(raw_bytes).decode("ascii"),
                        }
                    })
            if text_val:
                parts.append({"text": text_val})

        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    t = (part.get("text") or "").strip()
                    if t:
                        parts.append({"text": t})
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
                        parts.append({"inline_data": {"mime_type": mime_type, "data": b64_data}})
                    else:
                        m_fid = re.search(r"/api/v1/files/([0-9a-fA-F\-]{36})", url)
                        if m_fid:
                            resolved = _resolve_webui_file_bytes(m_fid.group(1), user_id)
                            if resolved:
                                raw_bytes, mime_type, _ = resolved
                                parts.append({
                                    "inline_data": {
                                        "mime_type": mime_type,
                                        "data": base64.b64encode(raw_bytes).decode("ascii"),
                                    }
                                })

        if parts:
            contents.append({"role": vrole, "parts": parts})

    req: dict[str, Any] = {"contents": contents}
    if system_prompts:
        req["system_instruction"] = {"parts": [{"text": "\n".join(system_prompts)}]}

    gen_config: dict[str, Any] = {"response_modalities": ["TEXT", "IMAGE"]}
    if clean_model in THINKING_MODELS:
        gen_config["image_config"] = {"aspect_ratio": "16:9"}
        gen_config["thinking_config"] = {
            "thinking_level": "MEDIUM",
            "include_thoughts": True,
        }
    if isinstance(opt.get("generation_config"), dict):
        gen_config.update(opt["generation_config"])
    if isinstance(opt.get("image_config"), dict):
        gen_config["image_config"] = opt["image_config"]
    if isinstance(opt.get("thinking_config"), dict):
        gen_config["thinking_config"] = opt["thinking_config"]

    req["generation_config"] = gen_config
    return req


def _build_generate_content_urls(
    clean_model: str,
    litellm_params: dict[str, Any],
    api_base: Optional[str] = None,
    api_key: Optional[str] = None,
) -> tuple[str, dict[str, str]]:
    """Build the upstream `generateContent` URL and headers (Vertex AI or Gemini API)."""
    headers = {"Content-Type": "application/json"}

    explicit_base = (
        api_base
        or litellm_params.get("api_base")
        or os.getenv("GEMINI_IMAGE_API_BASE")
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
        else:
            token = _get_gcp_access_token()
            if token:
                headers["Authorization"] = f"Bearer {token}"
        url = (
            base if base.endswith(":generateContent")
            else f"{base}/models/{clean_model}:generateContent"
        )
        return url, headers

    if gemini_key and not str(gemini_key).startswith("os.environ/"):
        headers["x-goog-api-key"] = str(gemini_key)
        return (
            f"https://generativelanguage.googleapis.com/v1beta/models/{clean_model}:generateContent",
            headers,
        )

    project = litellm_params.get("vertex_project") or os.getenv("GCP_PROJECT_ID") or "your-gcp-project-id"
    if str(project).startswith("os.environ/"):
        env_key = str(project).split("/", 1)[1]
        project = os.getenv(env_key, "your-gcp-project-id")
    location = litellm_params.get("vertex_location") or "global"
    token = _get_gcp_access_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    url = (
        f"https://{host}/v1/projects/{project}/locations/{location}"
        f"/publishers/google/models/{clean_model}:generateContent"
    )
    return url, headers


def _register_image_in_webui(
    image_bytes: bytes,
    filename: str,
    mime_type: str = "image/png",
    user_id: str = "system",
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Save a generated image into Open WebUI uploads, `webui.db`, and the catalog."""
    file_id = str(uuid.uuid4())
    safe_name = Path(filename).name
    uploads_path = Path(UPLOADS_DIR)
    try:
        uploads_path.mkdir(parents=True, exist_ok=True)
    except Exception:
        uploads_path = Path("/tmp/openwebui-uploads")
        uploads_path.mkdir(parents=True, exist_ok=True)

    disk_path = uploads_path / f"{file_id}_{safe_name}"
    disk_path.write_bytes(image_bytes)

    now_sec = int(time.time())
    file_hash = hashlib.sha256(image_bytes).hexdigest()
    meta_dict = {
        "name": safe_name,
        "content_type": mime_type,
        "size": len(image_bytes),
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
                                "source": "gemini-image-studio",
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
        "size_bytes": len(image_bytes),
        "path": str(disk_path),
        "registered_in_db": registered_in_db,
        "content_url": f"/api/v1/files/{file_id}/content",
        "download_url": f"/api/v1/files/{file_id}/content?attachment=true",
        "created_at": datetime.now(timezone.utc).isoformat(),
        **(metadata or {}),
    }

    try:
        cat_path = Path(IMAGE_STUDIO_CATALOG_PATH)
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


def parse_generate_content_response(
    payload: dict[str, Any],
    prompt_hint: str = "",
    user_id: str = "system",
) -> dict[str, Any]:
    """
    Parse the Vertex AI `generateContent` response (`candidates[].content.parts[]`)
    containing `text`, `thought` (true) parts and `inlineData` image parts, and
    register generated images into Open WebUI's file store.
    """
    resp_id = payload.get("name") or f"img_{uuid.uuid4().hex[:16]}"
    model_name = (
        payload.get("modelVersion")
        or payload.get("model")
        or DEFAULT_MODEL_ID
    )
    usage_meta = payload.get("usageMetadata") or {}
    prompt_tokens = int(usage_meta.get("promptTokenCount") or 0)
    completion_tokens = int(usage_meta.get("candidatesTokenCount") or 0)
    total_tokens = int(
        usage_meta.get("totalTokenCount") or (prompt_tokens + completion_tokens)
    )

    thoughts: list[str] = []
    text_outputs: list[str] = []
    images: list[dict[str, Any]] = []

    for cand in payload.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("thought") is True and "text" in part:
                t = (part.get("text") or "").strip()
                if t:
                    thoughts.append(t)
            elif "text" in part:
                t = (part.get("text") or "").strip()
                if t:
                    text_outputs.append(t)
            if "inlineData" in part:
                idata = part.get("inlineData") or {}
                mime_type = idata.get("mimeType") or "image/png"
                b64 = idata.get("data") or ""
                if not b64:
                    continue
                ext = mimetypes.guess_extension(mime_type) or ".png"
                if ext == ".jpe":
                    ext = ".jpg"
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                filename = f"gemini_image_{ts}_{uuid.uuid4().hex[:6]}{ext}"
                try:
                    img_bytes = base64.b64decode(b64)
                except Exception:
                    continue
                reg = _register_image_in_webui(
                    img_bytes,
                    filename,
                    mime_type=mime_type,
                    user_id=user_id,
                    metadata={
                        "model": model_name,
                        "prompt": prompt_hint[:500],
                        "thoughts": "\n\n".join(thoughts),
                        "usage": usage_meta,
                    },
                )
                images.append(reg)

    markdown_sections: list[str] = []
    if thoughts:
        thought_block = "\n\n".join(thoughts)
        markdown_sections.append(
            f"<details>\n<summary>🧠 <b>Model Thoughts</b></summary>\n\n{thought_block}\n\n</details>"
        )
    if text_outputs:
        markdown_sections.append("\n\n".join(text_outputs))
    if images:
        for idx, im in enumerate(images, start=1):
            label = f"Generated Image #{idx}" if len(images) > 1 else "Generated Image"
            markdown_sections.append(
                f"🎨 **{label}** (`{im['filename']}`, `{im['mime_type']}`)\n\n"
                f"![{im['filename']}]({im['content_url']})\n\n"
                f"- 🖼️ [Open Image]({im['content_url']})\n"
                f"- ⬇️ [Download `{im['filename']}`]({im['download_url']})"
            )
    if not markdown_sections:
        markdown_sections.append(f"Image generation request completed (`{resp_id}`).")

    return {
        "response_id": resp_id,
        "model": model_name,
        "thoughts": thoughts,
        "text_outputs": text_outputs,
        "images": images,
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        },
        "formatted_markdown": "\n\n".join(markdown_sections),
    }


def _raise_for_vertex_error(r: httpx.Response) -> None:
    """Raise an httpx.HTTPStatusError but enrich it with Google's error body.

    Vertex AI returns a JSON body like:
      {"error": {"code": 400, "message": "Invalid value at ...", "status": "INVALID_ARGUMENT"}}
    Standard `raise_for_status()` only surfaces the HTTP status; this helper
    extracts and surfaces the actual `error.message` so 400s are diagnosable.
    """
    if r.is_success:
        return
    detail = ""
    try:
        body = r.json()
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            detail = err.get("message") or err.get("status") or ""
    except Exception:
        detail = r.text or ""
    if not detail:
        detail = r.text or ""
    msg = f"Vertex AI {r.status_code} for {r.request.url}: {detail}"
    raise httpx.HTTPStatusError(msg, request=r.request, response=r)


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
    meta = (litellm_params or {}).get("metadata")
    for source in (headers, meta.get("headers") if isinstance(meta, Mapping) else None):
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


class GeminiImageHandler(CustomLLM):
    """LiteLLM CustomLLM handler for Gemini image-generation models."""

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
        req_body = _build_generate_content_request(model, messages, opt, user_id)
        url, headers = _build_generate_content_urls(
            _strip_provider_prefix(model), lparams, api_base=api_base, api_key=api_key
        )
        prompt_texts: list[str] = []
        for c in req_body.get("contents", []):
            for p in c.get("parts", []):
                if "text" in p:
                    prompt_texts.append(p["text"])
        prompt_hint = " ".join(prompt_texts).strip()
        return req_body, url, headers, prompt_hint

    def _build_model_response(
        self,
        parsed: dict[str, Any],
        model_response: Optional[ModelResponse] = None,
    ) -> ModelResponse:
        resp = model_response or litellm.ModelResponse()
        resp.id = parsed["response_id"]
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
        resp._hidden_params["image_result"] = parsed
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
        req_user_id = _extract_user_id(optional_params, headers, litellm_params)
        req_body, url, req_headers, prompt_hint = self._prepare_call(
            model, messages, api_base, api_key, optional_params, litellm_params, req_user_id
        )
        _merge_safe_upstream_headers(req_headers, headers)

        req_timeout = float(timeout) if isinstance(timeout, (int, float)) else 180.0
        with httpx.Client(timeout=req_timeout) as http_client:
            r = http_client.post(url, headers=req_headers, json=req_body)
            _raise_for_vertex_error(r)
            data = r.json()

        parsed = parse_generate_content_response(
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
        req_user_id = _extract_user_id(optional_params, headers, litellm_params)
        req_body, url, req_headers, prompt_hint = self._prepare_call(
            model, messages, api_base, api_key, optional_params, litellm_params, req_user_id
        )
        _merge_safe_upstream_headers(req_headers, headers)

        req_timeout = float(timeout) if isinstance(timeout, (int, float)) else 180.0
        async with httpx.AsyncClient(timeout=req_timeout) as http_client:
            r = await http_client.post(url, headers=req_headers, json=req_body)
            _raise_for_vertex_error(r)
            data = r.json()

        parsed = parse_generate_content_response(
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
            model=model, messages=messages, api_base=api_base,
            custom_prompt_dict=custom_prompt_dict, model_response=model_response,
            print_verbose=print_verbose, encoding=encoding, api_key=api_key,
            logging_obj=logging_obj, optional_params=optional_params,
            acompletion=acompletion, litellm_params=litellm_params,
            logger_fn=logger_fn, headers=headers, timeout=timeout, client=client,
        )
        text = resp.choices[0].message.content or ""
        yield GenericStreamingChunk(
            text=text, is_finished=True, finish_reason="stop",
            usage={
                "prompt_tokens": resp.usage.prompt_tokens,
                "completion_tokens": resp.usage.completion_tokens,
                "total_tokens": resp.usage.total_tokens,
            },
            index=0, tool_use=None,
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
            model=model, messages=messages, api_base=api_base,
            custom_prompt_dict=custom_prompt_dict, model_response=model_response,
            print_verbose=print_verbose, encoding=encoding, api_key=api_key,
            logging_obj=logging_obj, optional_params=optional_params,
            acompletion=acompletion, litellm_params=litellm_params,
            logger_fn=logger_fn, headers=headers, timeout=timeout, client=client,
        )
        text = resp.choices[0].message.content or ""
        yield GenericStreamingChunk(
            text=text, is_finished=True, finish_reason="stop",
            usage={
                "prompt_tokens": resp.usage.prompt_tokens,
                "completion_tokens": resp.usage.completion_tokens,
                "total_tokens": resp.usage.total_tokens,
            },
            index=0, tool_use=None,
        )


gemini_image_handler = GeminiImageHandler()

