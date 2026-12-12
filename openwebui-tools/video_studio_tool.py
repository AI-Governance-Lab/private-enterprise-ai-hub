"""
title: AI Video & Music Studio (Gemini Omni 1.2 Flash)
author: private-enterprise-ai-hub
version: 1.0.0
requirements: httpx
description: >
    Conversational AI Video & Music Studio for Open WebUI powered by
    `gemini-omni-1.2-flash` via the LiteLLM Interactions Gateway.
    Allows users in plain natural language to:
      1. Create new videos with music/soundtrack from text prompts, attached
         pictures (.jpg, .png, .webp), short videos (.mp4, .mov, .webm), or audio.
      2. Remix, extend, or add new music/scenes to previously created studio videos.
      3. Browse and replay all created videos in the Studio Gallery right inside Open WebUI.
"""
from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

LITELLM_BASE_URL = os.getenv("OPENAI_API_BASE_URL", "http://litellm:4000/v1").rstrip("/")
LITELLM_API_KEY = os.getenv("OPENAI_API_KEY", os.getenv("LITELLM_MASTER_KEY", "dummy"))
OMNI_MODEL_NAME = os.getenv("GEMINI_OMNI_MODEL", "gemini-omni-1.2-flash")
UPLOADS_DIR = os.getenv("OPENWEBUI_UPLOADS_DIR", "/app/backend/data/uploads")
WEBUI_DB = os.getenv("OPENWEBUI_DB", "/app/backend/data/webui.db")
STUDIO_CATALOG_PATH = os.getenv(
    "STUDIO_CATALOG_PATH", "/app/backend/data/video_studio_catalog.json"
)
HTTP_TIMEOUT = float(os.getenv("STUDIO_HTTP_TIMEOUT_S", "240"))

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v")
AUDIO_EXTS = (".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac")
ALL_MEDIA_EXTS = IMAGE_EXTS + VIDEO_EXTS + AUDIO_EXTS


def _get_user_id(__user__: Optional[dict]) -> str:
    if not __user__:
        return "system"
    return str(__user__.get("id") or __user__.get("user_id") or "system")


def _resolve_local_path(f: dict) -> Optional[Path]:
    """Resolve an attached file dict from Open WebUI `__files__` to its disk path."""
    file_obj = f.get("file") if isinstance(f.get("file"), dict) else {}
    direct_path = f.get("path") or file_obj.get("path")
    if direct_path and os.path.exists(direct_path):
        return Path(direct_path)

    file_id = f.get("id") or f.get("file_id") or file_obj.get("id")
    name = (
        f.get("name")
        or f.get("filename")
        or file_obj.get("filename")
        or ""
    )

    if file_id and os.path.exists(WEBUI_DB):
        try:
            conn = sqlite3.connect(WEBUI_DB, timeout=5.0)
            try:
                row = conn.execute(
                    "SELECT path FROM file WHERE id = ?", (file_id,)
                ).fetchone()
                if row and row[0] and os.path.exists(row[0]):
                    return Path(row[0])
            finally:
                conn.close()
        except Exception:
            pass

    base = Path(UPLOADS_DIR)
    if base.exists():
        if file_id and name:
            cand = base / f"{file_id}_{name}"
            if cand.exists():
                return cand
        if file_id:
            for p in base.glob(f"{file_id}*"):
                if p.is_file():
                    return p
        if name:
            for p in base.glob(f"*_{name}"):
                if p.is_file():
                    return p
    return None


def _modality_from_filename_or_mime(filename: str, mime_type: str = "") -> str:
    lower = (filename or "").lower()
    m = (mime_type or "").lower()
    if m.startswith("video/") or lower.endswith(VIDEO_EXTS):
        return "video"
    if m.startswith("audio/") or lower.endswith(AUDIO_EXTS):
        return "audio"
    return "image"


def _guess_mime(filename: str, fallback: str = "application/octet-stream") -> str:
    guessed, _ = mimetypes.guess_type(filename)
    if guessed:
        return guessed
    lower = (filename or "").lower()
    if lower.endswith(".mp4"):
        return "video/mp4"
    if lower.endswith(".mov"):
        return "video/quicktime"
    if lower.endswith(".webm"):
        return "video/webm"
    if lower.endswith(".mp3"):
        return "audio/mpeg"
    if lower.endswith(".wav"):
        return "audio/wav"
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    return fallback


