# Operations Guide

How to deploy, upgrade, back up, restore, and run the Private Enterprise AI Hub day to day. Everything is driven by [`run.sh`](../run.sh) (main stack) and [`litellm-agents/run.sh`](../litellm-agents/run.sh) (coding-agents gateway).

- [What `run.sh` does](#what-runsh-does)
- [Configuration (`.env`)](#configuration-env)
- [First deploy](#first-deploy)
- [Redeploy](#redeploy)
- [Upgrading Open WebUI](#upgrading-open-webui)
- [Backups](#backups)
- [Restore and rollback](#restore-and-rollback)
- [Start on boot (systemd)](#start-on-boot-systemd)
- [Post-deploy verification](#post-deploy-verification)
- [Everyday commands](#everyday-commands)
- [Version history](#version-history)

---

## What `run.sh` does

`run.sh` is idempotent: it recreates the containers and never touches the data directory. All safety checks run **before** any container is removed, so an aborted run leaves the current stack serving.

1. **Load configuration** from `.env` (created from `.env.example` on first run). If `WEBUI_SECRET_KEY` or `LITELLM_MASTER_KEY` is missing or still a placeholder, a random value is generated and written back to `.env`, which is then set to `chmod 600`.
2. **Check credentials**: exits if the GCP service-account file is missing.
3. **Create the network** `private-ai-net` and **pull** the Open WebUI, LiteLLM, and Tika images.
4. **Pre-deploy safety** (only when a database already exists):
   - aborts if the Open WebUI image isn't available locally;
   - **schema guard**: reads the Alembic revision from `webui.db` and aborts if the target image doesn't know it, because Alembic can't downgrade and an older image crash-loops on a newer database;
   - **backup**: consistent SQLite `.backup` of `webui.db` plus a hard-linked copy of `uploads/`, keeping the last `BACKUP_KEEP` (default 10);
   - **second copy** of the database and uploads on a different disk (`OFFSITE_BACKUP_DIR`), because RAID mirrors deletions instantly;
   - **connection sync**: Open WebUI's persisted admin config overrides environment variables, so the LiteLLM URL and key stored in the database are re-synced to the current master key.
5. **Start LiteLLM** (`:4000`) with the custom Gemini image/video handlers mounted, and wait until it is healthy.
6. **Start Apache Tika** (bound to `127.0.0.1:9998`).
7. **Start Open WebUI** (`:8080`) on the RAID data directory, wired to Tika for extraction and LiteLLM for chat and embeddings.
8. **Install extra Python packages** in Open WebUI (OCR, PDF/Word/PowerPoint generation) and patch the frontend PDF export.
9. **Auto-import the tools** from [`openwebui-tools/`](../openwebui-tools) into the database and enable them on the active models.
10. **Build and start `cad-service`** (internal only, port 8090) if `CAD_SERVICE_ENABLED=1`. A CAD failure never stops the main stack.

## Configuration (`.env`)

Copy [`.env.example`](../.env.example) to `.env` (or let `run.sh` do it) and fill in your values. `.env` is gitignored.

| Variable | Default | Purpose |
|---|---|---|
| `GCP_CREDENTIALS_FILE` | `credentials.json` | Vertex AI service-account key (role: *Vertex AI User*) |
| `GCP_PROJECT_ID` | — | Your GCP project |
| `WEBUI_SECRET_KEY` / `LITELLM_MASTER_KEY` | generated | Session signing key / gateway key shared with Open WebUI |
| `MISTRAL_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY` | empty | Optional providers |
| `AWS_REGION_NAME`, `AWS_BEARER_TOKEN_BEDROCK` | `eu-north-1` | Optional Amazon Bedrock access |
| `OPEN_WEBUI_BIND_IP` / `OPEN_WEBUI_PORT` | `0.0.0.0` / `8080` | Web UI listener |
| `LITELLM_BIND_IP` / `LITELLM_PORT` | `0.0.0.0` / `4000` | Main gateway listener |
| `LITELLM_AGENTS_BIND_IP` / `LITELLM_AGENTS_PORT` | `0.0.0.0` / `4001` | Coding-agents gateway listener |
| `TIKA_BIND_IP` / `TIKA_PORT` | `127.0.0.1` / `9998` | Tika listener (host-local) |
| `DATA_STORAGE_PATH` | `/mnt/raid1/podman-volumes/open-webui-data` | All persistent state |
| `BACKUP_DIR`, `OFFSITE_BACKUP_DIR`, `BACKUP_KEEP` | see [Backups](#backups) | Backup locations and retention |
| `CAD_SERVICE_ENABLED` | `1` | Build and run the CAD microservice |
| `OPEN_WEBUI_IMAGE`, `LITELLM_IMAGE`, `TIKA_IMAGE` | pinned in `run.sh` | Image overrides |
| `LITELLM_USER` | `0:0` | User the LiteLLM container runs as (it writes to the shared data directory) |

The `0.0.0.0` defaults make the UI and gateways reachable from the LAN. Use `127.0.0.1` for a single-machine setup; see [Security](security.md#network-exposure).

## First deploy

Prerequisites: Linux with Podman or Docker, a GCP project with Vertex AI enabled, and a storage path for `DATA_STORAGE_PATH`.

```bash
git clone https://github.com/AI-Governance-Lab/private-enterprise-ai-hub.git
cd private-enterprise-ai-hub

cp /path/to/service-account-key.json credentials.json
cp .env.example .env && $EDITOR .env      # GCP_PROJECT_ID, optional provider keys, storage path

./run.sh
```

Open `http://<server>:8080`. The first account created becomes the admin; add other users from **Admin Panel → Users**.

To start the coding-agents gateway as well:

```bash
cd litellm-agents && cp .env.example .env && ./run.sh
```

## Redeploy

After editing `litellm_config.yaml`, a tool in `openwebui-tools/`, or a handler, or to refresh rolling image tags:

```bash
./run.sh
```

Each redeploy takes a fresh backup first, so it is also the simplest way to snapshot the system.

## Upgrading Open WebUI

1. Read the [release notes](https://github.com/open-webui/open-webui/releases) for breaking changes and migrations.
2. Change `OPEN_WEBUI_IMAGE` in `run.sh` (or set it in `.env`). Pinned `vX.Y.Z` tags are reproducible; avoid `main`.
3. Run `./run.sh`. The pre-deploy backup is taken automatically, then the new image runs its migrations on startup.
4. Run the [post-deploy checks](#post-deploy-verification).

**Downgrades are blocked on purpose.** Once a newer image has migrated the database, an older image can't start on it. If `run.sh` reports an unknown schema revision, set `OPEN_WEBUI_IMAGE` back to the newer version, or restore a backup taken before the upgrade. Never delete the data directory to "fix" it.

## Backups

| Copy | Location (default) | Contents | Retention |
|---|---|---|---|
| Pre-deploy snapshot | `$(dirname DATA_STORAGE_PATH)/backups/auto/<timestamp>/` | `webui.db` (SQLite online backup) and `uploads/` (hard links) | last `BACKUP_KEEP` (10) |
| Second disk | `/home/backups/open-webui/` | `db/webui-<timestamp>.db` and `uploads/` (rsync, never deletes) | last `BACKUP_KEEP` databases |

Hard links cost no extra space and survive deletion of the originals, because uploads are written once. The second copy protects against mistakes that RAID would mirror, such as an accidental `rm`. For real disaster recovery, also copy the second-disk folder off the machine (for example with `rclone` or `restic`).

Take a snapshot without redeploying:

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
DEST=/mnt/raid1/podman-volumes/backups/manual/$STAMP && mkdir -p "$DEST"
python3 -c 'import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d)' \
  /mnt/raid1/podman-volumes/open-webui-data/webui.db "$DEST/webui.db"
cp -al /mnt/raid1/podman-volumes/open-webui-data/uploads "$DEST/uploads"
```

## Restore and rollback

```bash
docker stop open-webui litellm

DATA=/mnt/raid1/podman-volumes/open-webui-data
SNAP=/mnt/raid1/podman-volumes/backups/auto/<timestamp>

# Keep the current state aside instead of deleting it
mv "$DATA/webui.db" "$DATA/webui.db.before-restore"
rm -f "$DATA"/webui.db-wal "$DATA"/webui.db-shm
cp "$SNAP/webui.db" "$DATA/webui.db"
cp -an "$SNAP/uploads/." "$DATA/uploads/"     # adds missing files, never overwrites

./run.sh
```

If the backup came from an older Open WebUI version, set `OPEN_WEBUI_IMAGE` to that version (or newer) before running `./run.sh`; the schema guard tells you if they don't match.

## Start on boot (systemd)

Podman doesn't restart `--restart unless-stopped` containers at boot, so both stacks run as oneshot systemd units.

`/etc/systemd/system/private-ai.service`:

```ini
[Unit]
Description=Private AI Hub (Open WebUI + LiteLLM + Tika + CAD)
After=network-online.target
Wants=network-online.target
RequiresMountsFor=/mnt/raid1

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/opt/private-enterprise-ai-hub
ExecStart=/opt/private-enterprise-ai-hub/run.sh
Restart=on-failure
RestartSec=10s

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/litellm-agents.service` is the same with `WorkingDirectory` and `ExecStart` pointing to `litellm-agents/`, plus `ExecStop=/usr/bin/docker stop litellm-agents`.

`RequiresMountsFor` stops the stack from starting on an empty mount point if the RAID array isn't assembled.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now private-ai.service litellm-agents.service
journalctl -u private-ai.service -f
```

## Post-deploy verification

```bash
docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'          # open-webui, litellm, tika, cad-service
curl -s -o /dev/null -w 'webui %{http_code}\n'   http://127.0.0.1:8080/health
curl -s -o /dev/null -w 'litellm %{http_code}\n' http://127.0.0.1:4000/health/liveliness
docker exec open-webui cat /app/package.json | grep '"version"'          # matches OPEN_WEBUI_IMAGE
docker logs open-webui 2>&1 | grep -iE 'traceback|alembic.*error' | tail  # should be empty
```

## Everyday commands

```bash
./run.sh                                   # redeploy (backs up first)
docker logs -f open-webui                  # also: litellm, tika, cad-service, litellm-agents
docker restart open-webui                  # restart one container without redeploying
docker stop open-webui litellm tika        # stop the stack (data untouched)
sudo systemctl restart private-ai.service  # full restart through systemd

du -sh /mnt/raid1/podman-volumes/open-webui-data/{webui.db,uploads}
docker exec open-webui python3 -c "import sqlite3; c=sqlite3.connect('/app/backend/data/webui.db'); print(c.execute('select email, role from user').fetchall())"
```

> ⚠️ Never run `rm -rf` on the data directory to reset or "clean up" the stack. To start fresh, move the directory aside (`mv open-webui-data open-webui-data.old`) so it can be restored.

## Version history

| Date | Open WebUI | Notes |
|---|---|---|
| 2026-11-03 | `v0.12.3` → `v0.13.0` | Tabbed workspace, terminal and browser tabs |
| 2026-10-18 | `v0.11.3` → `v0.12.3` | End-to-end encrypted chats, realtime voice |
| 2026-09-06 | `main` → `v0.11.3` | Pinned to stable after the 0.11.0–0.11.2 migration bug |
