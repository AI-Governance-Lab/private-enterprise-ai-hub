[English](README.md) | [Română](README.ro.md) | [Français](README.fr.md)

# Private Enterprise AI Hub

**Une plateforme d'IA multi-utilisateurs auto-hébergée : une interface de chat, deux passerelles LiteLLM, cinq fournisseurs de modèles, et des données qui restent sur votre propre serveur.**

[![License](https://img.shields.io/badge/License-Apache_2.0-22C55E?style=flat-square)](LICENSE)
[![Open WebUI](https://img.shields.io/badge/Open_WebUI-v0.13.0-111827?style=flat-square)](https://github.com/open-webui/open-webui)
[![LiteLLM](https://img.shields.io/badge/LiteLLM-gateway-4A90E2?style=flat-square)](https://github.com/BerriAI/litellm)
[![Podman](https://img.shields.io/badge/Podman-containers-892CA0?style=flat-square&logo=podman&logoColor=white)](https://podman.io)
[![Python](https://img.shields.io/badge/Python-FastAPI-3776AB?style=flat-square&logo=python&logoColor=white)](cad-service/app.py)
[![Google Cloud](https://img.shields.io/badge/Vertex_AI-Gemini_%7C_GLM--5.2-4285F4?style=flat-square&logo=googlecloud&logoColor=white)](litellm_config.yaml)
[![AWS](https://img.shields.io/badge/Amazon_Bedrock-Nova_%7C_Qwen3-FF9900?style=flat-square&logo=amazonwebservices&logoColor=white)](litellm_config.yaml)

Le hub place [Open WebUI](https://github.com/open-webui/open-webui) devant une passerelle [LiteLLM](https://github.com/BerriAI/litellm) qui route vers **Google Vertex AI, Amazon Bedrock, Mistral, NVIDIA NIM et OpenRouter**. Autour de ce cœur, il ajoute des composants Python sur mesure : des fournisseurs LiteLLM pour la génération d'images et de vidéos Gemini, un microservice FastAPI pour les plans AutoCAD, et des outils Open WebUI qui les intègrent au chat. Les conversations, fichiers et médias générés sont stockés dans SQLite sur un stockage RAID-1 local ; les fournisseurs cloud ne servent qu'à l'inférence, sans état.

Il est utilisé au quotidien sur un serveur CentOS Stream 9 avec Podman et systemd, et se déploie avec un seul script idempotent.

---

## Points forts

- **Une interface, ~40 modèles.** Gemini 3.x et 4, GLM-5.2 (contexte de 1M), Amazon Nova et Qwen3 Coder, Codestral, Nemotron, DeepSeek et des modèles OpenRouter gratuits, avec nouvelles tentatives et chaînes de repli. → [`litellm_config.yaml`](litellm_config.yaml)
- **Deux passerelles, deux rôles.** `:4000` sert l'interface de chat, avec l'ancrage Google Search ; `:4001` sert les agents de code des IDE (Cline, Roo Code, Aider) avec l'appel d'outils natif. Redéployer l'une n'interrompt jamais l'autre. → [`litellm-agents/`](litellm-agents/README.md)
- **Studio d'images et de vidéos.** Des fournisseurs LiteLLM sur mesure exposent les modèles d'images Gemini et l'API Interactions de Gemini Omni (vidéo avec bande sonore) comme de simples modèles de chat. Les résultats sont enregistrés dans le stockage de fichiers d'Open WebUI, avec un propriétaire par utilisateur.
- **Documents et OCR.** Apache Tika extrait le texte des PDF, des fichiers Office et des pages numérisées ; les modèles reçoivent le document entier, ou des extraits retrouvés via `text-embedding-004`. → [docs](docs/documents-and-rag.md)
- **Outils métier.** Extraction de surfaces depuis des plans AutoCAD `.dwg`/`.dxf` et rapprochement avec Excel ([service CAD](CAD_README.fr.md)), plus génération de PDF, Word et PowerPoint depuis le chat.
- **Déploiements avec garde-fous.** Vérification de la version du schéma avant une mise à jour, sauvegardes automatiques sur deux disques avant chaque déploiement, autocorrection de la configuration, et unités systemd qui attendent le montage RAID. → [exploitation](docs/operations.md)
- **Isolation multi-utilisateurs, extensions comprises.** Les handlers sur mesure identifient l'utilisateur grâce à un en-tête défini côté serveur et ne lisent que les fichiers qui lui appartiennent. → [sécurité](docs/security.md)

## Architecture

```mermaid
graph TD
    subgraph Clients["Clients du LAN"]
        Browser["Navigateurs<br/>chat, documents, CAD, médias"]
        IDE["IDE<br/>Cline, Roo Code, Aider"]
    end

    subgraph Host["Serveur Linux : Podman, systemd, réseau private-ai-net"]
        WebUI["Open WebUI :8080<br/>RBAC, conversations, outils"]
        GW["LiteLLM :4000<br/>chat, embeddings, médias"]
        Handlers["Fournisseurs sur mesure<br/>gemini_image, gemini_interactions"]
        Agents["litellm-agents :4001<br/>agents de code"]
        Tika["Apache Tika<br/>OCR et extraction"]
        CAD["cad-service<br/>FastAPI, interne uniquement"]
        Data[("RAID-1<br/>webui.db, uploads")]
    end

    subgraph Cloud["Fournisseurs de modèles (inférence sans état)"]
        Vertex["Vertex AI<br/>Gemini, GLM-5.2, embeddings"]
        Bedrock["Amazon Bedrock<br/>Nova, Qwen3 Coder"]
        Others["Mistral, NVIDIA NIM,<br/>OpenRouter"]
    end

    Browser --> WebUI
    IDE --> Agents
    WebUI --> Tika
    WebUI -->|appels d'outils| CAD
    WebUI -->|API OpenAI + en-tête utilisateur| GW
    WebUI --- Data
    GW --> Handlers
    Handlers -->|enregistre les médias générés| Data
    GW --> Vertex
    GW --> Bedrock
    GW --> Others
    Agents --> Vertex
    Agents --> Bedrock
    Agents --> Others
```

### Fonctionnement du studio média

Open WebUI ne parle que l'API de chat OpenAI, alors que le modèle vidéo de Gemini utilise la nouvelle API Interactions. Un fournisseur LiteLLM sur mesure ([`litellm_omni_handler.py`](litellm_omni_handler.py)) fait la traduction :

```mermaid
sequenceDiagram
    autonumber
    participant U as Utilisateur
    participant W as Open WebUI + outil Video Studio
    participant L as Fournisseur LiteLLM sur mesure
    participant G as Gemini Omni (API Interactions)
    participant D as webui.db + uploads
    U->>W: "Fais un clip de 10 s à partir de cette photo, avec un piano calme"
    W->>L: chat/completions + photo jointe + X-OpenWebUI-User-Id
    L->>D: Charge les fichiers référencés (propriétaire ou admin uniquement)
    L->>G: Requête Interactions (texte + image)
    G-->>L: steps : thought, model_output video/mp4
    L->>D: Enregistre le MP4 au nom de l'utilisateur demandeur
    L-->>W: Markdown avec un lecteur vidéo intégré
    W-->>U: Vidéo lisible, visible dans sa Studio Gallery
```

Le handler d'images ([`litellm_image_handler.py`](litellm_image_handler.py)) fait de même pour la sortie image de `generateContent` de Gemini.

## Choix d'ingénierie

| Problème | Décision |
|---|---|
| Redéployer le chat coupait les longues sessions des agents de code, et l'ancrage Google Search de Gemini entrait en conflit avec les schémas d'outils des agents | Deux passerelles LiteLLM, avec configurations, conteneurs et unités systemd séparés |
| Open WebUI ne sait ni appeler l'API Interactions de Gemini ni recevoir des médias générés | Des fournisseurs LiteLLM sur mesure qui traduisent la requête, enregistrent les résultats dans le stockage de fichiers d'Open WebUI et renvoient du Markdown intégré |
| Du code sur mesure qui accède au stockage de fichiers partagé pouvait exposer les fichiers d'un utilisateur à un autre | L'identité vient de l'en-tête `X-OpenWebUI-User-Id` défini par le serveur, pas des champs modifiables de la requête ; la lecture d'un fichier est réservée à son propriétaire ou à un admin |
| Une image Open WebUI plus ancienne plante en boucle sur une base migrée par une version plus récente | `run.sh` lit la révision Alembic et refuse de déployer une image qui ne la connaît pas, avant de toucher au moindre conteneur |
| Le RAID réplique instantanément les suppressions : ce n'est pas une sauvegarde | Chaque déploiement commence par une sauvegarde SQLite cohérente et une copie des uploads par liens physiques, puis copie le tout sur un second disque |
| La configuration admin enregistrée par Open WebUI remplace silencieusement les variables d'environnement, si bien qu'une base restaurée affichait « No models available » | `run.sh` resynchronise l'URL et la clé LiteLLM enregistrées à chaque déploiement |
| Les modèles locaux d'embedding et d'OCR saturaient le processeur pendant les envois | Extraction dans un conteneur Tika dédié et embeddings cloud via LiteLLM ; les documents sont envoyés en entier par défaut, puisque les fenêtres de contexte actuelles les contiennent |

## Stack technique

| Couche | Technologie |
|---|---|
| Interface et RBAC | Open WebUI v0.13.0 (SvelteKit + FastAPI), SQLite |
| Passerelles | Proxy LiteLLM (deux instances), fournisseurs `CustomLLM` sur mesure en Python |
| Modèles | Vertex AI (Gemini 3.1 Pro, 3.8 Flash, Gemini 4, Nano Banana, Omni, GLM-5.2, text-embedding-004), Amazon Bedrock (Nova, Qwen3 Coder 480B, Titan), Mistral (Codestral, Ministral), NVIDIA NIM (Nemotron, DeepSeek), OpenRouter |
| Services | Apache Tika ; `cad-service` (FastAPI, libredwg, ezdxf, shapely, openpyxl) |
| Outils Open WebUI | Outils CAD, Gemini Image Studio, studio vidéo et musique, export PDF/Word/PowerPoint |
| Plateforme | CentOS Stream 9, Podman (compatible CLI Docker), systemd, firewalld/Netavark, RAID-1 mdadm sur XFS |

## Démarrage rapide

```bash
git clone https://github.com/AI-Governance-Lab/private-enterprise-ai-hub.git
cd private-enterprise-ai-hub

cp /path/to/service-account-key.json credentials.json   # Vertex AI User role
cp .env.example .env && $EDITOR .env                    # project ID, optional keys, storage path
./run.sh                                                # open http://<server>:8080
```

Le premier compte créé devient administrateur. Les secrets laissés en valeur d'exemple sont générés au premier lancement. Pour la passerelle des agents de code, le démarrage automatique systemd, les mises à jour et les restaurations, voir le [guide d'exploitation](docs/operations.md) (en anglais).

## Organisation du dépôt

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

Les guides de `docs/` sont en anglais.

| Guide | Contenu |
|---|---|
| [Exploitation](docs/operations.md) | Ce que fait `run.sh`, configuration, déploiement, mise à jour, sauvegardes, restauration, systemd |
| [Sécurité](docs/security.md) | Frontières de confiance, flux de données, isolation des utilisateurs, exposition réseau, limites |
| [Documents et RAG](docs/documents-and-rag.md) | Chaîne Tika, mode contexte complet ou recherche, réglages |
| [Dépannage](docs/troubleshooting.md) | Pannes connues et solutions |
| [Guide des modèles](litellm.fr.md) | Catalogue des modèles et configuration des IDE |
| [Passerelle des agents de code](litellm-agents/README.md) · [GLM-5.2](litellm-agents/glm5.2.md) | Configuration de `:4001` pour Cline, Roo Code, Aider |
| [Service CAD](CAD_README.fr.md) | Extraction de surfaces DWG/DXF et rapprochement Excel |

## Compétences démontrées

| Domaine | Où regarder |
|---|---|
| Conception de passerelles LLM et routage multi-fournisseurs | [`litellm_config.yaml`](litellm_config.yaml), [`litellm-agents/`](litellm-agents/README.md) |
| Extension de plateformes tierces avec des fournisseurs et outils sur mesure | [`litellm_omni_handler.py`](litellm_omni_handler.py), [`openwebui-tools/`](openwebui-tools) |
| Sécurité applicative dans des extensions multi-utilisateurs | [docs/security.md](docs/security.md) |
| Microservices Python et traitement géométrique | [`cad-service/app.py`](cad-service/app.py) |
| Exploitation Linux : conteneurs, systemd, RAID, pare-feu | [`run.sh`](run.sh), [docs/operations.md](docs/operations.md) |
| Déploiements sûrs, sauvegardes et retours d'incidents | Bloc pré-déploiement de [`run.sh`](run.sh), [docs/troubleshooting.md](docs/troubleshooting.md) |

## Feuille de route

- Reverse proxy TLS et SSO (OIDC) devant Open WebUI
- PostgreSQL à la place de SQLite pour la concurrence et la haute disponibilité
- Images épinglées par digest plutôt que les tags mobiles `main-latest` / `latest`
- Sauvegardes hors site chiffrées (restic) en plus de la copie sur second disque

## Partie de l'AI Governance Lab

Ces passerelles servent aussi les autres projets du portfolio :

- [**quantum-biomed-research-engine**](https://github.com/AI-Governance-Lab/quantum-biomed-research-engine) : flux de R&D pharmaceutique avec dé-identification des données de santé, consensus de plusieurs juges LLM et registre d'audit (K3s).
- [**governed-quantum-agents**](https://github.com/AI-Governance-Lab/governed-quantum-agents) : découverte d'algorithmes quantiques en langage naturel (Cirq, Qiskit) avec gouvernance par LLM-juge (K3s).
- [**nvidia-nim-enterprise-patterns**](https://github.com/AI-Governance-Lab/nvidia-nim-enterprise-patterns) : déploiements éphémères de NVIDIA NIM et TensorRT-LLM sur GPU GCP Spot avec Terraform et K3s.

## Auteur

**Marian Ropota**, auteur · [LinkedIn](https://www.linkedin.com/in/marian-rop) · [Credly](https://www.credly.com/users/marian-ropota/badges/credly) · Fait partie d'[AI Governance Lab](https://github.com/AI-Governance-Lab), un portfolio d'ingénierie personnel.

Sous licence [Apache 2.0](LICENSE).

*Projets open source personnels. Les opinions et le code n'engagent que moi et ne représentent aucun employeur.*
