"""
title: PDF, Word & PowerPoint Export Tool for Open WebUI
author: private-enterprise-ai-hub
version: 0.3.0
requirements: weasyprint, markdown, pygments, fpdf2, python-docx, python-pptx, pillow, httpx
description: >
    Generate and export richly formatted PDF (.pdf), Word (.docx), and PowerPoint (.pptx)
    documents with clickable links, full CSS/HTML colors, styled tables, code blocks,
    embedded images, Mermaid diagrams (```mermaid ... ```), and Romanian diacritics.

How to use:
    1. Ask the model to generate any document/CV/report as PDF (`create_pdf_document`), Word (`create_word_document`), or PowerPoint (`create_powerpoint_presentation`)
    2. Or ask: "Export this chat as PDF" (`export_chat_pdf`)

Tools provided:
    - create_pdf_document: Create a rich PDF from Markdown/HTML with links, colors, images & Mermaid
    - create_word_document: Create a rich Word (.docx) from Markdown/HTML with links, colors, images & Mermaid
    - create_powerpoint_presentation: Create a 16:9 PowerPoint (.pptx) from Markdown/HTML with links, colors, images & Mermaid
    - export_chat_pdf: Export current or specified conversation as a styled PDF
    - export_messages_pdf: Export specific messages as a styled PDF
    - list_user_chats: List all chats for the current user
"""
from __future__ import annotations

import html
import os
import re
import json
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

try:
    import weasyprint
    WEASYPRINT_AVAILABLE = True
except ImportError:
    WEASYPRINT_AVAILABLE = False

try:
    import markdown as md_lib
    MARKDOWN_AVAILABLE = True
except ImportError:
    MARKDOWN_AVAILABLE = False

try:
    from fpdf import FPDF
    FPDF_AVAILABLE = True
except ImportError:
    FPDF_AVAILABLE = False

# Configuration
WEBUI_DB = os.getenv("OPENWEBUI_DB", "/app/backend/data/webui.db")
UPLOADS_DIR = os.getenv("OPENWEBUI_UPLOADS_DIR", "/app/backend/data/uploads")
PDF_FONT_DIR = os.getenv("PDF_FONT_DIR", "/usr/share/fonts/truetype/dejavu")
PDF_PAGE_SIZE = os.getenv("PDF_PAGE_SIZE", "A4")

# Font files (DejaVu Sans supports Unicode & Romanian diacritics)
FONT_REGULAR = os.path.join(PDF_FONT_DIR, "DejaVuSans.ttf")
FONT_BOLD = os.path.join(PDF_FONT_DIR, "DejaVuSans-Bold.ttf")
FONT_ITALIC = os.path.join(PDF_FONT_DIR, "DejaVuSans-Oblique.ttf")
FONT_BOLD_ITALIC = os.path.join(PDF_FONT_DIR, "DejaVuSans-BoldOblique.ttf")


class PDFExportError(Exception):
    """Custom exception for PDF export errors."""
    pass


def _check_dependencies() -> str | None:
    """Check if required dependencies are available."""
    if not WEASYPRINT_AVAILABLE and not FPDF_AVAILABLE:
        return "Neither weasyprint nor fpdf2 is installed. Run: pip install weasyprint markdown fpdf2"
    if not WEASYPRINT_AVAILABLE and not os.path.exists(FONT_REGULAR):
        return f"Font not found: {FONT_REGULAR}. Install fonts-dejavu-core or set PDF_FONT_DIR."
    if not os.path.exists(WEBUI_DB):
        return f"Database not found: {WEBUI_DB}. Set OPENWEBUI_DB env var."
    return None


def _get_user_id(__user__: dict) -> str:
    """Extract user ID from Open WebUI user dict."""
    return str(__user__.get("id") or __user__.get("user_id") or "")


def _fetch_chat_messages(chat_id: str, user_id: str) -> list[dict]:
    """Fetch all messages for a chat from the database (Open WebUI v0.13.0 schema)."""
    import json
    conn = sqlite3.connect(WEBUI_DB)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT chat FROM chat WHERE id = ? AND user_id = ?",
            (chat_id, user_id)
        )
        row = cursor.fetchone()
        if not row:
            raise PDFExportError(f"Chat {chat_id} not found or access denied")
        
        chat_data = json.loads(row["chat"])
        history = chat_data.get("history", {})
        messages_dict = history.get("messages", {})
        
        # Convert messages dict to list and sort by timestamp
        messages_list = []
        for msg_id, msg in messages_dict.items():
            # Extract timestamp (stored as milliseconds since epoch)
            timestamp = msg.get("timestamp", 0)
            if isinstance(timestamp, (int, float)):
                ts_seconds = timestamp / 1000 if timestamp > 1e12 else timestamp
                created_at = datetime.fromtimestamp(ts_seconds).isoformat()
            else:
                created_at = datetime.now().isoformat()
            
            # Model info
            model = msg.get("model", "")
            if isinstance(model, dict):
                model = model.get("name", "") or model.get("id", "")
            
            messages_list.append({
                "id": msg_id,
                "chat_id": chat_id,
                "role": msg.get("role", "unknown"),
                "content": msg.get("content", ""),
                "model": model,
                "created_at": created_at,
                "updated_at": created_at,
            })
        
        # Sort by timestamp
        messages_list.sort(key=lambda m: m["created_at"])
        return messages_list
    finally:
        conn.close()


def _fetch_user_chats(user_id: str, limit: int = 50) -> list[dict]:
    """Fetch recent chats for a user."""
    conn = sqlite3.connect(WEBUI_DB)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, title, created_at, updated_at, archived
            FROM chat WHERE user_id = ? AND archived = 0
            ORDER BY updated_at DESC LIMIT ?
            """,
            (user_id, limit)
        )
        return [dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def _fetch_chat_info(chat_id: str) -> dict | None:
    """Fetch chat metadata from JSON column."""
    import json
    conn = sqlite3.connect(WEBUI_DB)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, title, user_id, created_at, updated_at, chat FROM chat WHERE id = ?",
            (chat_id,)
        )
        row = cursor.fetchone()
        if not row:
            return None
        # Parse title from JSON if available
        chat_json = json.loads(row["chat"])
        title = chat_json.get("title", row["title"])
        return {
            "id": row["id"],
            "title": title,
            "user_id": row["user_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    finally:
        conn.close()


def _save_pdf_to_filestore(
    pdf_bytes: bytes,
    filename: str,
    user_id: str,
    content_type: str | None = None,
) -> dict:
    """Save generated document (.pdf, .docx, .pptx) to Open WebUI's file store and register in database."""
    import hashlib, time
    file_id = str(uuid4())
    safe_filename = f"{file_id}_{filename}"
    file_path = Path(UPLOADS_DIR) / safe_filename
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(pdf_bytes)

    if not content_type:
        lower_name = filename.lower()
        if lower_name.endswith(".docx"):
            content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        elif lower_name.endswith(".pptx"):
            content_type = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        elif lower_name.endswith(".png"):
            content_type = "image/png"
        elif lower_name.endswith((".jpg", ".jpeg")):
            content_type = "image/jpeg"
        else:
            content_type = "application/pdf"

    file_hash = hashlib.sha256(pdf_bytes).hexdigest()
    now_sec = int(time.time())
    meta_dict = {
        "name": filename,
        "content_type": content_type,
        "size": len(pdf_bytes),
        "file_hash": file_hash,
        "data": {},
    }

    conn = sqlite3.connect(WEBUI_DB)
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO file (id, user_id, filename, meta, created_at, hash, data, updated_at, path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            file_id, user_id, filename,
            json.dumps(meta_dict),
            now_sec, file_hash,
            json.dumps({"status": "completed"}),
            now_sec, str(file_path)
        ))
        conn.commit()
    finally:
        conn.close()

    return {
        "id": file_id, "filename": filename, "path": str(file_path),
        "size": len(pdf_bytes), "mime_type": content_type, "user_id": user_id,
        "meta": meta_dict,
    }