def _collect_media_inputs(
    __files__: Optional[list[dict]] = None,
    __messages__: Optional[list[dict]] = None,
    source_video_id: str = "",
) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect attached pictures, short videos, and audio clips."""
    media_items: list[dict[str, Any]] = []
    descriptions: list[str] = []
    seen_hashes: set[str] = set()

    def _add_bytes(raw: bytes, fname: str, mime: str) -> None:
        if not raw:
            return
        digest = hashlib.sha256(raw).hexdigest()[:16]
        if digest in seen_hashes:
            return
        seen_hashes.add(digest)
        modality = _modality_from_filename_or_mime(fname, mime)
        media_items.append(
            {
                "type": modality,
                "data": base64.b64encode(raw).decode("ascii"),
                "mime_type": mime,
            }
        )
        descriptions.append(f"{modality}: `{fname}` ({len(raw) / 1024:.1f} KB)")

    clean_vid = (source_video_id or "").strip()
    if clean_vid:
        p = _resolve_local_path({"id": clean_vid, "name": f"{clean_vid}.mp4"})
        if not p and os.path.exists(STUDIO_CATALOG_PATH):
            try:
                catalog = json.loads(Path(STUDIO_CATALOG_PATH).read_text(encoding="utf-8"))
                for entry in catalog:
                    if entry.get("file_id") == clean_vid or entry.get("interaction_id") == clean_vid:
                        ep = entry.get("path")
                        if ep and os.path.exists(ep):
                            p = Path(ep)
                            break
            except Exception:
                pass
        if p and p.exists():
            _add_bytes(p.read_bytes(), p.name, _guess_mime(p.name, "video/mp4"))

    for f in __files__ or []:
        if not isinstance(f, dict):
            continue
        name = (
            f.get("name")
            or f.get("filename")
            or (f.get("file") or {}).get("filename")
            or ""
        )
        if name and not name.lower().endswith(ALL_MEDIA_EXTS):
            continue
        p = _resolve_local_path(f)
        if p and p.exists():
            mime = (f.get("meta") or {}).get("content_type") or _guess_mime(name or p.name)
            _add_bytes(p.read_bytes(), name or p.name, mime)

    for msg in reversed((__messages__ or [])[-4:]):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url", "")
                    if url.startswith("data:") and "," in url:
                        header, b64 = url.split(",", 1)
                        mime = header[5:].split(";")[0] or "image/jpeg"
                        try:
                            _add_bytes(base64.b64decode(b64), "inline_image.jpg", mime)
                        except Exception:
                            pass
        elif isinstance(content, str):
            for fid in re.findall(r"/api/v1/files/([0-9a-fA-F\-]{36})", content):
                p = _resolve_local_path({"id": fid})
                if p and p.exists():
                    _add_bytes(p.read_bytes(), p.name, _guess_mime(p.name))

    return media_items, descriptions


async def _emit_studio_video(event_emitter: Any, video_info: dict[str, Any]) -> None:
    """Attach the generated `.mp4` video to the Open WebUI message and open the preview player."""
    if not event_emitter or not video_info:
        return
    file_id = video_info.get("file_id") or video_info.get("id")
    if not file_id:
        return
    filename = video_info.get("filename", f"{file_id}.mp4")
    size = int(video_info.get("size_bytes") or video_info.get("size") or 0)
    mime_type = video_info.get("mime_type", "video/mp4")
    file_item = {
        "type": "file",
        "id": file_id,
        "url": f"/api/v1/files/{file_id}",
        "name": filename,
        "status": "uploaded",
        "size": size,
        "error": "",
        "file": {
            "id": file_id,
            "filename": filename,
            "data": {"status": "completed"},
            "meta": {
                "name": filename,
                "content_type": mime_type,
                "size": size,
            },
        },
    }
    try:
        await event_emitter({"type": "files", "data": {"files": [file_item]}})
        await event_emitter(
            {
                "type": "terminal:display_file",
                "data": {"path": f"/api/v1/files/{file_id}/content"},
            }
        )
    except Exception:
        pass


def _claim_files_for_user(file_ids: list[str], user_id: str) -> None:
    """Ensure generated Open WebUI file records belong to the requesting user."""
    if not file_ids or not user_id or user_id == "system" or not os.path.exists(WEBUI_DB):
        return
    try:
        conn = sqlite3.connect(WEBUI_DB, timeout=5.0)
        try:
            for fid in set(file_ids):
                if fid:
                    conn.execute("UPDATE file SET user_id = ? WHERE id = ?", (user_id, fid))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _load_studio_catalog() -> list[dict[str, Any]]:
    """Load the list of created studio videos from STUDIO_CATALOG_PATH or webui.db."""
    entries: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    db_owners: dict[str, str] = {}

    if os.path.exists(WEBUI_DB):
        try:
            conn = sqlite3.connect(WEBUI_DB, timeout=5.0)
            try:
                for fid, uid in conn.execute("SELECT id, user_id FROM file").fetchall():
                    if fid and uid:
                        db_owners[str(fid)] = str(uid)
            finally:
                conn.close()
        except Exception:
            pass

    if os.path.exists(STUDIO_CATALOG_PATH):
        try:
            raw = json.loads(Path(STUDIO_CATALOG_PATH).read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and item.get("file_id"):
                        fid = str(item["file_id"])
                        if fid in db_owners:
                            item = {**item, "user_id": db_owners[fid]}
                        entries.append(item)
                        seen_ids.add(fid)
        except Exception:
            pass

    if os.path.exists(WEBUI_DB):
        try:
            conn = sqlite3.connect(WEBUI_DB, timeout=5.0)
            try:
                rows = conn.execute(
                    "SELECT id, user_id, filename, meta, data, created_at, path FROM file ORDER BY created_at DESC LIMIT 100"
                ).fetchall()
                for fid, uid, fname, meta_s, data_s, created_at, path_s in rows:
                    if fid in seen_ids:
                        continue
                    lower_f = (fname or "").lower()
                    meta = json.loads(meta_s) if meta_s else {}
                    data = json.loads(data_s) if data_s else {}
                    ctype = (meta.get("content_type") or "").lower()
                    if ctype.startswith("video/") or lower_f.endswith(VIDEO_EXTS):
                        entries.append(
                            {
                                "file_id": fid,
                                "user_id": uid or "",
                                "filename": fname,
                                "mime_type": meta.get("content_type", "video/mp4"),
                                "size_bytes": meta.get("size", 0),
                                "path": path_s,
                                "content_url": f"/api/v1/files/{fid}/content",
                                "download_url": f"/api/v1/files/{fid}/content?attachment=true",
                                "created_at": datetime.fromtimestamp(
                                    int(created_at or time.time()), tz=timezone.utc
                                ).isoformat(),
                                "prompt": data.get("prompt", ""),
                                "music_style": data.get("music_style", ""),
                                "thoughts": data.get("thoughts", ""),
                                "interaction_id": data.get("interaction_id", ""),
                            }
                        )
                        seen_ids.add(fid)
            finally:
                conn.close()
        except Exception:
            pass

    return entries


class Tools:
    """Open WebUI Conversational AI Video & Music Studio powered by `gemini-omni-1.2-flash`."""

    def __init__(self) -> None:
        self.citation = True

    async def create_studio_video(
        self,
        prompt: str,
        music_style: str = "",
        title: str = "",
        duration_seconds: int = 15,
        __files__: Optional[list[dict]] = None,
        __messages__: Optional[list[dict]] = None,
        __user__: Optional[dict] = None,
        __event_emitter__: Any = None,
    ) -> str:
        """
        Create a new video (with optional music/soundtrack) using `gemini-omni-1.2-flash`
        from a natural-language prompt and any pictures (.jpg, .png, .webp), short videos
        (.mp4, .mov, .webm), or audio clips attached in the chat.

        :param prompt: Natural-language description of the video scenes, motion, camera style, and story.
        :param music_style: Optional description of the background music or soundtrack (e.g. 'cinematic orchestral', 'upbeat electronic', 'warm acoustic guitar').
        :param title: Optional short title for the studio creation.
        :param duration_seconds: Target video duration in seconds (usually 10, 15, 30).
        """
        user_id = _get_user_id(__user__)
        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {
                        "description": f"🎬 Studio: Generating video with {OMNI_MODEL_NAME}...",
                        "done": False,
                    },
                }
            )

        media_items, media_descs = _collect_media_inputs(
            __files__=__files__, __messages__=__messages__
        )

        full_prompt_parts = [prompt.strip()]
        if music_style and music_style.strip():
            full_prompt_parts.append(
                f"Music & Audio Direction: {music_style.strip()}"
            )
        if title and title.strip():
            full_prompt_parts.append(f"Project Title: {title.strip()}")
        if duration_seconds:
            full_prompt_parts.append(f"Target Duration: {duration_seconds} seconds")
        combined_prompt = "\n".join(p for p in full_prompt_parts if p)

        interaction_input: list[dict[str, Any]] = [
            {"type": "text", "text": combined_prompt}
        ] + media_items

        before_catalog = _load_studio_catalog()
        before_ids = {item.get("file_id") for item in before_catalog}

        req_payload: dict[str, Any] = {
            "model": OMNI_MODEL_NAME,
            "messages": [{"role": "user", "content": combined_prompt}],
            "input": interaction_input,
            "stream": False,
        }
        if user_id and user_id != "system":
            req_payload["user"] = user_id
            req_payload["webui_user_id"] = user_id

        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                r = await client.post(
                    f"{LITELLM_BASE_URL}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {LITELLM_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json=req_payload,
                )
                r.raise_for_status()
                resp_data = r.json()
        except Exception as e:
            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {
                            "description": f"⚠️ Studio error: {type(e).__name__}",
                            "done": True,
                        },
                    }
                )
            return json.dumps(
                {
                    "error": "studio_generation_failed",
                    "model": OMNI_MODEL_NAME,
                    "detail": f"{type(e).__name__}: {e}",
                    "attached_media": media_descs,
                },
                ensure_ascii=False,
            )

        assistant_content = (
            ((resp_data.get("choices") or [{}])[0].get("message") or {}).get(
                "content"
            )
            or ""
        )
        after_catalog = _load_studio_catalog()
        new_videos = [
            v for v in after_catalog if v.get("file_id") not in before_ids
        ]
        claimed_ids = [str(v.get("file_id")) for v in new_videos if v.get("file_id")]
        claimed_ids.extend(re.findall(r"/api/v1/files/([0-9a-fA-F\-]{36})", assistant_content))
        _claim_files_for_user(claimed_ids, user_id)

        for v in new_videos:
            await _emit_studio_video(__event_emitter__, v)

        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {
                        "description": "✅ Studio video ready!",
                        "done": True,
                    },
                }
            )
        header_lines = [
            f"### 🎬 AI Video & Music Studio (`{OMNI_MODEL_NAME}`)",
            f"- **Prompt:** {prompt.strip()}",
        ]
        if music_style:
            header_lines.append(f"- **Music / Soundtrack:** {music_style.strip()}")
        if media_descs:
            header_lines.append(
                f"- **Source Media Used ({len(media_descs)}):** {', '.join(media_descs)}"
            )
        return "\n".join(header_lines) + "\n\n" + assistant_content

    async def remix_studio_video(
        self,
        instructions: str,
        music_style: str = "",
        source_video_id: str = "",
        duration_seconds: int = 15,
        __files__: Optional[list[dict]] = None,
        __messages__: Optional[list[dict]] = None,
        __user__: Optional[dict] = None,
        __event_emitter__: Any = None,
    ) -> str:
        """
        Remix, extend, or add new music/pictures/clips to an existing video from the
        Studio Gallery (defaults to the most recently created studio video if `source_video_id`
        is omitted) plus any newly attached pictures or short videos.

        :param instructions: Natural-language instructions for how to transform, extend, or remix the video.
        :param music_style: Optional new music or soundtrack style to add to the video.
        :param source_video_id: Optional `file_id` or `interaction_id` from `list_studio_videos`. Leave empty to use the latest studio video.
        :param duration_seconds: Target video duration in seconds (usually 10, 15, 30).
        """
        user_id = _get_user_id(__user__)
        is_admin = (__user__ or {}).get("role") == "admin"
        catalog = _load_studio_catalog()
        target_vid = (source_video_id or "").strip()
        if not target_vid and catalog:
            user_videos = (
                catalog
                if is_admin or user_id == "system"
                else [v for v in catalog if v.get("user_id") == user_id]
            )
            chosen_pool = user_videos or catalog
            target_vid = chosen_pool[0].get("file_id", "")

        media_items, media_descs = _collect_media_inputs(
            __files__=__files__,
            __messages__=__messages__,
            source_video_id=target_vid,
        )

        remix_prompt = f"Remix / Extend Studio Video: {instructions.strip()}"
        if music_style and music_style.strip():
            remix_prompt += f"\nNew Music & Soundtrack Direction: {music_style.strip()}"
        if duration_seconds:
            remix_prompt += f"\nTarget Duration: {duration_seconds} seconds"

        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {
                        "description": f"🎞️ Studio: Remixing video ({len(media_items)} media inputs)...",
                        "done": False,
                    },
                }
            )

        interaction_input: list[dict[str, Any]] = [
            {"type": "text", "text": remix_prompt}
        ] + media_items

        before_ids = {item.get("file_id") for item in catalog}

        req_payload: dict[str, Any] = {
            "model": OMNI_MODEL_NAME,
            "messages": [{"role": "user", "content": remix_prompt}],
            "input": interaction_input,
            "stream": False,
        }
        if user_id and user_id != "system":
            req_payload["user"] = user_id
            req_payload["webui_user_id"] = user_id

        try:
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                r = await client.post(
                    f"{LITELLM_BASE_URL}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {LITELLM_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json=req_payload,
                )
                r.raise_for_status()
                resp_data = r.json()
        except Exception as e:
            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {
                            "description": f"⚠️ Studio remix failed: {type(e).__name__}",
                            "done": True,
                        },
                    }
                )
            return json.dumps(
                {
                    "error": "studio_remix_failed",
                    "model": OMNI_MODEL_NAME,
                    "source_video_id": target_vid,
                    "detail": f"{type(e).__name__}: {e}",
                },
                ensure_ascii=False,
            )

        assistant_content = (
            ((resp_data.get("choices") or [{}])[0].get("message") or {}).get(
                "content"
            )
            or ""
        )
        after_catalog = _load_studio_catalog()
        new_videos = [
            v for v in after_catalog if v.get("file_id") not in before_ids
        ]
        claimed_ids = [str(v.get("file_id")) for v in new_videos if v.get("file_id")]
        claimed_ids.extend(re.findall(r"/api/v1/files/([0-9a-fA-F\-]{36})", assistant_content))
        _claim_files_for_user(claimed_ids, user_id)

        for v in new_videos:
            await _emit_studio_video(__event_emitter__, v)

        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {"description": "✅ Remixed video ready!", "done": True},
                }
            )

        return (
            f"### 🎞️ Studio Video Remix (`{OMNI_MODEL_NAME}`)\n"
            f"- **Instructions:** {instructions.strip()}\n"
            f"- **Source Media ({len(media_descs)}):** {', '.join(media_descs) if media_descs else 'None'}\n\n"
            f"{assistant_content}"
        )

    async def list_studio_videos(
        self,
        search_query: str = "",
        __user__: Optional[dict] = None,
        __event_emitter__: Any = None,
    ) -> str:
        """
        Show all videos created in the AI Video & Music Studio so the user can see,
        play, download, or select a video to remix in Open WebUI.

        :param search_query: Optional keyword filter to search created videos by prompt, filename, or ID.
        """
        user_id = _get_user_id(__user__)
        is_admin = (__user__ or {}).get("role") == "admin"
        entries = _load_studio_catalog()
        if not is_admin and user_id != "system":
            entries = [e for e in entries if e.get("user_id") == user_id]
        q = (search_query or "").strip().lower()
        if q:
            entries = [
                e
                for e in entries
                if q in (e.get("filename") or "").lower()
                or q in (e.get("prompt") or "").lower()
                or q in (e.get("file_id") or "").lower()
                or q in (e.get("interaction_id") or "").lower()
            ]

        if not entries:
            return (
                "🎬 **AI Video Studio Gallery is currently empty.**\n\n"
                "Ask me in plain language to create a video (for example: *\"Create a video from these "
                "pictures with relaxing piano music\"*) or attach pictures/short clips!"
            )

        if __event_emitter__ and entries[0].get("file_id"):
            await _emit_studio_video(__event_emitter__, entries[0])

        lines = [
            f"### 🎞️ AI Video Studio Gallery ({len(entries)} video{'s' if len(entries) != 1 else ''})\n"
        ]
        for idx, v in enumerate(entries[:25], start=1):
            fid = v.get("file_id", "")
            fname = v.get("filename", f"video_{idx}.mp4")
            created = v.get("created_at", "")
            size_kb = (int(v.get("size_bytes") or 0)) / 1024.0
            prompt_txt = (v.get("prompt") or "").replace("\n", " ").strip()
            content_url = v.get("content_url") or f"/api/v1/files/{fid}/content"
            download_url = (
                v.get("download_url")
                or f"/api/v1/files/{fid}/content?attachment=true"
            )
            lines.append(
                f"{idx}. **{fname}** (`{size_kb:.1f} KB` • ID: `{fid}`)\n"
                f"   - **Created:** `{created}`\n"
                + (f"   - **Prompt:** {prompt_txt[:200]}\n" if prompt_txt else "")
                + f"   - ▶️ [Play Video in WebUI]({content_url}) | ⬇️ [Download MP4]({download_url})\n"
                + f"   <video controls preload=\"metadata\" style=\"max-width: 420px; border-radius: 8px; margin-top: 6px;\" src=\"{content_url}\"></video>\n"
            )

        return "\n".join(lines)





