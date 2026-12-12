# Security Model

What stays on the server, what leaves it, how users are isolated from each other, and the known limitations.

- [Trust boundaries](#trust-boundaries)
- [What leaves the server](#what-leaves-the-server)
- [Multi-user isolation](#multi-user-isolation)
- [Network exposure](#network-exposure)
- [Secrets](#secrets)
- [Data protection](#data-protection)
- [Known limitations](#known-limitations)

---

## Trust boundaries

```mermaid
graph LR
    subgraph LAN["Trusted LAN"]
        Users["Browsers and IDEs"]
    end
    subgraph Host["Server: containers on private-ai-net"]
        WebUI["Open WebUI :8080<br/>auth, RBAC, chats, files"]
        GW["LiteLLM :4000<br/>master-key auth"]
        Agents["litellm-agents :4001<br/>master-key auth"]
        Tika["Tika<br/>127.0.0.1 only"]
        CAD["cad-service<br/>no host port"]
        Data[("RAID-1<br/>webui.db + uploads")]
    end
    subgraph Cloud["Model providers: stateless inference"]
        P["Vertex AI, Bedrock, Mistral,<br/>NVIDIA NIM, OpenRouter"]
    end
    Users -->|login| WebUI
    Users -->|API key| Agents
    WebUI --> Tika
    WebUI --> CAD
    WebUI -->|"X-OpenWebUI-User-Id"| GW
    WebUI --- Data
    GW --- Data
    GW -->|TLS| P
    Agents -->|TLS| P
```

## What leaves the server

| Stays on the server | Sent to the selected model provider |
|---|---|
| User accounts, chat history, uploaded files (`webui.db`, `uploads/`) | The prompt, the chat context, and any document text or images included in that request |
| Generated images and videos (saved back into `uploads/`) | Prompts and reference media for image/video generation |
| Credentials and API keys (`.env`, service-account file) | Text sent for embeddings, when retrieval mode is enabled |

Inference requests are stateless API calls, but each provider's data-use terms apply. Vertex AI and Amazon Bedrock don't train on customer prompts by default. **Free OpenRouter models may log or train on prompts**, so keep them away from confidential material, or remove them from `litellm_config.yaml`.

## Multi-user isolation

**Open WebUI** owns authentication and RBAC: each user sees only their own chats and files, and admins can see everything.

The **custom extensions** in this repo read and write Open WebUI's file store directly, so they enforce the same rules themselves:

- **Trusted identity.** `run.sh` enables `ENABLE_FORWARD_USER_INFO_HEADERS`, so Open WebUI attaches `X-OpenWebUI-User-Id` to every request it sends to LiteLLM. The handlers in [`litellm_image_handler.py`](../litellm_image_handler.py) and [`litellm_omni_handler.py`](../litellm_omni_handler.py) take the user from this server-set header first. Request-body fields such as `user` can be edited by a chat user, so they are only a fallback.
- **Ownership on read.** When a prompt references an Open WebUI file ID, a handler loads it only if the requester owns the file or is an admin. Unknown IDs and requests with no identity get nothing; there is no filename or path guessing.
- **Ownership on write.** Generated images and videos are registered in `webui.db` under the requesting user, not under whoever mentions the file ID later.
- **Scoped gallery.** The Video Studio's list, remix, and "source video" features only see the caller's own videos; admins see all.

These rules are covered by tests that run against the live stack: owner, other user, admin, missing identity, a spoofed body `user` field, and an invalid file ID.

## Network exposure

| Port | Service | Default bind | Authentication |
|---|---|---|---|
| 8080 | Open WebUI | `0.0.0.0` | User accounts |
| 4000 | LiteLLM (main) | `0.0.0.0` | `LITELLM_MASTER_KEY` |
| 4001 | LiteLLM (coding agents) | `0.0.0.0` | Master key from `litellm-agents/.env` |
| 9998 | Apache Tika | `127.0.0.1` | None (host-local) |
| 8090 | cad-service | not published | None (container network only) |

The defaults suit a trusted home or office LAN. For anything wider:

- set the `*_BIND_IP` variables to `127.0.0.1` and put a TLS reverse proxy (Caddy, nginx, Traefik) in front of Open WebUI, or limit the ports to known subnets with firewall rules;
- never publish ports 4000/4001 to the internet. The master key grants full gateway access, including setting the user-identity header;
- review **Admin Panel → Settings** for sign-up and community-sharing options.

## Secrets

- All keys live in `.env`; `run.sh` sets it to `chmod 600`, as well as the service-account file.
- `.gitignore` excludes `.env*` (except `.env.example`), `*.json` credentials, backups, and local scratch directories.
- The git history has been scanned with [gitleaks](https://github.com/gitleaks/gitleaks) and contains no secrets.
- Missing or placeholder keys are generated randomly on first run, never hardcoded.

## Data protection

- **RAID-1** (mdadm, XFS) protects against a single disk failure, not against deletion.
- **Pre-deploy snapshots** and a **second-disk copy** protect against deletion and bad upgrades; see [Operations → Backups](operations.md#backups).
- The **schema guard** in `run.sh` refuses to start an Open WebUI image older than the database, which would otherwise crash-loop.

## Known limitations

- Admins can read every user's chats and files. That is Open WebUI's model.
- The LiteLLM container runs as root inside the container and mounts the data directory read-write, because the handlers register generated files in `webui.db`. The ownership checks above limit what the handlers can reach.
- SQLite is a single-node store. For high availability, move Open WebUI to PostgreSQL.
- `main-latest` (LiteLLM) and `latest` (Tika) are rolling tags. Pin digests for fully reproducible deploys.