def _render_mermaid_to_png(mermaid_code: str, temp_files: list[str], diagram_type: str = "mermaid") -> str | None:
    """Render Mermaid, PlantUML, Graphviz, or D2 diagram syntax to a local PNG file using kroki.io or mermaid.ink."""
    code = (mermaid_code or "").strip()
    if not code:
        return None
    dtype = (diagram_type or "mermaid").strip().lower()
    if dtype == "dot":
        dtype = "graphviz"
    try:
        import base64, io, httpx
        from PIL import Image

        png_bytes = None
        try:
            resp = httpx.post(
                f"https://kroki.io/{dtype}/png",
                content=code.encode("utf-8"),
                headers={"Content-Type": "text/plain"},
                timeout=8.0,
            )
            if resp.status_code == 200 and len(resp.content) > 100:
                png_bytes = resp.content
        except Exception:
            pass

        if not png_bytes and dtype == "mermaid":
            b64 = base64.urlsafe_b64encode(code.encode("utf-8")).decode("ascii")
            resp = httpx.get(f"https://mermaid.ink/img/{b64}?type=png", timeout=8.0)
            if resp.status_code == 200 and len(resp.content) > 100:
                png_bytes = resp.content

        if png_bytes:
            img = Image.open(io.BytesIO(png_bytes))
            out_path = f"/tmp/diagram_{uuid4().hex}.png"
            img.save(out_path, format="PNG")
            temp_files.append(out_path)
            return out_path
    except Exception:
        pass
    return None


def _generate_ai_image_bytes(prompt: str, width: int = 1024, height: int = 576) -> bytes:
    """Generate an AI image (PNG bytes) from a text prompt using Flux (Pollinations) with PIL fallback."""
    import io, urllib.parse, httpx
    from PIL import Image, ImageDraw

    clean_prompt = (prompt or "modern abstract technology illustration").strip()
    w = max(256, min(int(width or 1024), 1536))
    h = max(256, min(int(height or 576), 1536))
    encoded = urllib.parse.quote(clean_prompt)
    url = f"https://image.pollinations.ai/prompt/{encoded}?width={w}&height={h}&nologo=true&enhance=true"

    try:
        resp = httpx.get(url, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True, timeout=20.0)
        if resp.status_code == 200 and len(resp.content) > 512:
            img = Image.open(io.BytesIO(resp.content))
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()
    except Exception:
        pass

    # Clean visual fallback banner if offline
    img = Image.new("RGB", (w, h), color=(15, 23, 42))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, w - 20, h - 20], outline=(37, 99, 235), width=4)
    draw.text((48, h // 2 - 12), clean_prompt[:80], fill=(248, 250, 252))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _clean_text(text: str) -> str:
    """Remove 4-byte astral plane emojis and control chars not in DejaVuSans while keeping Romanian diacritics."""
    out = []
    for ch in (text or "").replace("\t", "    "):
        code = ord(ch)
        if code == 10 or (32 <= code <= 0x25FF) or (0x2600 <= code <= 0x27BF):
            out.append(ch)
    return "".join(out)


def _safe_multi_cell(pdf: FPDF, h: float, text: str, align: str = "L") -> None:
    """Safely render multi-line text resetting X to left margin and falling back to CHAR wrap on long tokens."""
    pdf.set_x(pdf.l_margin)
    usable_w = pdf.w - pdf.l_margin - pdf.r_margin
    if not text.strip():
        pdf.ln(h)
        return
    try:
        pdf.multi_cell(usable_w, h, text, align=align, new_x="LMARGIN", new_y="NEXT")
    except Exception:
        pdf.set_x(pdf.l_margin)
        pdf.multi_cell(usable_w, h, text, align=align, new_x="LMARGIN", new_y="NEXT", wrapmode="CHAR")


def _resolve_image_src(src: str, temp_files: list[str]) -> str:
    """Resolve an image URL/path (/api/v1/files/..., https://..., data:image/..., local path) to file:///..."""
    raw_src = (src or "").strip()
    if not raw_src:
        return raw_src
    if raw_src.startswith("file://"):
        local_p = raw_src[7:]
        return raw_src if os.path.exists(local_p) else raw_src
    if raw_src.startswith("/") and os.path.exists(raw_src):
        return f"file://{raw_src}"

    try:
        import base64, io, httpx
        from PIL import Image

        if raw_src.lower().startswith("ai:"):
            ai_prompt = raw_src[3:].strip()
            png_b = _generate_ai_image_bytes(ai_prompt, 1024, 576)
            out_path = f"/tmp/ai_{uuid4().hex}.png"
            Path(out_path).write_bytes(png_b)
            temp_files.append(out_path)
            return f"file://{out_path}"

        m_file = re.search(r"/api/v1/files/([0-9a-fA-F\-]{36})", raw_src)
        if m_file:
            fid = m_file.group(1)
            conn = sqlite3.connect(WEBUI_DB)
            try:
                row = conn.execute("SELECT path FROM file WHERE id = ?", (fid,)).fetchone()
                if row and row[0] and os.path.exists(row[0]):
                    return f"file://{row[0]}"
            finally:
                conn.close()

        if raw_src.startswith("data:image/") and "," in raw_src:
            b64_part = raw_src.split(",", 1)[1]
            img = Image.open(io.BytesIO(base64.b64decode(b64_part)))
            out_path = f"/tmp/img_{uuid4().hex}.png"
            img.save(out_path, format="PNG")
            temp_files.append(out_path)
            return f"file://{out_path}"

        if raw_src.startswith(("http://", "https://")):
            resp = httpx.get(
                raw_src,
                headers={"User-Agent": "Mozilla/5.0"},
                follow_redirects=True,
                timeout=8.0,
            )
            if resp.status_code == 200 and len(resp.content) > 64:
                img = Image.open(io.BytesIO(resp.content))
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA")
                out_path = f"/tmp/img_{uuid4().hex}.png"
                img.save(out_path, format="PNG")
                temp_files.append(out_path)
                return f"file://{out_path}"
    except Exception:
        pass

    return raw_src


def _prepare_markdown_assets(md_text: str) -> tuple[str, list[str]]:
    """Convert ```mermaid blocks to PNG images and localize all Markdown/HTML image URLs."""
    temp_files: list[str] = []
    text = (md_text or "").replace("\r\n", "\n")

    def _mermaid_repl(match: re.Match) -> str:
        dtype = match.group(1)
        code = match.group(2)
        png_path = _render_mermaid_to_png(code, temp_files, diagram_type=dtype)
        if png_path:
            return f"\n\n![{dtype.capitalize()} Diagram](file://{png_path})\n\n"
        return match.group(0)

    text = re.sub(r"```\s*(mermaid|plantuml|graphviz|dot|d2)\s*\n(.*?)```", _mermaid_repl, text, flags=re.IGNORECASE | re.DOTALL)

    def _md_img_repl(match: re.Match) -> str:
        alt = match.group(1)
        url = match.group(2).strip()
        resolved = _resolve_image_src(url, temp_files)
        return f"![{alt}]({resolved})"

    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _md_img_repl, text)

    def _html_img_repl(match: re.Match) -> str:
        before, src_val, after = match.group(1), match.group(2), match.group(3)
        resolved = _resolve_image_src(src_val, temp_files)
        return f'<img{before} src="{resolved}"{after}>'

    text = re.sub(r'<img\b([^>]*?)\ssrc=["\']([^"\']+)["\']([^>]*)>', _html_img_repl, text, flags=re.IGNORECASE)
    return text, temp_files


def _cleanup_temp_files(temp_files: list[str]) -> None:
    """Remove temporary downloaded/rendered image files."""
    for p in temp_files:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except Exception:
            pass


async def _emit_pdf_file(event_emitter: Any, file_info: dict) -> None:
    """Attach the PDF to the chat message and open it in the v0.13.0 Workspace Preview tab."""
    if not event_emitter:
        return
    file_id = file_info["id"]
    filename = file_info["filename"]
    size = file_info["size"]
    user_id = file_info["user_id"]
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
            "user_id": user_id,
            "filename": filename,
            "data": {"status": "completed"},
            "meta": file_info["meta"],
        },
    }
    await event_emitter({"type": "files", "data": {"files": [file_item]}})
    await event_emitter({"type": "terminal:display_file", "data": {"path": f"/api/v1/files/{file_id}/content"}})


