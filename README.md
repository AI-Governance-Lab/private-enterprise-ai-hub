[English](README.md) | [Română](README.ro.md) | [Français](README.fr.md)

# Private Enterprise AI Hub

**A self-hosted, multi-user AI platform: one chat UI, two LiteLLM gateways, five model providers, and the data stays on your own server.**

[![License](https://img.shields.io/badge/License-Apache_2.0-22C55E?style=flat-square)](LICENSE)
[![Open WebUI](https://img.shields.io/badge/Open_WebUI-v0.13.0-111827?style=flat-square)](https://github.com/open-webui/open-webui)
[![LiteLLM](https://img.shields.io/badge/LiteLLM-gateway-4A90E2?style=flat-square)](https://github.com/BerriAI/litellm)
[![Podman](https://img.shields.io/badge/Podman-containers-892CA0?style=flat-square&logo=podman&logoColor=white)](https://podman.io)
[![Python](https://img.shields.io/badge/Python-FastAPI-3776AB?style=flat-square&logo=python&logoColor=white)](cad-service/app.py)
[![Google Cloud](https://img.shields.io/badge/Vertex_AI-Gemini_%7C_GLM--5.2-4285F4?style=flat-square&logo=googlecloud&logoColor=white)](litellm_config.yaml)
[![AWS](https://img.shields.io/badge/Amazon_Bedrock-Nova_%7C_Qwen3-FF9900?style=flat-square&logo=amazonwebservices&logoColor=white)](litellm_config.yaml)

The hub puts [Open WebUI](https://github.com/open-webui/open-webui) in front of a [LiteLLM](https://github.com/BerriAI/litellm) gateway that routes to **Google Vertex AI, Amazon Bedrock, Mistral, NVIDIA NIM, and OpenRouter**. Around that core it adds custom Python components: LiteLLM providers for Gemini image and video generation, a FastAPI microservice for AutoCAD drawings, and Open WebUI tools that tie them into chat. Chats, files, and generated media live in SQLite on local RAID-1 storage; cloud providers are used only for stateless inference.

It runs in daily use on a CentOS Stream 9 server with Podman and systemd, and is deployed with a single idempotent script.

---

## Highlights

- **One UI, ~40 models.** Gemini 3.x and 4, GLM-5.2 (1M context), Amazon Nova and Qwen3 Coder, Codestral, Nemotron, DeepSeek, and free OpenRouter models, with retries and fallback chains. → [`litellm_config.yaml`](litellm_config.yaml)
- **Two gateways, two jobs.** `:4000` serves the chat UI, with Google Search grounding; `:4001` serves IDE coding agents (Cline, Roo Code, Aider) with native tool calling. Redeploying one never interrupts the other. → [`litellm-agents/`](litellm-agents/README.md)
- **Image and video studio.** Custom LiteLLM providers expose Gemini image models and the Gemini Omni Interactions API (video with soundtrack) as ordinary chat models. Results are saved into Open WebUI's file store with per-user ownership.
- **Documents and OCR.** Apache Tika extracts text from PDFs, Office files, and scanned pages; models get the full document, or retrieved chunks via `text-embedding-004`. → [docs](docs/documents-and-rag.md)
- **Domain tools.** AutoCAD `.dwg`/`.dxf` area extraction and reconciliation against Excel ([CAD service](CAD_README.md)), plus PDF/Word/PowerPoint generation from chat.
- **Deploys with guardrails.** Schema-version check before upgrades, automatic backups to two disks before every deploy, config self-healing, and systemd units that wait for the RAID mount. → [operations](docs/operations.md)
- **Multi-user isolation, including the extensions.** Custom handlers identify the user from a server-set header and only read files that user owns. → [security](docs/security.md)

## Architecture

```mermaid
graph TD
    subgraph Clients["LAN clients"]
        Browser["Browsers<br/>chat, documents, CAD, media"]
        IDE["IDEs<br/>Cline, Roo Code, Aider"]
    end

    subgraph Host["Linux server: Podman, systemd, network private-ai-net"]
        WebUI["Open WebUI :8080<br/>RBAC, chats, tools"]
        GW["LiteLLM :4000<br/>chat, embeddings, media"]
        Handlers["Custom providers<br/>gemini_image, gemini_interactions"]
        Agents["litellm-agents :4001<br/>coding agents"]
        Tika["Apache Tika<br/>OCR and extraction"]
        CAD["cad-service<br/>FastAPI, internal only"]
        Data[("RAID-1<br/>webui.db, uploads")]
    end

    subgraph Cloud["Model providers (stateless inference)"]
        Vertex["Vertex AI<br/>Gemini, GLM-5.2, embeddings"]
        Bedrock["Amazon Bedrock<br/>Nova, Qwen3 Coder"]
        Others["Mistral, NVIDIA NIM,<br/>OpenRouter"]
    end

    Browser --> WebUI
    IDE --> Agents
    WebUI --> Tika
    WebUI -->|tool calls| CAD
    WebUI -->|OpenAI API + user header| GW
    WebUI --- Data
    GW --> Handlers
    Handlers -->|save generated media| Data
    GW --> Vertex
    GW --> Bedrock
    GW --> Others
    Agents --> Vertex
    Agents --> Bedrock
    Agents --> Others
```

### How the media studio works

Open WebUI only speaks the OpenAI chat API, while Gemini's video model uses the newer Interactions API. A custom LiteLLM provider ([`litellm_omni_handler.py`](litellm_omni_handler.py)) translates between them:

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant W as Open WebUI + Video Studio tool
    participant L as LiteLLM custom provider
    participant G as Gemini Omni (Interactions API)
    participant D as webui.db + uploads
    U->>W: "Make a 10s clip of this photo, with calm piano music"
    W->>L: chat/completions + attached photo + X-OpenWebUI-User-Id
    L->>D: Load referenced files (owner or admin only)
    L->>G: Interactions request (text + image input)
    G-->>L: steps: thought, model_output video/mp4
    L->>D: Save MP4, register it under the requesting user
    L-->>W: Markdown with an inline video player
    W-->>U: Playable video, listed in the user's Studio Gallery
```

The image handler ([`litellm_image_handler.py`](litellm_image_handler.py)) does the same for Gemini's `generateContent` image output.

## Engineering decisions

| Problem | Decision |
|---|---|
| Redeploying the chat stack killed long-running IDE agent sessions, and Gemini's search grounding clashed with agents' own tool schemas | Split into two LiteLLM gateways with separate configs, containers, and systemd units |
| Open WebUI can't call the Gemini Interactions API or receive generated media | Custom LiteLLM providers that translate the request, save outputs into Open WebUI's file store, and return inline Markdown |
| Custom code that touches the shared file store could leak files between users | Identity comes from the server-set `X-OpenWebUI-User-Id` header, not editable request fields; file reads are restricted to the owner or an admin |
| An older Open WebUI image crash-loops on a database migrated by a newer one | `run.sh` reads the Alembic revision and refuses to deploy an image that doesn't know it, before touching any container |
| RAID mirrors deletions instantly, so it is not a backup | Every deploy first takes a consistent SQLite backup plus hard-linked uploads, and copies both to a second disk |
| Open WebUI's persisted admin config silently overrides environment variables, so a restored database showed "No models available" | `run.sh` re-syncs the stored LiteLLM URL and key on every deploy |
| Local embedding and OCR models saturated the CPU during uploads | Extraction in a dedicated Tika container and cloud embeddings via LiteLLM; documents are sent whole by default, since current context windows fit them |

## Tech stack

| Layer | Technology |
|---|---|
| UI and RBAC | Open WebUI v0.13.0 (SvelteKit + FastAPI), SQLite |
| Gateways | LiteLLM proxy (two instances), custom `CustomLLM` providers in Python |
| Models | Vertex AI (Gemini 3.1 Pro, 3.8 Flash, Gemini 4, Nano Banana, Omni, GLM-5.2, text-embedding-004), Amazon Bedrock (Nova, Qwen3 Coder 480B, Titan), Mistral (Codestral, Ministral), NVIDIA NIM (Nemotron, DeepSeek), OpenRouter |
| Services | Apache Tika; `cad-service` (FastAPI, libredwg, ezdxf, shapely, openpyxl) |
| Open WebUI tools | CAD tools, Gemini Image Studio, Video & Music Studio, PDF/Word/PowerPoint export |
| Platform | CentOS Stream 9, Podman (Docker CLI compatible), systemd, firewalld/Netavark, mdadm RAID-1 on XFS |

## Quick start

```bash
git clone https://github.com/AI-Governance-Lab/private-enterprise-ai-hub.git
cd private-enterprise-ai-hub

cp /path/to/service-account-key.json credentials.json   # Vertex AI User role
cp .env.example .env && $EDITOR .env                    # project ID, optional keys, storage path
./run.sh                                                # open http://<server>:8080
```

The first account becomes the admin. Secrets left as placeholders are generated on first run. For the coding-agents gateway, systemd autostart, upgrades, and restores, see the [operations guide](docs/operations.md).

## Repository layout

```text
.
├── run.sh                     # Idempotent deploy: guards, backups, containers, tool import
├── litellm_config.yaml        # Model routes, grounding, retries and fallbacks (gateway :4000)
├── litellm_image_handler.py   # Custom provider: Gemini image generation
├── litellm_omni_handler.py    # Custom provider: Gemini Omni video (Interactions API)
├── openwebui-tools/           # Tools auto-imported into Open WebUI
│   ├── cad_tool.py
│   ├── gemini_image_studio_tool.py
│   ├── video_studio_tool.py
│   └── pdf_export_tool.py
├── cad-service/               # FastAPI microservice for DWG/DXF ⇄ XLSX (+ samples)
├── litellm-agents/            # Second gateway (:4001) for IDE coding agents
├── docs/                      # Operations, security, documents/RAG, troubleshooting
├── translate_docs.py          # EN → RO/FR documentation translator (via LiteLLM)
└── .env.example               # All configuration knobs
```

## Documentation

| Guide | Contents |
|---|---|
| [Operations](docs/operations.md) | What `run.sh` does, configuration, deploy, upgrade, backups, restore, systemd |
| [Security](docs/security.md) | Trust boundaries, data flows, multi-user isolation, network exposure, limitations |
| [Documents and RAG](docs/documents-and-rag.md) | Tika pipeline, full-context vs. retrieval mode, tuning |
| [Troubleshooting](docs/troubleshooting.md) | Known failure modes and fixes |
| [Model guide](litellm.md) | Model catalog and IDE configuration |
| [Coding-agents gateway](litellm-agents/README.md) · [GLM-5.2](litellm-agents/glm5.2.md) | Gateway `:4001` setup for Cline, Roo Code, Aider |
| [CAD service](CAD_README.md) | DWG/DXF area extraction and Excel reconciliation |

## Skills demonstrated

| Area | Where to look |
|---|---|
| LLM gateway design and multi-provider routing | [`litellm_config.yaml`](litellm_config.yaml), [`litellm-agents/`](litellm-agents/README.md) |
| Extending third-party platforms with custom providers and tools | [`litellm_omni_handler.py`](litellm_omni_handler.py), [`openwebui-tools/`](openwebui-tools) |
| Application security in multi-tenant extensions | [docs/security.md](docs/security.md) |
| Python microservices and geometry processing | [`cad-service/app.py`](cad-service/app.py) |
| Linux operations: containers, systemd, RAID, firewall | [`run.sh`](run.sh), [docs/operations.md](docs/operations.md) |
| Safe deploys, backups, and learning from incidents | [`run.sh`](run.sh) pre-deploy block, [docs/troubleshooting.md](docs/troubleshooting.md) |

## Roadmap

- TLS reverse proxy and SSO (OIDC) in front of Open WebUI
- PostgreSQL instead of SQLite for concurrency and high availability
- Image digests pinned instead of rolling `main-latest` / `latest` tags
- Encrypted off-site backups (restic) alongside the second-disk copy

## Part of AI Governance Lab

These gateways also serve the other projects in the portfolio:

- [**quantum-biomed-research-engine**](https://github.com/AI-Governance-Lab/quantum-biomed-research-engine): pharmaceutical R&D workflows with PHI de-identification, multi-judge LLM consensus, and an audit ledger (K3s).
- [**governed-quantum-agents**](https://github.com/AI-Governance-Lab/governed-quantum-agents): natural-language quantum algorithm discovery (Cirq, Qiskit) with LLM-as-judge governance (K3s).
- [**nvidia-nim-enterprise-patterns**](https://github.com/AI-Governance-Lab/nvidia-nim-enterprise-patterns): ephemeral GCP Spot GPU deployments of NVIDIA NIM and TensorRT-LLM with Terraform and K3s.

## Author

**Marian Ropota**, Author · [LinkedIn](https://www.linkedin.com/in/marian-rop) · [Credly](https://www.credly.com/users/marian-ropota/badges/credly) · Part of [AI Governance Lab](https://github.com/AI-Governance-Lab), a personal engineering portfolio.

Licensed under [Apache 2.0](LICENSE).

*Personal open-source projects. Views and code are my own and don't represent any employer.*
