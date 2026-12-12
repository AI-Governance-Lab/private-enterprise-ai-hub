# Troubleshooting

Start with `docker ps` and `docker logs <container>` (`open-webui`, `litellm`, `tika`, `cad-service`, `litellm-agents`).

- [Deploy and startup](#deploy-and-startup)
- [Models and gateway](#models-and-gateway)
- [Documents and OCR](#documents-and-ocr)
- [Image and video studio](#image-and-video-studio)
- [Networking](#networking)

---

## Deploy and startup

### `run.sh` aborts: "webui.db is at schema revision …, which … does not know"
The database was migrated by a newer Open WebUI than the one `run.sh` is about to start. Alembic can't downgrade, so the older image would crash-loop. Set `OPEN_WEBUI_IMAGE` to the newer version (or newer still), or restore a backup taken before the upgrade ([Operations → Restore](operations.md#restore-and-rollback)). Don't delete the data directory.

### `run.sh` exits: credentials file not found
Put the service-account JSON in the project root as `credentials.json`, or set `GCP_CREDENTIALS_FILE` in `.env`.

### Containers don't come back after a reboot
Podman ignores `--restart unless-stopped` at boot. Install the systemd units from [Operations → Start on boot](operations.md#start-on-boot-systemd) and check them with `systemctl is-enabled private-ai.service litellm-agents.service`.

### Everyone is logged out after a redeploy
`WEBUI_SECRET_KEY` changed. `run.sh` generates it once and stores it in `.env`; keep that file between deploys.

### `docker pull` hangs after "Writing manifest" (Podman)
Podman occasionally stalls at the end of multi-GB pulls. Press Ctrl-C, run the same `docker pull` again by hand, then re-run `./run.sh`.

### The old Open WebUI version still shows after an upgrade
The new tag wasn't pulled, or the container was only restarted rather than recreated. Run `docker pull <image>`, then `./run.sh`, and check `docker exec open-webui cat /app/package.json | grep '"version"'`.

## Models and gateway

### "No models available" in Open WebUI
Open WebUI stores the LiteLLM URL and key in its database, and those override the environment variables. A restored or older database can carry a stale key. `./run.sh` re-syncs them on every deploy. You can also check **Admin Panel → Settings → Connections**: the URL should be `http://litellm:4000/v1` with the current `LITELLM_MASTER_KEY`.

### Connection refused on port 4000
LiteLLM didn't start. `docker logs litellm` usually shows a YAML error in `litellm_config.yaml` or an invalid credentials file.

### Vertex AI calls fail with 403 or "permission denied"
The service account needs the **Vertex AI User** role, the Vertex AI API must be enabled, and `GCP_PROJECT_ID` must match the project the key belongs to.

### "Tool 'search' not found"
Enable web search in **Admin Panel → Settings → Web Search**. Gemini models also have Google Search grounding through LiteLLM, independently of this setting.

## Documents and OCR

### PDF uploads are slow and CPU usage is high
The extraction engine is set to *default* (local RapidOCR) in the Admin Panel. Set **Admin Panel → Settings → Documents → Content Extraction Engine** to **Tika**.

### Extracted text is empty
- Password-protected PDF: run `qpdf --decrypt in.pdf out.pdf` and upload `out.pdf`.
- Tika is down: check `docker logs tika` and `curl -s http://127.0.0.1:9998/version`.

### Embedding errors (retrieval mode)
Check `docker logs litellm | grep text-embedding-004`. The usual causes are expired GCP credentials or no outbound network.

## Image and video studio

### Image or video generation fails with HTTP 500 and `PermissionError` in the LiteLLM logs
The handlers save generated files into Open WebUI's data directory and register them in `webui.db`. Recent LiteLLM images default to a non-root user (UID 65532), which can't write there. `run.sh` starts LiteLLM with `--user ${LITELLM_USER:-0:0}`. If you override `LITELLM_USER`, that user needs write access to `DATA_STORAGE_PATH`.

### A referenced image or video is ignored
The handlers only load files the requesting user owns (or any file, for admins). Attach the file in the chat, or use one of your own videos from the Studio Gallery. See [Security → Multi-user isolation](security.md#multi-user-isolation).

## Networking

### "Temporary failure in name resolution" / "Model '' was not found" after a firewall reload
On CentOS Stream 9, `firewall-cmd --reload` can drop Netavark's rules, putting the container subnet in the `public` zone and blocking the internal DNS (`aardvark-dns` on port 53). Fix it permanently:

```bash
sudo firewall-cmd --zone=trusted --add-interface=podman1 --permanent
sudo firewall-cmd --zone=trusted --add-source=10.89.0.0/24 --permanent
sudo firewall-cmd --reload
sudo systemctl enable --now netavark-firewalld-reload.service
docker restart open-webui
```

### Port 8080 conflict with code-server
code-server also defaults to 8080. Move it to another port in `~/.config/code-server/config.yaml` (for example `bind-addr: 0.0.0.0:9080`) and run `sudo systemctl restart code-server@$USER`.