def _auto_link_html(html_text: str) -> str:
    """Convert bare http(s) URLs and email addresses in HTML text nodes into clickable <a> tags."""
    pattern = re.compile(
        r"(<a\b[^>]*>.*?</a>|<pre\b[^>]*>.*?</pre>|<code\b[^>]*>.*?</code>|<style\b[^>]*>.*?</style>|<[^>]+>)"
        r"|(https?://[^\s<>\"')\]]+)"
        r"|(\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b)",
        re.IGNORECASE | re.DOTALL,
    )

    def _repl(match: re.Match) -> str:
        if match.group(1):
            return match.group(1)
        if match.group(2):
            raw_url = match.group(2)
            trailing = ""
            while raw_url and raw_url[-1] in ".,;:!?":
                trailing = raw_url[-1] + trailing
                raw_url = raw_url[:-1]
            safe_url = html.escape(raw_url, quote=True)
            return f'<a href="{safe_url}">{html.escape(raw_url)}</a>{trailing}'
        email_addr = match.group(3)
        safe_email = html.escape(email_addr, quote=True)
        return f'<a href="mailto:{safe_email}">{html.escape(email_addr)}</a>'

    return pattern.sub(_repl, html_text)


def _preprocess_markdown(md_text: str) -> str:
    """Normalize Markdown & inline HTML (convert <font color>, pagebreaks, and ensure blank lines before lists/tables)."""
    text = (md_text or "").replace("\r\n", "\n")
    text = re.sub(
        r'<font\s+[^>]*color=["\']([^"\']+)["\'][^>]*>',
        r'<span style="color: \1;">',
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"</font>", "</span>", text, flags=re.IGNORECASE)

    lines = text.split("\n")
    out_lines: list[str] = []
    in_code = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if not in_code and out_lines and out_lines[-1].strip():
                out_lines.append("")
            in_code = not in_code
            out_lines.append(line)
            continue

        if not in_code:
            if stripped == "---PAGEBREAK---":
                out_lines.extend(["", '<div class="page-break"></div>', ""])
                continue

            prev_stripped = out_lines[-1].strip() if out_lines else ""
            is_table_row = stripped.startswith("|") and "|" in stripped[1:]
            is_list_item = bool(re.match(r"^(\s*[-*+]|\s*\d+\.)\s+", line))

            if is_table_row and prev_stripped and not prev_stripped.startswith("|"):
                out_lines.append("")
            elif is_list_item and prev_stripped and not re.match(r"^(\s*[-*+>]|\s*\d+\.)\s+", out_lines[-1]):
                out_lines.append("")

        out_lines.append(line)

    return "\n".join(out_lines)


def _markdown_to_html_body(content: str) -> str:
    """Convert Markdown and/or HTML content into rich HTML body with clickable links and styles."""
    raw = (content or "").strip()
    if not raw:
        return "<p></p>"

    if re.match(r"^\s*(<!DOCTYPE\s+html|<html\b)", raw, re.IGNORECASE):
        return _auto_link_html(raw)

    prepped = _preprocess_markdown(raw)
    if MARKDOWN_AVAILABLE:
        body_html = md_lib.markdown(
            prepped,
            extensions=["extra", "tables", "fenced_code", "sane_lists", "nl2br", "attr_list"],
        )
    else:
        escaped = html.escape(prepped)
        escaped = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", r'<a href="\2">\1</a>', escaped)
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"\*(.+?)\*", r"<em>\1</em>", escaped)
        body_html = "<p>" + escaped.replace("\n\n", "</p><p>").replace("\n", "<br/>") + "</p>"

    return _auto_link_html(
        re.sub(
            r"<thead>\s*<tr>(?:\s*<th[^>]*>\s*</th>)+\s*</tr>\s*</thead>",
            "",
            body_html,
            flags=re.IGNORECASE | re.DOTALL,
        )
    )


def _build_styled_html_doc(
    title: str,
    body_html: str,
    subtitle: str = "",
    accent_color: str = "#2563eb",
) -> str:
    """Wrap HTML body in a print-ready HTML5 + CSS3 template for WeasyPrint."""
    safe_accent = accent_color if re.match(r"^#[0-9a-fA-F]{3,8}$|^[a-zA-Z]+$", accent_color or "") else "#2563eb"
    safe_title = html.escape(title or "Document")
    safe_subtitle = html.escape(subtitle) if subtitle else ""

    base_css = f"""
    @page {{
        size: {PDF_PAGE_SIZE};
        margin: 18mm 16mm 20mm 16mm;
        @bottom-left {{ content: "{safe_title[:60]}"; font-family: "DejaVu Sans", sans-serif; font-size: 8pt; color: #64748b; }}
        @bottom-right {{ content: "Pagina " counter(page) " / " counter(pages); font-family: "DejaVu Sans", sans-serif; font-size: 8pt; color: #64748b; }}
    }}
    * {{ box-sizing: border-box; }}
    body {{ font-family: "DejaVu Sans", sans-serif; font-size: 10pt; line-height: 1.55; color: #1e293b; margin: 0; padding: 0; }}
    .doc-header {{ border-bottom: 3px solid {safe_accent}; padding-bottom: 10px; margin-bottom: 18px; }}
    .doc-title {{ font-size: 18pt; font-weight: 700; color: #0f172a; margin: 0 0 4px 0; line-height: 1.25; }}
    .doc-subtitle {{ font-size: 9pt; color: #64748b; margin: 0; }}
    h1, h2, h3, h4 {{ color: #0f172a; font-weight: 700; line-height: 1.3; page-break-after: avoid; break-after: avoid; }}
    h1 {{ font-size: 15pt; color: {safe_accent}; border-bottom: 1px solid #cbd5e1; padding-bottom: 4px; margin: 16px 0 8px 0; }}
    h2 {{ font-size: 12.5pt; color: #1e3a8a; margin: 14px 0 6px 0; }}
    h3 {{ font-size: 11pt; color: #334155; margin: 10px 0 4px 0; }}
    p {{ margin: 0 0 8px 0; }}
    a {{ color: {safe_accent}; text-decoration: underline; font-weight: 500; word-break: break-word; }}
    ul, ol {{ margin: 4px 0 10px 0; padding-left: 20px; }}
    li {{ margin-bottom: 4px; }}
    blockquote {{ border-left: 4px solid {safe_accent}; background-color: #eff6ff; color: #1e3a8a; margin: 10px 0; padding: 8px 12px; border-radius: 0 6px 6px 0; }}
    code {{ font-family: "DejaVu Sans Mono", monospace; font-size: 8.8pt; background-color: #f1f5f9; color: #be123c; padding: 1px 4px; border-radius: 3px; }}
    pre {{ font-family: "DejaVu Sans Mono", monospace; font-size: 8.5pt; background-color: #0f172a; color: #f8fafc; padding: 10px 12px; border-radius: 6px; margin: 8px 0 12px 0; white-space: pre-wrap; word-break: break-word; page-break-inside: avoid; }}
    pre code {{ background-color: transparent; color: inherit; padding: 0; font-size: inherit; }}
    table {{ width: 100%; border-collapse: collapse; margin: 10px 0 14px 0; font-size: 9.2pt; page-break-inside: auto; }}
    tr {{ page-break-inside: avoid; }}
    th {{ background-color: {safe_accent}; color: #ffffff; font-weight: 700; text-align: left; padding: 7px 9px; border: 1px solid #cbd5e1; }}
    td {{ padding: 6px 9px; border: 1px solid #cbd5e1; vertical-align: top; }}
    tr:nth-child(even) td {{ background-color: #f8fafc; }}
    hr {{ border: none; border-top: 1px solid #cbd5e1; margin: 14px 0; }}
    img {{ max-width: 100%; height: auto; display: block; margin: 10px auto; border-radius: 6px; page-break-inside: avoid; }}
    .page-break {{ page-break-after: always; break-after: page; }}
    .text-blue {{ color: #2563eb; }} .text-red {{ color: #dc2626; }} .text-green {{ color: #16a34a; }}
    .text-amber {{ color: #d97706; }} .text-purple {{ color: #7c3aed; }} .text-muted {{ color: #64748b; }}
    .badge {{ display: inline-block; padding: 2px 7px; font-size: 8pt; font-weight: 700; border-radius: 4px; background-color: #dbeafe; color: #1e40af; }}
    .callout-info {{ border-left: 4px solid #2563eb; background-color: #eff6ff; padding: 9px 12px; border-radius: 0 6px 6px 0; margin: 10px 0; }}
    .callout-success {{ border-left: 4px solid #16a34a; background-color: #f0fdf4; padding: 9px 12px; border-radius: 0 6px 6px 0; margin: 10px 0; }}
    .callout-warning {{ border-left: 4px solid #d97706; background-color: #fffbeb; padding: 9px 12px; border-radius: 0 6px 6px 0; margin: 10px 0; }}
    .callout-danger {{ border-left: 4px solid #dc2626; background-color: #fef2f2; padding: 9px 12px; border-radius: 0 6px 6px 0; margin: 10px 0; }}
    .msg-card {{ border: 1px solid #e2e8f0; border-radius: 8px; margin-bottom: 12px; overflow: hidden; }}
    .msg-header {{ padding: 6px 12px; font-size: 9pt; font-weight: 700; border-bottom: 1px solid #e2e8f0; }}
    .msg-user .msg-header {{ background-color: #ecfdf5; color: #047857; border-left: 4px solid #10b981; }}
    .msg-assistant .msg-header {{ background-color: #eff6ff; color: #1d4ed8; border-left: 4px solid #2563eb; }}
    .msg-other .msg-header {{ background-color: #f8fafc; color: #475569; border-left: 4px solid #94a3b8; }}
    .msg-meta {{ font-weight: 400; color: #64748b; font-size: 8pt; margin-left: 8px; }}
    .msg-body {{ padding: 10px 12px; background-color: #ffffff; }}
    """

    if re.match(r"^\s*(<!DOCTYPE\s+html|<html\b)", body_html, re.IGNORECASE):
        if "</head>" in body_html:
            return body_html.replace("</head>", f"<style>{base_css}</style></head>", 1)
        return f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>{base_css}</style></head><body>{body_html}</body></html>"

    header_block = ""
    starts_with_h1 = bool(re.match(r"^\s*<h1\b", body_html, re.IGNORECASE))
    if title and (subtitle or not starts_with_h1):
        sub_html = f'<p class="doc-subtitle">{safe_subtitle}</p>' if safe_subtitle else ""
        header_block = f'<div class="doc-header"><h1 class="doc-title" style="border:none;margin:0;padding:0;color:#0f172a;">{safe_title}</h1>{sub_html}</div>'

    return f"""<!DOCTYPE html>
<html lang="ro">
<head>
    <meta charset="utf-8">
    <title>{safe_title}</title>
    <style>{base_css}</style>
</head>
<body>
    {header_block}
    <div class="doc-content">
        {body_html}
    </div>
</body>
</html>"""


