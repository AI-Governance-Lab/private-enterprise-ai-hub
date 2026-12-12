# Documents, OCR and RAG

How uploaded documents are turned into model context, and how to tune it.

## Pipeline

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant W as Open WebUI
    participant T as Apache Tika
    participant G as LiteLLM :4000
    participant M as Model provider
    U->>W: Upload PDF, DOCX, XLSX or a scanned document
    W->>T: Extract text (OCR for scanned pages)
    T-->>W: Plain text (the file stays in uploads/ on RAID)
    alt Full-context mode (default)
        W->>G: Prompt + full extracted text
    else Retrieval mode
        W->>G: Embed chunks (text-embedding-004)
        G-->>W: Vectors stored locally
        W->>G: Prompt + top-k matching chunks
    end
    G->>M: Stateless inference
    M-->>U: Answer with source citations
```

## What `run.sh` configures

| Setting | Value | Why |
|---|---|---|
| `CONTENT_EXTRACTION_ENGINE` | `tika` | Tika handles text PDFs, scanned PDFs, Office files, and mixed layouts in one container |
| `TIKA_SERVER_URL` | `http://tika:9998` | Reached over the container network |
| `RAG_PDF_EXTRACT_IMAGES` | `False` | Avoids slow CPU-bound local OCR inside Open WebUI; Tika does the OCR |
| `BYPASS_EMBEDDING_AND_RETRIEVAL` | `True` | Sends the whole extracted document to the model |
| `RAG_EMBEDDING_ENGINE` / `RAG_EMBEDDING_MODEL` | `openai` / `text-embedding-004` | Cloud embeddings through LiteLLM, used when retrieval mode is on |

Settings saved in **Admin Panel → Settings → Documents** take precedence over these environment variables.

## Full-context vs. retrieval mode

**Full-context (default).** Current models (Gemini 3.x, GLM-5.2) have context windows of up to 1M tokens, so most documents fit whole. The model sees everything, nothing is missed by chunking, and no embeddings are needed.

**Retrieval.** For large document libraries, or to cut tokens per request, turn off **Bypass Embedding and Retrieval** in **Admin Panel → Settings → Documents**. Open WebUI then chunks and embeds documents with `text-embedding-004` (768 dimensions, via LiteLLM) and sends only the best-matching chunks. Starting points for tuning:

| Setting | Start with | Adjust when |
|---|---|---|
| Chunk size / overlap | 1000 / 100 tokens | Raise for long technical sections |
| Top K | 3–5 | Raise if answers miss relevant passages |
| Hybrid search (BM25 + vectors) | On | Helps with exact codes, IDs, and names |
| Relevance threshold | 0 | Raise if unrelated chunks show up |

## Related tools

- **PDF, Word and PowerPoint export** ([`pdf_export_tool.py`](../openwebui-tools/pdf_export_tool.py)): the model can produce styled `.pdf`, `.docx`, and `.pptx` files (tables, code, images, Mermaid diagrams) or export a chat to PDF.
- **CAD reconciliation** ([CAD_README.md](../CAD_README.md)): extracts areas from `.dwg`/`.dxf` drawings and reconciles them against `.xlsx` tables.

## Limitations

| Symptom | Cause | Fix |
|---|---|---|
| Extracted text is empty | Password-protected PDF | `qpdf --decrypt in.pdf out.pdf`, then upload `out.pdf` |
| Uploads are slow and CPU is high | Extraction engine set to *default* in the Admin Panel | Set **Content Extraction Engine** to **Tika** |
| Scanned pages come back empty | Tika not running, or a very low-resolution scan | `docker logs tika`; rescan at 300 dpi |
| Answers miss content in a large library | Retrieval mode with a low Top K | Raise Top K, enable hybrid search, or use full-context mode |

More fixes in [Troubleshooting](troubleshooting.md).
