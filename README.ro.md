[English](README.md) | [Română](README.ro.md) | [Français](README.fr.md)

# Private Enterprise AI Hub

**O platformă AI multi-utilizator, găzduită local: o singură interfață de chat, două gateway-uri LiteLLM, cinci furnizori de modele, iar datele rămân pe serverul tău.**

[![License](https://img.shields.io/badge/License-Apache_2.0-22C55E?style=flat-square)](LICENSE)
[![Open WebUI](https://img.shields.io/badge/Open_WebUI-v0.13.0-111827?style=flat-square)](https://github.com/open-webui/open-webui)
[![LiteLLM](https://img.shields.io/badge/LiteLLM-gateway-4A90E2?style=flat-square)](https://github.com/BerriAI/litellm)
[![Podman](https://img.shields.io/badge/Podman-containers-892CA0?style=flat-square&logo=podman&logoColor=white)](https://podman.io)
[![Python](https://img.shields.io/badge/Python-FastAPI-3776AB?style=flat-square&logo=python&logoColor=white)](cad-service/app.py)
[![Google Cloud](https://img.shields.io/badge/Vertex_AI-Gemini_%7C_GLM--5.2-4285F4?style=flat-square&logo=googlecloud&logoColor=white)](litellm_config.yaml)
[![AWS](https://img.shields.io/badge/Amazon_Bedrock-Nova_%7C_Qwen3-FF9900?style=flat-square&logo=amazonwebservices&logoColor=white)](litellm_config.yaml)

Hub-ul pune [Open WebUI](https://github.com/open-webui/open-webui) în fața unui gateway [LiteLLM](https://github.com/BerriAI/litellm) care rutează către **Google Vertex AI, Amazon Bedrock, Mistral, NVIDIA NIM și OpenRouter**. În jurul acestui nucleu adaugă componente Python proprii: provideri LiteLLM pentru generare de imagini și video cu Gemini, un microserviciu FastAPI pentru desene AutoCAD și tool-uri Open WebUI care le integrează în chat. Conversațiile, fișierele și conținutul generat stau în SQLite, pe stocare locală RAID-1; furnizorii cloud sunt folosiți doar pentru inferență, fără stare.

Rulează zilnic pe un server CentOS Stream 9 cu Podman și systemd și se instalează cu un singur script idempotent.

---

## Pe scurt

- **O interfață, ~40 de modele.** Gemini 3.x și 4, GLM-5.2 (context de 1M), Amazon Nova și Qwen3 Coder, Codestral, Nemotron, DeepSeek și modele OpenRouter gratuite, cu reîncercări și lanțuri de fallback. → [`litellm_config.yaml`](litellm_config.yaml)
- **Două gateway-uri, două roluri.** `:4000` deservește interfața de chat, cu Google Search grounding; `:4001` deservește agenții de cod din IDE (Cline, Roo Code, Aider), cu tool calling nativ. Redeploy-ul unuia nu îl întrerupe niciodată pe celălalt. → [`litellm-agents/`](litellm-agents/README.md)
- **Studio de imagini și video.** Provideri LiteLLM proprii expun modelele de imagine Gemini și API-ul Interactions al Gemini Omni (video cu coloană sonoră) ca modele obișnuite de chat. Rezultatele sunt salvate în stocarea de fișiere Open WebUI, fiecare cu proprietarul lui.
- **Documente și OCR.** Apache Tika extrage textul din PDF-uri, fișiere Office și pagini scanate; modelele primesc documentul întreg sau fragmentele relevante găsite cu `text-embedding-004`. → [docs](docs/documents-and-rag.md)
- **Tool-uri de domeniu.** Extragerea suprafețelor din desene AutoCAD `.dwg`/`.dxf` și reconcilierea cu Excel ([serviciul CAD](CAD_README.ro.md)), plus generare de PDF, Word și PowerPoint direct din chat.
- **Deploy cu protecții.** Verificarea versiunii schemei înainte de upgrade, backup automat pe două discuri înaintea fiecărui deploy, auto-corectarea configurației și unități systemd care așteaptă montarea RAID. → [operare](docs/operations.md)
- **Izolare între utilizatori, inclusiv în extensii.** Handler-ele proprii identifică utilizatorul după un header setat de server și citesc doar fișierele care îi aparțin. → [securitate](docs/security.md)

## Arhitectură

```mermaid
graph TD
    subgraph Clients["Clienți din LAN"]
        Browser["Browsere<br/>chat, documente, CAD, media"]
        IDE["IDE-uri<br/>Cline, Roo Code, Aider"]
    end

    subgraph Host["Server Linux: Podman, systemd, rețeaua private-ai-net"]
        WebUI["Open WebUI :8080<br/>RBAC, conversații, tool-uri"]
        GW["LiteLLM :4000<br/>chat, embeddings, media"]
        Handlers["Provideri proprii<br/>gemini_image, gemini_interactions"]
        Agents["litellm-agents :4001<br/>agenți de cod"]
        Tika["Apache Tika<br/>OCR și extragere"]
        CAD["cad-service<br/>FastAPI, doar intern"]
        Data[("RAID-1<br/>webui.db, uploads")]
    end

    subgraph Cloud["Furnizori de modele (inferență fără stare)"]
        Vertex["Vertex AI<br/>Gemini, GLM-5.2, embeddings"]
        Bedrock["Amazon Bedrock<br/>Nova, Qwen3 Coder"]
        Others["Mistral, NVIDIA NIM,<br/>OpenRouter"]
    end

    Browser --> WebUI
    IDE --> Agents
    WebUI --> Tika
    WebUI -->|apeluri de tool-uri| CAD
    WebUI -->|API OpenAI + header utilizator| GW
    WebUI --- Data
    GW --> Handlers
    Handlers -->|salvează media generată| Data
    GW --> Vertex
    GW --> Bedrock
    GW --> Others
    Agents --> Vertex
    Agents --> Bedrock
    Agents --> Others
```

### Cum funcționează studioul media

Open WebUI vorbește doar API-ul de chat OpenAI, pe când modelul video Gemini folosește noul API Interactions. Un provider LiteLLM propriu ([`litellm_omni_handler.py`](litellm_omni_handler.py)) face traducerea:

```mermaid
sequenceDiagram
    autonumber
    participant U as Utilizator
    participant W as Open WebUI + tool-ul Video Studio
    participant L as Provider LiteLLM propriu
    participant G as Gemini Omni (API Interactions)
    participant D as webui.db + uploads
    U->>W: "Fă un clip de 10 s din poza asta, cu pian liniștit"
    W->>L: chat/completions + poza atașată + X-OpenWebUI-User-Id
    L->>D: Încarcă fișierele referite (doar proprietar sau admin)
    L->>G: Cerere Interactions (text + imagine)
    G-->>L: steps: thought, model_output video/mp4
    L->>D: Salvează MP4-ul pe numele utilizatorului care a cerut
    L-->>W: Markdown cu player video integrat
    W-->>U: Video redabil, listat în Studio Gallery
```

Handler-ul de imagini ([`litellm_image_handler.py`](litellm_image_handler.py)) face același lucru pentru imaginile generate prin `generateContent`.

## Decizii de inginerie

| Problemă | Decizie |
|---|---|
| Redeploy-ul chat-ului întrerupea sesiunile lungi ale agenților de cod, iar Google Search grounding din Gemini intra în conflict cu schemele de tool-uri ale agenților | Două gateway-uri LiteLLM, cu configurații, containere și unități systemd separate |
| Open WebUI nu poate apela API-ul Interactions Gemini și nu poate primi media generată | Provideri LiteLLM proprii care traduc cererea, salvează rezultatele în stocarea de fișiere Open WebUI și returnează Markdown integrat |
| Codul propriu care accesează stocarea comună de fișiere putea expune fișierele unui utilizator altuia | Identitatea vine din header-ul `X-OpenWebUI-User-Id` setat de server, nu din câmpuri editabile ale cererii; un fișier poate fi citit doar de proprietar sau de un admin |
| O imagine Open WebUI mai veche intră în crash-loop pe o bază migrată de o versiune mai nouă | `run.sh` citește revizia Alembic și refuză să instaleze o imagine care nu o cunoaște, înainte să atingă vreun container |
| RAID-ul replică instantaneu și ștergerile, deci nu e backup | Fiecare deploy face întâi un backup SQLite consistent plus o copie a fișierelor prin hard link-uri, apoi le copiază pe un al doilea disc |
| Configurația de admin salvată de Open WebUI suprascrie tacit variabilele de mediu, așa că o bază restaurată afișa „No models available” | `run.sh` resincronizează URL-ul și cheia LiteLLM salvate la fiecare deploy |
| Modelele locale de embedding și OCR blocau procesorul la încărcarea fișierelor | Extragere într-un container Tika dedicat și embeddings din cloud prin LiteLLM; implicit documentele sunt trimise întregi, fiindcă ferestrele de context actuale le cuprind |

## Stack tehnic

| Nivel | Tehnologie |
|---|---|
| Interfață și RBAC | Open WebUI v0.13.0 (SvelteKit + FastAPI), SQLite |
| Gateway-uri | Proxy LiteLLM (două instanțe), provideri `CustomLLM` proprii în Python |
| Modele | Vertex AI (Gemini 3.1 Pro, 3.8 Flash, Gemini 4, Nano Banana, Omni, GLM-5.2, text-embedding-004), Amazon Bedrock (Nova, Qwen3 Coder 480B, Titan), Mistral (Codestral, Ministral), NVIDIA NIM (Nemotron, DeepSeek), OpenRouter |
| Servicii | Apache Tika; `cad-service` (FastAPI, libredwg, ezdxf, shapely, openpyxl) |
| Tool-uri Open WebUI | Tool-uri CAD, Gemini Image Studio, studio video și muzică, export PDF/Word/PowerPoint |
| Platformă | CentOS Stream 9, Podman (compatibil cu CLI-ul Docker), systemd, firewalld/Netavark, RAID-1 mdadm pe XFS |

## Pornire rapidă

```bash
git clone https://github.com/AI-Governance-Lab/private-enterprise-ai-hub.git
cd private-enterprise-ai-hub

cp /path/to/service-account-key.json credentials.json   # Vertex AI User role
cp .env.example .env && $EDITOR .env                    # project ID, optional keys, storage path
./run.sh                                                # open http://<server>:8080
```

Primul cont creat devine admin. Secretele lăsate cu valori de exemplu sunt generate la prima rulare. Pentru gateway-ul agenților de cod, pornirea automată cu systemd, upgrade-uri și restaurări, vezi [ghidul de operare](docs/operations.md) (în engleză).

## Structura repository-ului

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

## Documentație

Ghidurile din `docs/` sunt în engleză.

| Ghid | Conținut |
|---|---|
| [Operare](docs/operations.md) | Ce face `run.sh`, configurare, deploy, upgrade, backup, restaurare, systemd |
| [Securitate](docs/security.md) | Granițe de încredere, fluxuri de date, izolarea utilizatorilor, expunere în rețea, limitări |
| [Documente și RAG](docs/documents-and-rag.md) | Fluxul Tika, mod context complet sau căutare, reglaje |
| [Depanare](docs/troubleshooting.md) | Probleme cunoscute și soluții |
| [Ghidul modelelor](litellm.ro.md) | Catalogul modelelor și configurarea IDE-urilor |
| [Gateway-ul agenților de cod](litellm-agents/README.md) · [GLM-5.2](litellm-agents/glm5.2.md) | Configurarea `:4001` pentru Cline, Roo Code, Aider |
| [Serviciul CAD](CAD_README.ro.md) | Extragerea suprafețelor DWG/DXF și reconcilierea cu Excel |

## Competențe demonstrate

| Domeniu | Unde găsești |
|---|---|
| Proiectarea gateway-urilor LLM și rutare multi-furnizor | [`litellm_config.yaml`](litellm_config.yaml), [`litellm-agents/`](litellm-agents/README.md) |
| Extinderea platformelor terțe cu provideri și tool-uri proprii | [`litellm_omni_handler.py`](litellm_omni_handler.py), [`openwebui-tools/`](openwebui-tools) |
| Securitate aplicativă în extensii multi-utilizator | [docs/security.md](docs/security.md) |
| Microservicii Python și procesare geometrică | [`cad-service/app.py`](cad-service/app.py) |
| Operare Linux: containere, systemd, RAID, firewall | [`run.sh`](run.sh), [docs/operations.md](docs/operations.md) |
| Deploy-uri sigure, backup și lecții din incidente | Blocul de pre-deploy din [`run.sh`](run.sh), [docs/troubleshooting.md](docs/troubleshooting.md) |

## Planuri

- Reverse proxy cu TLS și SSO (OIDC) în fața Open WebUI
- PostgreSQL în loc de SQLite, pentru concurență și disponibilitate ridicată
- Imagini fixate prin digest în loc de tag-urile mobile `main-latest` / `latest`
- Backup off-site criptat (restic), pe lângă copia de pe al doilea disc

## Parte din AI Governance Lab

Aceste gateway-uri deservesc și celelalte proiecte din portofoliu:

- [**quantum-biomed-research-engine**](https://github.com/AI-Governance-Lab/quantum-biomed-research-engine): fluxuri de cercetare farmaceutică cu de-identificarea datelor medicale, consens între mai mulți judecători LLM și registru de audit (K3s).
- [**governed-quantum-agents**](https://github.com/AI-Governance-Lab/governed-quantum-agents): descoperirea algoritmilor cuantici în limbaj natural (Cirq, Qiskit), cu guvernanță prin LLM-judecător (K3s).
- [**nvidia-nim-enterprise-patterns**](https://github.com/AI-Governance-Lab/nvidia-nim-enterprise-patterns): deploy-uri efemere NVIDIA NIM și TensorRT-LLM pe GPU-uri GCP Spot, cu Terraform și K3s.

## Autor

**Marian Ropota**, autor · [LinkedIn](https://www.linkedin.com/in/marian-rop) · [Credly](https://www.credly.com/users/marian-ropota/badges/credly) · Parte din [AI Governance Lab](https://github.com/AI-Governance-Lab), un portofoliu personal de inginerie.

Licențiat sub [Apache 2.0](LICENSE).

*Proiecte open source personale. Opiniile și codul îmi aparțin și nu reprezintă niciun angajator.*