def _render_html_to_pdf_bytes(full_html: str) -> bytes:
    """Render full HTML5+CSS3 document to PDF bytes via WeasyPrint (with fpdf2 write_html fallback)."""
    if WEASYPRINT_AVAILABLE:
        return weasyprint.HTML(string=full_html).write_pdf()

    if FPDF_AVAILABLE:
        pdf = FPDF(format=PDF_PAGE_SIZE)
        pdf.set_auto_page_break(auto=True, margin=18)
        if os.path.exists(FONT_REGULAR):
            pdf.add_font("DejaVu", "", FONT_REGULAR)
            pdf.add_font("DejaVu", "B", FONT_BOLD)
            if os.path.exists(FONT_ITALIC):
                pdf.add_font("DejaVu", "I", FONT_ITALIC)
            if os.path.exists(FONT_BOLD_ITALIC):
                pdf.add_font("DejaVu", "BI", FONT_BOLD_ITALIC)
            pdf.set_font("DejaVu", "", 10)
        else:
            pdf.set_font("Helvetica", "", 10)
        pdf.add_page()
        body_match = re.search(r"<body[^>]*>(.*)</body>", full_html, re.IGNORECASE | re.DOTALL)
        body_only = body_match.group(1) if body_match else full_html
        pdf.write_html(_clean_text(body_only))
        output = pdf.output(dest="S")
        if isinstance(output, bytearray):
            return bytes(output)
        return output.encode("latin-1") if isinstance(output, str) else output

    raise PDFExportError("No PDF rendering engine available (install weasyprint or fpdf2).")


def _generate_pdf(
    messages: list[dict],
    chat_title: str,
    user_name: str = "User",
    include_metadata: bool = True,
) -> bytes:
    """Generate a richly formatted PDF from chat messages with links, colors, tables, and code blocks."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    subtitle = f"Exported: {now_str}  •  User: {user_name}  •  Messages: {len(messages)}" if include_metadata else ""

    role_labels = {"user": "You", "assistant": "Assistant", "system": "System", "tool": "Tool"}
    cards_html: list[str] = []
    all_temp_files: list[str] = []

    try:
        for msg in messages:
            role = msg.get("role", "unknown")
            raw_content = msg.get("content", "") or ""
            model = msg.get("model", "") or ""
            created_at = msg.get("created_at", "") or ""
            try:
                ts = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                time_str = ts.strftime("%H:%M:%S")
            except Exception:
                time_str = ""

            role_label = html.escape(role_labels.get(role, role.capitalize()))
            role_class = "msg-user" if role == "user" else ("msg-assistant" if role == "assistant" else "msg-other")

            meta_parts = []
            if time_str:
                meta_parts.append(html.escape(time_str))
            if model and role == "assistant":
                meta_parts.append(f"[{html.escape(str(model))}]")
            meta_html = f'<span class="msg-meta">{"  ".join(meta_parts)}</span>' if meta_parts else ""

            msg_md, msg_temps = _prepare_markdown_assets(raw_content)
            all_temp_files.extend(msg_temps)
            msg_body_html = _markdown_to_html_body(msg_md)
            cards_html.append(
                f'<div class="msg-card {role_class}">'
                f'<div class="msg-header">{role_label}{meta_html}</div>'
                f'<div class="msg-body">{msg_body_html}</div>'
                f'</div>'
            )

        full_html = _build_styled_html_doc(
            title=chat_title or "Chat Export",
            body_html="\n".join(cards_html),
            subtitle=subtitle,
            accent_color="#2563eb",
        )
        return _render_html_to_pdf_bytes(full_html)
    finally:
        _cleanup_temp_files(all_temp_files)


def _generate_markdown_pdf(
    title: str,
    markdown_content: str,
    accent_color: str = "#2563eb",
) -> bytes:
    """Generate a standalone richly styled PDF from Markdown and/or HTML content (with images & Mermaid)."""
    prepared_md, temp_files = _prepare_markdown_assets(markdown_content)
    try:
        body_html = _markdown_to_html_body(prepared_md)
        full_html = _build_styled_html_doc(
            title=title,
            body_html=body_html,
            subtitle="",
            accent_color=accent_color,
        )
        return _render_html_to_pdf_bytes(full_html)
    finally:
        _cleanup_temp_files(temp_files)


def _hex_to_rgb_tuple(color_str: str, fallback: tuple[int, int, int] = (37, 99, 235)) -> tuple[int, int, int]:
    """Parse hex (#rrggbb or #rgb) or named color into an (R, G, B) tuple."""
    NAMED = {
        "red": (220, 38, 38), "blue": (37, 99, 235), "green": (22, 163, 74),
        "amber": (217, 119, 6), "orange": (234, 88, 12), "purple": (124, 58, 237),
        "gray": (100, 116, 139), "grey": (100, 116, 139), "black": (15, 23, 42),
        "navy": (26, 82, 118), "teal": (13, 148, 136),
    }
    s = (color_str or "").strip().lower()
    if s in NAMED:
        return NAMED[s]
    if s.startswith("#"):
        h = s[1:]
        if len(h) == 3 and all(c in "0123456789abcdef" for c in h):
            return (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16))
        if len(h) >= 6 and all(c in "0123456789abcdef" for c in h[:6]):
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    return fallback


