"""
title: Gemini Image Studio
author: private-enterprise-ai-hub
version: 1.1.0
requirements: httpx
description: >
    Conversational Gemini Image Studio for Open WebUI. Generates images from
    natural-language prompts using `gemini-nano-banana-2.1` (with thinking +
    2K/16:9 image config) or `gemini-2.5-flash-image`, routed through the
    LiteLLM `gemini_image` custom handler. Generated images are saved into the
    Open WebUI uploads volume and rendered inline in the chat.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from typing import Any, Optional

import httpx

LITELLM_BASE_URL = os.getenv("OPENAI_API_BASE_URL", "http://litellm:4000/v1").rstrip("/")
LITELLM_API_KEY = os.getenv("OPENAI_API_KEY", os.getenv("LITELLM_MASTER_KEY", "dummy"))
IMAGE_MODEL_NANO_BANANA = os.getenv("GEMINI_IMAGE_NANO_BANANA_MODEL", "gemini-nano-banana-2.1")
IMAGE_MODEL_FLASH = os.getenv("GEMINI_IMAGE_FLASH_MODEL", "gemini-2.5-flash-image")
WEBUI_DB = os.getenv("OPENWEBUI_DB", "/app/backend/data/webui.db")
HTTP_TIMEOUT = float(os.getenv("GEMINI_IMAGE_HTTP_TIMEOUT_S", "240"))


def _get_user_id(__user__: Optional[dict]) -> str:
    if not __user__:
        return "system"
    return str(__user__.get("id") or __user__.get("user_id") or "system")


def _claim_files_for_user(file_ids: list[str], user_id: str) -> None:
    """Ensure generated Open WebUI file records belong to the requesting user."""
    if not file_ids or not user_id or user_id == "system" or not os.path.exists(WEBUI_DB):
        return
    try:
        conn = sqlite3.connect(WEBUI_DB, timeout=5.0)
        try:
            for fid in set(file_ids):
                conn.execute("UPDATE file SET user_id = ? WHERE id = ?", (user_id, fid))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


class Tools:
    """Open WebUI Conversational Gemini Image Studio."""

    def __init__(self) -> None:
        self.citation = True

    async def generate_image(
        self,
        prompt: str,
        model_id: str = "",
        __files__: Optional[list[dict]] = None,
        __messages__: Optional[list[dict]] = None,
        __user__: Optional[dict] = None,
        __event_emitter__: Any = None,
    ) -> str:
        """
        Generate an image from a natural-language prompt using a Gemini image model.

        :param prompt: A vivid description of the image to generate (style, subject, lighting, mood, composition).
        :param model_id: Optional model selector: 'gemini-nano-banana-2.1' (thinking + 2K/16:9) or 'gemini-2.5-flash-image' (default).
        """
        user_id = _get_user_id(__user__)
        chosen = (model_id or "").strip()
        if "nano-banana" in chosen.lower() or chosen == IMAGE_MODEL_NANO_BANANA:
            model_name = IMAGE_MODEL_NANO_BANANA
        else:
            model_name = IMAGE_MODEL_FLASH

        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {
                        "description": f"🎨 Generating image with {model_name}...",
                        "done": False,
                    },
                }
            )

        req_payload: dict[str, Any] = {
            "model": model_name,
            "messages": [{"role": "user", "content": prompt.strip()}],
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
            detail = f"{type(e).__name__}: {e}"
            if isinstance(e, httpx.HTTPStatusError):
                try:
                    detail = f"{e.response.status_code} - {e.response.text[:500]}"
                except Exception:
                    pass
            if __event_emitter__:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {"description": f"⚠️ Image Studio error: {detail}", "done": True},
                    }
                )
            return json.dumps(
                {"error": "image_generation_failed", "model": model_name, "detail": detail},
                ensure_ascii=False,
            )

        assistant_content = (
            ((resp_data.get("choices") or [{}])[0].get("message") or {}).get("content")
            or ""
        )
        new_fids = re.findall(r"/api/v1/files/([0-9a-fA-F\-]{36})", assistant_content)
        _claim_files_for_user(new_fids, user_id)

        if __event_emitter__:
            await __event_emitter__(
                {
                    "type": "status",
                    "data": {"description": "✅ Image ready!", "done": True},
                }
            )

        return (
            f"### 🎨 Gemini Image Studio (`{model_name}`)\n"
            f"- **Prompt:** {prompt.strip()}\n\n"
            f"{assistant_content}"
        )