def _parse_inline_runs(
    raw_line: str,
    default_rgb: tuple[int, int, int] = (30, 41, 59),
    link_rgb: tuple[int, int, int] = (37, 99, 235),
) -> list[dict]:
    """Parse Markdown & inline HTML into run dicts with bold, italic, code, color, and url."""
    s = (raw_line or "").replace("<br/>", "\n").replace("<br>", "\n").replace("<br />", "\n")
    s = re.sub(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', r"[\2](\1)", s, flags=re.IGNORECASE | re.DOTALL)
    CLASS_COLORS = {
        "text-red": "#dc2626", "text-blue": "#2563eb", "text-green": "#16a34a",
        "text-amber": "#d97706", "text-purple": "#7c3aed", "text-muted": "#64748b", "badge": "#1e40af",
    }
    for cls_name, hex_val in CLASS_COLORS.items():
        s = re.sub(
            rf'<span\b[^>]*class=["\'][^"\']*\b{cls_name}\b[^"\']*["\'][^>]*>(.*?)</span>',
            rf'<span style="color: {hex_val};">\1</span>', s, flags=re.IGNORECASE | re.DOTALL,
        )
    s = re.sub(r'<font\b[^>]*color=["\']([^"\']+)["\'][^>]*>(.*?)</font>', r'<span style="color: \1;">\2</span>', s, flags=re.IGNORECASE | re.DOTALL)
    s = re.sub(r"</?(?:strong|b)\b[^>]*>", "**", s, flags=re.IGNORECASE)
    s = re.sub(r"</?(?:em|i)\b[^>]*>", "*", s, flags=re.IGNORECASE)

    span_pat = re.compile(r'<span\b[^>]*style=["\']([^"\']*)["\'][^>]*>(.*?)</span>', re.IGNORECASE | re.DOTALL)
    segments: list[tuple[str, tuple[int, int, int], bool]] = []
    last_idx = 0
    for m in span_pat.finditer(s):
        if m.start() > last_idx:
            segments.append((s[last_idx:m.start()], default_rgb, False))
        style_str, inner = m.group(1), m.group(2)
        c_match = re.search(r"color\s*:\s*([^;]+)", style_str, re.IGNORECASE)
        seg_rgb = _hex_to_rgb_tuple(c_match.group(1).strip(), default_rgb) if c_match else default_rgb
        seg_bold = bool(re.search(r"font-weight\s*:\s*(bold|[6789]00)", style_str, re.IGNORECASE))
        segments.append((inner, seg_rgb, seg_bold))
        last_idx = m.end()
    if last_idx < len(s):
        segments.append((s[last_idx:], default_rgb, False))

    token_pat = re.compile(
        r"\[([^\]]+)\]\(([^)\s]+)\)|(https?://[^\s<>\"')\]]+)|(\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b)|(\*\*[^*]+\*\*)|(\*[^*]+\*)|(`[^`]+`)",
        re.DOTALL,
    )
    runs: list[dict] = []
    for seg_text, seg_rgb, seg_bold in segments:
        clean_seg = re.sub(r"<[^>]+>", "", seg_text)
        pos = 0
        for tm in token_pat.finditer(clean_seg):
            if tm.start() > pos:
                runs.append({"text": html.unescape(clean_seg[pos:tm.start()]), "bold": seg_bold, "italic": False, "code": False, "color": seg_rgb, "url": None})
            if tm.group(1) is not None:
                lbl = re.sub(r"\*\*(.+?)\*\*", r"\1", tm.group(1))
                runs.append({"text": html.unescape(lbl), "bold": seg_bold, "italic": False, "code": False, "color": link_rgb, "url": tm.group(2).strip()})
            elif tm.group(3) is not None:
                raw_u, trail = tm.group(3), ""
                while raw_u and raw_u[-1] in ".,;:!?":
                    trail = raw_u[-1] + trail
                    raw_u = raw_u[:-1]
                runs.append({"text": raw_u, "bold": seg_bold, "italic": False, "code": False, "color": link_rgb, "url": raw_u})
                if trail:
                    runs.append({"text": trail, "bold": seg_bold, "italic": False, "code": False, "color": seg_rgb, "url": None})
            elif tm.group(4) is not None:
                em = tm.group(4)
                runs.append({"text": em, "bold": seg_bold, "italic": False, "code": False, "color": link_rgb, "url": f"mailto:{em}"})
            elif tm.group(5) is not None:
                runs.append({"text": html.unescape(tm.group(5)[2:-2]), "bold": True, "italic": False, "code": False, "color": seg_rgb, "url": None})
            elif tm.group(6) is not None:
                runs.append({"text": html.unescape(tm.group(6)[1:-1]), "bold": seg_bold, "italic": True, "code": False, "color": seg_rgb, "url": None})
            elif tm.group(7) is not None:
                runs.append({"text": html.unescape(tm.group(7)[1:-1]), "bold": seg_bold, "italic": False, "code": True, "color": (190, 18, 60), "url": None})
            pos = tm.end()
        if pos < len(clean_seg):
            runs.append({"text": html.unescape(clean_seg[pos:]), "bold": seg_bold, "italic": False, "code": False, "color": seg_rgb, "url": None})
    return runs or [{"text": "", "bold": False, "italic": False, "code": False, "color": default_rgb, "url": None}]


def _docx_add_runs(paragraph: Any, raw_text: str, default_rgb: tuple[int, int, int] = (30, 41, 59), font_pt: float = 10.5, force_bold: bool = False) -> None:
    """Append rich inline runs (with colors, bold/italic, and clickable w:hyperlink) to a python-docx paragraph."""
    from docx.shared import Pt, RGBColor
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.opc.constants import RELATIONSHIP_TYPE

    for r_info in _parse_inline_runs(raw_text, default_rgb=default_rgb):
        txt = r_info["text"]
        if not txt:
            continue
        rgb = r_info["color"]
        is_b = force_bold or r_info["bold"]
        url = r_info["url"]

        if url:
            r_id = paragraph.part.relate_to(url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
            hyperlink = OxmlElement("w:hyperlink")
            hyperlink.set(qn("r:id"), r_id)
            new_run = OxmlElement("w:r")
            rPr = OxmlElement("w:rPr")
            c_el = OxmlElement("w:color")
            c_el.set(qn("w:val"), f"{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}")
            rPr.append(c_el)
            u_el = OxmlElement("w:u")
            u_el.set(qn("w:val"), "single")
            rPr.append(u_el)
            if is_b:
                rPr.append(OxmlElement("w:b"))
            sz_el = OxmlElement("w:sz")
            sz_el.set(qn("w:val"), str(int(font_pt * 2)))
            rPr.append(sz_el)
            new_run.append(rPr)
            t_el = OxmlElement("w:t")
            t_el.set(qn("xml:space"), "preserve")
            t_el.text = txt
            new_run.append(t_el)
            hyperlink.append(new_run)
            paragraph._p.append(hyperlink)
        else:
            run = paragraph.add_run(txt)
            run.bold = is_b
            run.italic = r_info["italic"]
            run.font.size = Pt(font_pt - 1 if r_info["code"] else font_pt)
            if r_info["code"]:
                run.font.name = "DejaVu Sans Mono"
            run.font.color.rgb = RGBColor(rgb[0], rgb[1], rgb[2])


def _generate_markdown_docx(title: str, markdown_content: str, accent_color: str = "#2563eb") -> bytes:
    """Generate a richly formatted Word (.docx) document from Markdown/HTML with links, colors, tables, images & Mermaid."""
    import io
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    prepared_md, temp_files = _prepare_markdown_assets(markdown_content)
    accent_rgb = _hex_to_rgb_tuple(accent_color, (37, 99, 235))
    accent_hex = f"{accent_rgb[0]:02X}{accent_rgb[1]:02X}{accent_rgb[2]:02X}"

    try:
        doc = Document()
        for sec in doc.sections:
            sec.top_margin = sec.bottom_margin = sec.left_margin = sec.right_margin = Inches(0.75)

        raw_lines = prepared_md.split("\n")
        first_ne = next((ln.strip() for ln in raw_lines if ln.strip()), "")
        if title and not (first_ne.startswith("# ") or re.match(r"^<h1\b", first_ne, re.IGNORECASE)):
            _docx_add_runs(doc.add_paragraph(), title, default_rgb=accent_rgb, font_pt=18, force_bold=True)

        i = 0
        while i < len(raw_lines):
            line = raw_lines[i]
            st = line.strip()
            if not st or st in ("---", "***", "___"):
                i += 1
                continue
            if st == "---PAGEBREAK---":
                doc.add_page_break()
                i += 1
                continue
            if st.startswith("```"):
                code_l = []
                i += 1
                while i < len(raw_lines) and not raw_lines[i].strip().startswith("```"):
                    code_l.append(raw_lines[i])
                    i += 1
                i += 1
                r = doc.add_paragraph().add_run("\n".join(code_l))
                r.font.name, r.font.size, r.font.color.rgb = "DejaVu Sans Mono", Pt(8.5), RGBColor(15, 23, 42)
                continue

            img_m = re.search(r"!\[[^\]]*\]\(file://([^)]+)\)|<img\b[^>]*src=[\"']file://([^\"']+)[\"']", st, re.IGNORECASE)
            if img_m:
                img_p = img_m.group(1) or img_m.group(2)
                if img_p and os.path.exists(img_p):
                    p_img = doc.add_paragraph()
                    p_img.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    p_img.add_run().add_picture(img_p, width=Inches(5.6))
                i += 1
                continue

            if st.startswith("|") and "|" in st[1:]:
                t_rows = []
                while i < len(raw_lines) and raw_lines[i].strip().startswith("|"):
                    rs = raw_lines[i].strip()
                    if not re.match(r"^\|[\s\-:|]+\|?$", rs):
                        cells = [c.strip() for c in rs.strip("|").split("|")]
                        if any(cells):
                            t_rows.append(cells)
                    i += 1
                if t_rows:
                    cols = max(len(r) for r in t_rows)
                    tbl = doc.add_table(rows=len(t_rows), cols=cols)
                    tbl.style = "Table Grid"
                    for r_idx, row_cells in enumerate(t_rows):
                        for c_idx in range(cols):
                            val = row_cells[c_idx] if c_idx < len(row_cells) else ""
                            cell = tbl.cell(r_idx, c_idx)
                            cp = cell.paragraphs[0]
                            if r_idx == 0 and len(t_rows) > 1:
                                cell._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="{accent_hex}"/>'))
                                _docx_add_runs(cp, val, default_rgb=(255, 255, 255), font_pt=9.5, force_bold=True)
                            else:
                                if r_idx % 2 == 1:
                                    cell._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="F8FAFC"/>'))
                                _docx_add_runs(cp, val, default_rgb=(30, 41, 59), font_pt=9.5)
                continue

            h_html = re.match(r"^<(h[1-4]|p)\b([^>]*)>(.*)</\1>$", st, re.IGNORECASE)
            if h_html:
                tag, attrs, inner = h_html.group(1).lower(), h_html.group(2), h_html.group(3)
                p = doc.add_paragraph()
                if "center" in attrs.lower():
                    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                cm = re.search(r"color\s*:\s*([^;\"']+)", attrs, re.IGNORECASE)
                def_c = accent_rgb if tag.startswith("h") else (30, 41, 59)
                c_rgb = _hex_to_rgb_tuple(cm.group(1), def_c) if cm else def_c
                sz = {"h1": 16, "h2": 13, "h3": 11.5, "h4": 10.5, "p": 10}[tag]
                _docx_add_runs(p, inner, default_rgb=c_rgb, font_pt=sz, force_bold=tag.startswith("h"))
                i += 1
                continue

            if st.startswith("#"):
                hm = re.match(r"^(#+)\s+(.*)$", st)
                if hm:
                    lvl = min(len(hm.group(1)), 4)
                    sz = {1: 16, 2: 13, 3: 11.5, 4: 10.5}[lvl]
                    _docx_add_runs(doc.add_paragraph(), hm.group(2), default_rgb=accent_rgb if lvl <= 2 else (30, 58, 138), font_pt=sz, force_bold=True)
                    i += 1
                    continue

            if re.match(r"^(\s*[-*+])\s+", line):
                _docx_add_runs(doc.add_paragraph(style="List Bullet"), re.sub(r"^\s*[-*+]\s+", "", line), default_rgb=(30, 41, 59), font_pt=10)
                i += 1
                continue

            p = doc.add_paragraph()
            if "text-align: center" in st.lower():
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            _docx_add_runs(p, st, default_rgb=(30, 41, 59), font_pt=10)
            i += 1

        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()
    finally:
        _cleanup_temp_files(temp_files)


def _pptx_fill_para(para: Any, raw_text: str, default_rgb: tuple[int, int, int] = (30, 41, 59), font_pt: float = 14, force_bold: bool = False) -> None:
    """Populate a python-pptx paragraph with rich inline runs (colors, bold/italic, clickable hyperlinks)."""
    from pptx.util import Pt
    from pptx.dml.color import RGBColor

    for r_info in _parse_inline_runs(raw_text, default_rgb=default_rgb):
        txt = r_info["text"]
        if not txt:
            continue
        run = para.add_run()
        run.text = txt
        run.font.bold = force_bold or r_info["bold"]
        run.font.italic = r_info["italic"]
        run.font.size = Pt(font_pt)
        rgb = r_info["color"]
        run.font.color.rgb = RGBColor(rgb[0], rgb[1], rgb[2])
        if r_info["url"]:
            run.hyperlink.address = r_info["url"]


def _generate_markdown_pptx(title: str, markdown_content: str, accent_color: str = "#2563eb") -> bytes:
    """Generate a 16:9 Widescreen PowerPoint (.pptx) presentation from Markdown/HTML with links, colors, tables, images & Mermaid."""
    import io
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE

    prepared_md, temp_files = _prepare_markdown_assets(markdown_content)
    accent_rgb = _hex_to_rgb_tuple(accent_color, (37, 99, 235))
    accent_c = RGBColor(accent_rgb[0], accent_rgb[1], accent_rgb[2])

    try:
        prs = Presentation()
        prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
        blank_layout = prs.slide_layouts[6]

        slides_data: list[dict] = []
        cur = {"title": title or "Prezentare", "bullets": [], "images": [], "table": []}
        raw_lines = prepared_md.split("\n")
        i = 0
        while i < len(raw_lines):
            ln = raw_lines[i]
            st = ln.strip()
            if not st or st in ("---", "***", "___"):
                i += 1
                continue
            if st == "---PAGEBREAK---":
                if cur["bullets"] or cur["images"] or cur["table"]:
                    slides_data.append(cur)
                    cur = {"title": title or "Slide", "bullets": [], "images": [], "table": []}
                i += 1
                continue
            if st.startswith("```"):
                code_l = []
                i += 1
                while i < len(raw_lines) and not raw_lines[i].strip().startswith("```"):
                    code_l.append(raw_lines[i])
                    i += 1
                i += 1
                cur["bullets"].append("`" + " | ".join(code_l[:6]) + "`")
                continue

            img_m = re.search(r"!\[[^\]]*\]\(file://([^)]+)\)|<img\b[^>]*src=[\"']file://([^\"']+)[\"']", st, re.IGNORECASE)
            if img_m:
                ip = img_m.group(1) or img_m.group(2)
                if ip and os.path.exists(ip):
                    cur["images"].append(ip)
                i += 1
                continue

            if st.startswith("|") and "|" in st[1:]:
                while i < len(raw_lines) and raw_lines[i].strip().startswith("|"):
                    rs = raw_lines[i].strip()
                    if not re.match(r"^\|[\s\-:|]+\|?$", rs):
                        cells = [c.strip() for c in rs.strip("|").split("|")]
                        if any(cells):
                            cur["table"].append(cells)
                    i += 1
                continue

            hm = re.match(r"^(#{1,2})\s+(.*)$", st) or re.match(r"^<(h[1-2])\b[^>]*>(.*)</\1>$", st, re.IGNORECASE)
            if hm:
                h_txt = re.sub(r"<[^>]+>", "", hm.group(2)).strip()
                if not cur["bullets"] and not cur["images"] and not cur["table"] and len(slides_data) == 0:
                    cur["title"] = h_txt
                else:
                    slides_data.append(cur)
                    cur = {"title": h_txt, "bullets": [], "images": [], "table": []}
                i += 1
                continue

            cur["bullets"].append(re.sub(r"^\s*[-*+]\s+", "", st))
            i += 1

        if cur["bullets"] or cur["images"] or cur["table"] or not slides_data:
            slides_data.append(cur)

        for sdata in slides_data:
            slide = prs.slides.add_slide(blank_layout)
            bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(13.333), Inches(1.05))
            bar.fill.solid()
            bar.fill.fore_color.rgb = accent_c
            bar.line.fill.background()
            _pptx_fill_para(bar.text_frame.paragraphs[0], sdata["title"], default_rgb=(255, 255, 255), font_pt=22, force_bold=True)

            has_img = len(sdata["images"]) > 0
            text_w = Inches(6.8) if has_img else Inches(12.1)

            if sdata["bullets"]:
                tb = slide.shapes.add_textbox(Inches(0.6), Inches(1.3), text_w, Inches(5.5))
                tf = tb.text_frame
                tf.word_wrap = True
                for b_idx, b_line in enumerate(sdata["bullets"][:12]):
                    p = tf.paragraphs[0] if b_idx == 0 else tf.add_paragraph()
                    p.space_after = Pt(8)
                    _pptx_fill_para(p, f"•  {b_line}", default_rgb=(30, 41, 59), font_pt=14)

            if sdata["table"] and not has_img:
                t_rows = sdata["table"][:8]
                cols = max(len(r) for r in t_rows)
                top_y = Inches(3.8) if sdata["bullets"] else Inches(1.5)
                tbl = slide.shapes.add_table(len(t_rows), cols, Inches(0.6), top_y, Inches(12.1), Inches(0.45 * len(t_rows))).table
                for r_i, r_cells in enumerate(t_rows):
                    for c_i in range(cols):
                        cell = tbl.cell(r_i, c_i)
                        val = r_cells[c_i] if c_i < len(r_cells) else ""
                        if r_i == 0 and len(t_rows) > 1:
                            cell.fill.solid()
                            cell.fill.fore_color.rgb = accent_c
                            _pptx_fill_para(cell.text_frame.paragraphs[0], val, default_rgb=(255, 255, 255), font_pt=12, force_bold=True)
                        else:
                            _pptx_fill_para(cell.text_frame.paragraphs[0], val, default_rgb=(30, 41, 59), font_pt=11)

            if has_img:
                img_left = Inches(7.6) if sdata["bullets"] else Inches(3.0)
                img_w = Inches(5.1) if sdata["bullets"] else Inches(7.3)
                slide.shapes.add_picture(sdata["images"][0], img_left, Inches(1.4), width=img_w)

        buf = io.BytesIO()
        prs.save(buf)
        return buf.getvalue()
    finally:
        _cleanup_temp_files(temp_files)


class Tools:
    """Open WebUI Tools class for PDF Generation and Chat Export."""
    
    def __init__(self):
        self.dep_error = _check_dependencies()

    async def create_pdf_document(
        self,
        title: str,
        markdown_content: str,
        accent_color: str = "#2563eb",
        __user__: dict = None,
        __event_emitter__: Any = None,
    ) -> str:
        """
        Generate and save a standalone formatted PDF file from Markdown and/or HTML content
        (such as a CV, report, offer, guide, or technical summary) with full support for
        clickable links, colors, styled tables, code blocks, and Romanian diacritics.

        :param title: Document title displayed at the top of the PDF and used for the filename.
        :param markdown_content: Markdown or HTML content. Supports links `[Text](https://...)` or `<a href="...">`, inline HTML colors `<span style="color: #dc2626">...</span>`, callout boxes `<div class="callout-info">...</div>`, tables, headings, lists, and `---PAGEBREAK---`.
        :param accent_color: Optional hex color for headings, table headers, and links (default: `#2563eb`).
        :return: Markdown summary and download link for the generated PDF.
        """
        if self.dep_error:
            return json.dumps({"error": "dependencies", "detail": self.dep_error}, ensure_ascii=False)
        if not __user__:
            return json.dumps({"error": "auth", "detail": "User context required"}, ensure_ascii=False)
        user_id = _get_user_id(__user__)
        if not user_id:
            return json.dumps({"error": "auth", "detail": "Could not determine user ID"}, ensure_ascii=False)
        try:
            if __event_emitter__:
                await __event_emitter__({
                    "type": "status",
                    "data": {"description": f"Generating PDF document '{title}'...", "done": False}
                })
            pdf_bytes = _generate_markdown_pdf(
                title=title,
                markdown_content=markdown_content,
                accent_color=accent_color or "#2563eb",
            )
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_title = "".join(c if c.isalnum() or c in "._- " else "_" for c in (title or "document")).strip() or "document"
            filename = f"{safe_title}_{timestamp}.pdf"
            file_info = _save_pdf_to_filestore(pdf_bytes, filename, user_id)
            await _emit_pdf_file(__event_emitter__, file_info)
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"PDF ready: {filename}", "done": True}})
            download_url = f"/api/v1/files/{file_info['id']}/content?attachment=true"
            return (
                f"✅ **PDF Document Created**\n\n"
                f"**File:** `{filename}`\n"
                f"**Size:** {len(pdf_bytes) / 1024:.1f} KB\n\n"
                f"[📥 Download PDF]({download_url})"
            )
        except Exception as e:
            return json.dumps({"error": "unexpected", "detail": f"{type(e).__name__}: {e}"}, ensure_ascii=False)

    async def create_word_document(
        self,
        title: str,
        markdown_content: str,
        accent_color: str = "#2563eb",
        __user__: dict = None,
        __event_emitter__: Any = None,
    ) -> str:
        """
        Generate and save a formatted Microsoft Word (.docx) document from Markdown and/or HTML
        content with full support for clickable links, inline colors, colored tables, images,
        Mermaid diagrams (```mermaid ... ```), and Romanian diacritics.

        :param title: Document title displayed at the top and used for the .docx filename.
        :param markdown_content: Markdown or HTML content (supports links, inline colors, tables, images, and ```mermaid diagrams).
        :param accent_color: Optional hex color for headings, table headers, and links (default: `#2563eb`).
        :return: Markdown summary and download link for the generated Word (.docx) file.
        """
        if not __user__:
            return json.dumps({"error": "auth", "detail": "User context required"}, ensure_ascii=False)
        user_id = _get_user_id(__user__)
        try:
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"Generating Word (.docx) '{title}'...", "done": False}})
            docx_bytes = _generate_markdown_docx(title=title, markdown_content=markdown_content, accent_color=accent_color or "#2563eb")
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_title = "".join(c if c.isalnum() or c in "._- " else "_" for c in (title or "document")).strip() or "document"
            filename = f"{safe_title}_{timestamp}.docx"
            file_info = _save_pdf_to_filestore(docx_bytes, filename, user_id)
            await _emit_pdf_file(__event_emitter__, file_info)
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"Word ready: {filename}", "done": True}})
            download_url = f"/api/v1/files/{file_info['id']}/content?attachment=true"
            return (
                f"✅ **Word (.docx) Document Created**\n\n"
                f"**File:** `{filename}`\n"
                f"**Size:** {len(docx_bytes) / 1024:.1f} KB\n\n"
                f"[📥 Download Word (.docx)]({download_url})"
            )
        except Exception as e:
            return json.dumps({"error": "unexpected", "detail": f"{type(e).__name__}: {e}"}, ensure_ascii=False)

    async def create_powerpoint_presentation(
        self,
        title: str,
        markdown_content: str,
        accent_color: str = "#2563eb",
        __user__: dict = None,
        __event_emitter__: Any = None,
    ) -> str:
        """
        Generate and save a 16:9 Widescreen PowerPoint (.pptx) presentation from Markdown and/or HTML
        content with full support for clickable links, inline colors, styled tables, images,
        and Mermaid diagrams (```mermaid ... ```). Each `#` or `##` heading starts a new slide.

        :param title: Presentation title used for the header and .pptx filename.
        :param markdown_content: Markdown/HTML slide content (`#` or `##` starts a new slide; supports bullet lists, links, colors, tables, images, and ```mermaid diagrams).
        :param accent_color: Optional hex color for slide header bars and table headers (default: `#2563eb`).
        :return: Markdown summary and download link for the generated PowerPoint (.pptx) file.
        """
        if not __user__:
            return json.dumps({"error": "auth", "detail": "User context required"}, ensure_ascii=False)
        user_id = _get_user_id(__user__)
        try:
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"Generating PowerPoint (.pptx) '{title}'...", "done": False}})
            pptx_bytes = _generate_markdown_pptx(title=title, markdown_content=markdown_content, accent_color=accent_color or "#2563eb")
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_title = "".join(c if c.isalnum() or c in "._- " else "_" for c in (title or "presentation")).strip() or "presentation"
            filename = f"{safe_title}_{timestamp}.pptx"
            file_info = _save_pdf_to_filestore(pptx_bytes, filename, user_id)
            await _emit_pdf_file(__event_emitter__, file_info)
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"PowerPoint ready: {filename}", "done": True}})
            download_url = f"/api/v1/files/{file_info['id']}/content?attachment=true"
            return (
                f"✅ **PowerPoint (.pptx) Presentation Created**\n\n"
                f"**File:** `{filename}`\n"
                f"**Size:** {len(pptx_bytes) / 1024:.1f} KB\n\n"
                f"[📥 Download PowerPoint (.pptx)]({download_url})"
            )
        except Exception as e:
            return json.dumps({"error": "unexpected", "detail": f"{type(e).__name__}: {e}"}, ensure_ascii=False)

    async def generate_ai_image(
        self,
        prompt: str,
        width: int = 1024,
        height: int = 576,
        __user__: dict = None,
        __event_emitter__: Any = None,
    ) -> str:
        """
        Generate an AI image from a text prompt, save it in Open WebUI's file store,
        display it directly in the chat, and return its `/api/v1/files/{id}/content` URL
        (which can also be embedded directly into PDF, Word, or PowerPoint documents).

        :param prompt: Detailed description in English of the image or illustration to generate.
        :param width: Image width in pixels (default: 1024).
        :param height: Image height in pixels (default: 576).
        :return: Markdown displaying the generated image and its download/embed link.
        """
        if not __user__:
            return json.dumps({"error": "auth", "detail": "User context required"}, ensure_ascii=False)
        user_id = _get_user_id(__user__)
        try:
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"Generating AI image: '{prompt[:50]}'...", "done": False}})
            png_bytes = _generate_ai_image_bytes(prompt=prompt, width=int(width or 1024), height=int(height or 576))
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"ai_image_{timestamp}.png"
            file_info = _save_pdf_to_filestore(png_bytes, filename, user_id, content_type="image/png")
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": "AI image generated", "done": True}})
            img_url = f"/api/v1/files/{file_info['id']}/content"
            return (
                f"✅ **AI Image Generated**\n\n"
                f"![{prompt[:60]}]({img_url})\n\n"
                f"**Embed URL (for PDF / Word / PPTX):** `{img_url}`\n"
                f"[📥 Download PNG]({img_url}?attachment=true)"
            )
        except Exception as e:
            return json.dumps({"error": "unexpected", "detail": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
    
    async def export_chat_pdf(
        self,
        chat_id: str = "",
        include_metadata: bool = True,
        __user__: dict = None,
        __chat_id__: str = "",
        __event_emitter__: Any = None,
    ) -> str:
        """
        Export an entire chat conversation as a formatted PDF file.

        :param chat_id: Optional Chat ID to export. Leave empty to export the current or most recent chat.
        :param include_metadata: Include timestamps, model info, and export metadata.
        :return: Markdown summary and download link to the generated PDF.
        """
        if self.dep_error:
            return json.dumps({"error": "dependencies", "detail": self.dep_error}, ensure_ascii=False)
        if not __user__:
            return json.dumps({"error": "auth", "detail": "User context required"}, ensure_ascii=False)
        user_id = _get_user_id(__user__)
        if not user_id:
            return json.dumps({"error": "auth", "detail": "Could not determine user ID"}, ensure_ascii=False)
        try:
            target_chat_id = chat_id or __chat_id__
            if not target_chat_id:
                chats = _fetch_user_chats(user_id, limit=1)
                if not chats:
                    return json.dumps({"error": "no_chats", "detail": "No chats found for this user"}, ensure_ascii=False)
                target_chat_id = chats[0]["id"]
            chat_info = _fetch_chat_info(target_chat_id)
            if not chat_info:
                return json.dumps({"error": "not_found", "detail": f"Chat {target_chat_id} not found"}, ensure_ascii=False)
            if chat_info["user_id"] != user_id:
                return json.dumps({"error": "forbidden", "detail": "Access denied to this chat"}, ensure_ascii=False)
            messages = _fetch_chat_messages(target_chat_id, user_id)
            if not messages:
                return json.dumps({"error": "empty", "detail": "Chat has no messages"}, ensure_ascii=False)
            if __event_emitter__:
                await __event_emitter__({
                    "type": "status",
                    "data": {"description": f"Generating PDF for {len(messages)} messages...", "done": False}
                })
            pdf_bytes = _generate_pdf(
                messages=messages, chat_title=chat_info.get("title", "Untitled Chat"),
                user_name=__user__.get("name", "User"), include_metadata=include_metadata,
            )
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_title = "".join(c if c.isalnum() or c in "._- " else "_" for c in chat_info.get("title", "chat"))
            filename = f"{safe_title}_{timestamp}.pdf"
            file_info = _save_pdf_to_filestore(pdf_bytes, filename, user_id)
            await _emit_pdf_file(__event_emitter__, file_info)
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"PDF generated: {filename}", "done": True}})
            download_url = f"/api/v1/files/{file_info['id']}/content?attachment=true"
            return f"✅ **PDF Export Complete**\n\n**Chat:** {chat_info.get('title', 'Untitled')}\n**Messages:** {len(messages)}\n**Size:** {len(pdf_bytes) / 1024:.1f} KB\n\n[📥 Download PDF]({download_url})"
        except PDFExportError as e:
            return json.dumps({"error": "export", "detail": str(e)}, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"error": "unexpected", "detail": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
    
    async def export_messages_pdf(
        self,
        message_ids: str = "",
        include_metadata: bool = True,
        __user__: dict = None,
        __event_emitter__: Any = None,
    ) -> str:
        if self.dep_error:
            return json.dumps({"error": "dependencies", "detail": self.dep_error}, ensure_ascii=False)
        if not __user__:
            return json.dumps({"error": "auth", "detail": "User context required"}, ensure_ascii=False)
        if not message_ids.strip():
            return json.dumps({"error": "no_messages", "detail": "No message IDs provided"}, ensure_ascii=False)
        user_id = _get_user_id(__user__)
        msg_ids = [m.strip() for m in message_ids.split(",") if m.strip()]
        try:
            # Get all chats for user, then find messages
            conn = sqlite3.connect(WEBUI_DB)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, chat FROM chat WHERE user_id = ? AND archived = 0",
                (user_id,)
            )
            all_chats = cursor.fetchall()
            conn.close()
            
            import json
            messages = []
            chat_title = "Selected Messages"
            
            for chat_row in all_chats:
                chat_data = json.loads(chat_row["chat"])
                messages_dict = chat_data.get("history", {}).get("messages", {})
                for msg_id in msg_ids:
                    if msg_id in messages_dict:
                        msg = messages_dict[msg_id]
                        if not chat_title or chat_title == "Selected Messages":
                            chat_title = chat_data.get("title", "Unknown Chat")
                        
                        timestamp = msg.get("timestamp", 0)
                        if isinstance(timestamp, (int, float)):
                            ts_seconds = timestamp / 1000 if timestamp > 1e12 else timestamp
                            created_at = datetime.fromtimestamp(ts_seconds).isoformat()
                        else:
                            created_at = datetime.now().isoformat()
                        
                        model = msg.get("model", "")
                        if isinstance(model, dict):
                            model = model.get("name", "") or model.get("id", "")
                        
                        messages.append({
                            "id": msg_id,
                            "chat_id": chat_row["id"],
                            "role": msg.get("role", "unknown"),
                            "content": msg.get("content", ""),
                            "model": model,
                            "created_at": created_at,
                            "updated_at": created_at,
                        })
            
            if not messages:
                return json.dumps({"error": "not_found", "detail": "No messages found or access denied"}, ensure_ascii=False)
            
            # Sort by timestamp
            messages.sort(key=lambda m: m["created_at"])
            
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"Generating PDF for {len(messages)} selected messages...", "done": False}})
            
            pdf_bytes = _generate_pdf(messages=messages, chat_title=f"{chat_title} (Selected Messages)", user_name=__user__.get("name", "User"), include_metadata=include_metadata)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"selected_messages_{timestamp}.pdf"
            file_info = _save_pdf_to_filestore(pdf_bytes, filename, user_id)
            if __event_emitter__:
                await __event_emitter__({"type": "status", "data": {"description": f"PDF generated: {filename}", "done": True}})
            download_url = f"/api/v1/files/{file_info['id']}/content?attachment=true"
            return f"✅ **PDF Export Complete**\n\n**Source:** {chat_title} (Selected Messages)\n**Messages:** {len(messages)}\n**Size:** {len(pdf_bytes) / 1024:.1f} KB\n\n[📥 Download PDF]({download_url})"
        except Exception as e:
            return json.dumps({"error": "unexpected", "detail": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
    
    async def list_user_chats(self, limit: int = 20, __user__: dict = None) -> str:
        if not __user__:
            return json.dumps({"error": "auth", "detail": "User context required"}, ensure_ascii=False)
        user_id = _get_user_id(__user__)
        chats = _fetch_user_chats(user_id, limit=limit)
        if not chats:
            return "No chats found."
        lines = ["## Your Recent Chats\n"]
        for chat in chats:
            updated = chat.get("updated_at", "")
            try:
                updated_dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                updated_str = updated_dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                updated_str = updated
            lines.append(f"- **{chat.get('title', 'Untitled')}**  \n  ID: `{chat['id']}` | Updated: {updated_str}")
        lines.append("\n*Use the Chat ID with `export_chat_pdf` to export a specific conversation.*")
        return "\n".join(lines)


if __name__ == "__main__":
    import asyncio
    async def test():
        user = {"id": "test-user", "name": "Test User"}
        tools = Tools()
        print("=== List Chats ===")
        result = await tools.list_user_chats(limit=5, __user__=user)
        print(result)
    asyncio.run(test())