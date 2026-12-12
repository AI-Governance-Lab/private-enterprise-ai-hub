#!/bin/bash

# Ensure .env exists, if not, create it from .env.example
if [ ! -f ".env" ]; then
    if [ -f ".env.example" ]; then
        echo "=========================================================================="
        echo "⚠️  .env file not found. Creating one from .env.example..."
        cp .env.example .env
        echo "Please edit .env with your specific configurations (like GCP_PROJECT_ID)."
        echo "=========================================================================="
    fi
fi

# Load environment variables from .env file if it exists
if [ -f ".env" ]; then
    source .env
fi

# Generate WEBUI_SECRET_KEY if it's missing or still the default example string
if [ -z "$WEBUI_SECRET_KEY" ] || [ "$WEBUI_SECRET_KEY" = "replace_with_a_secure_random_string" ]; then
    WEBUI_SECRET_KEY=$(head -c 32 /dev/urandom | base64)
    # If .env exists, update it or append to it so the key persists
    if [ -f ".env" ]; then
        if grep -q "^WEBUI_SECRET_KEY=" .env; then
             sed -i "s|^WEBUI_SECRET_KEY=.*|WEBUI_SECRET_KEY=$WEBUI_SECRET_KEY|" .env
        else
             echo "WEBUI_SECRET_KEY=$WEBUI_SECRET_KEY" >> .env
        fi
    fi
fi

# LiteLLM requires a master key; persist it so Open WebUI keeps working on redeploy.
if [ -z "$LITELLM_MASTER_KEY" ] || [ "$LITELLM_MASTER_KEY" = "replace_with_a_secure_random_string" ]; then
    LITELLM_MASTER_KEY="sk-$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    if [ -f ".env" ]; then
        if grep -q "^LITELLM_MASTER_KEY=" .env; then
            sed -i "s|^LITELLM_MASTER_KEY=.*|LITELLM_MASTER_KEY=$LITELLM_MASTER_KEY|" .env
        else
            echo "LITELLM_MASTER_KEY=$LITELLM_MASTER_KEY" >> .env
        fi
    fi
fi
if [ -f ".env" ]; then
    chmod 600 .env
fi

# Set default credentials file if not set in .env
GCP_CREDENTIALS_FILE="${GCP_CREDENTIALS_FILE:-credentials.json}"

# Ensure required directories and files exist
if [ ! -f "$GCP_CREDENTIALS_FILE" ]; then
    echo "=========================================================================="
    echo "⚠️  $GCP_CREDENTIALS_FILE not found in the current directory!"
    echo "Please provide your GCP Service Account JSON key or update .env"
    echo "=========================================================================="
    exit 1
fi
chmod 600 "$GCP_CREDENTIALS_FILE"

# Storage path for RAG data (on RAID)
RAID_STORAGE="${DATA_STORAGE_PATH:-/mnt/raid1/podman-volumes/open-webui-data}"
mkdir -p "$RAID_STORAGE"

# Pinned image versions (bump these to upgrade)
OPEN_WEBUI_IMAGE="${OPEN_WEBUI_IMAGE:-ghcr.io/open-webui/open-webui:v0.13.0}"
LITELLM_IMAGE="${LITELLM_IMAGE:-ghcr.io/berriai/litellm:main-latest}"
TIKA_IMAGE="${TIKA_IMAGE:-docker.io/apache/tika:latest}"

# Network & Port bindings (loaded from .env with safe defaults)
DOCKER_NETWORK="${DOCKER_NETWORK:-private-ai-net}"
OPEN_WEBUI_BIND_IP="${OPEN_WEBUI_BIND_IP:-0.0.0.0}"
OPEN_WEBUI_PORT="${OPEN_WEBUI_PORT:-8080}"
LITELLM_BIND_IP="${LITELLM_BIND_IP:-0.0.0.0}"
LITELLM_PORT="${LITELLM_PORT:-4000}"
TIKA_BIND_IP="${TIKA_BIND_IP:-127.0.0.1}"
TIKA_PORT="${TIKA_PORT:-9998}"

# Optional CAD service (built locally from ./cad-service). Failure to build
# or start it is non-fatal: the rest of the stack keeps running.
CAD_SERVICE_IMAGE="cad-service:local"
CAD_SERVICE_ENABLED="${CAD_SERVICE_ENABLED:-1}"

echo "Setting up network ($DOCKER_NETWORK)..."
docker network create "$DOCKER_NETWORK" 2>/dev/null || true

echo "Pulling latest images..."
docker pull "$OPEN_WEBUI_IMAGE"
docker pull "$LITELLM_IMAGE"
docker pull "$TIKA_IMAGE"

# ---------------- Pre-deploy safety: schema guard + backup ----------------
# Runs before any container is removed, so an abort leaves the current stack running.
WEBUI_DB_FILE="$RAID_STORAGE/webui.db"
if [ -f "$WEBUI_DB_FILE" ]; then
    if ! docker image inspect "$OPEN_WEBUI_IMAGE" >/dev/null 2>&1; then
        echo "❌ $OPEN_WEBUI_IMAGE is not available locally (pull failed?). Aborting; existing containers untouched."
        exit 1
    fi

    # Alembic cannot downgrade: an image older than the DB schema crash-loops on startup.
    DB_REVISION=$(python3 -c 'import sqlite3, sys; print(sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True).execute("SELECT version_num FROM alembic_version").fetchone()[0])' "$WEBUI_DB_FILE" 2>/dev/null)
    if [ -n "$DB_REVISION" ] && ! docker run --rm --entrypoint sh "$OPEN_WEBUI_IMAGE" -c "grep -rqs '$DB_REVISION' /app/backend/open_webui/migrations/versions/"; then
        echo "=========================================================================="
        echo "❌ webui.db is at schema revision $DB_REVISION, which $OPEN_WEBUI_IMAGE does not know."
        echo "   The database was migrated by a NEWER Open WebUI. Set OPEN_WEBUI_IMAGE to that"
        echo "   version (or newer). Do NOT delete the data directory. Existing containers untouched."
        echo "=========================================================================="
        exit 1
    fi

    BACKUP_ROOT="${BACKUP_DIR:-$(dirname "$RAID_STORAGE")/backups}/auto"
    BACKUP_PATH="$BACKUP_ROOT/$(date +%Y%m%d-%H%M%S)"
    echo "Backing up webui.db and uploads to $BACKUP_PATH..."
    mkdir -p "$BACKUP_PATH"
    if ! python3 -c 'import sqlite3, sys; src = sqlite3.connect(sys.argv[1]); dst = sqlite3.connect(sys.argv[2]); src.backup(dst); dst.close()' "$WEBUI_DB_FILE" "$BACKUP_PATH/webui.db"; then
        echo "❌ webui.db backup failed. Aborting; existing containers untouched."
        exit 1
    fi
    # Hard links cost no space and survive deletion of the originals (uploads are write-once).
    [ -d "$RAID_STORAGE/uploads" ] && cp -al "$RAID_STORAGE/uploads" "$BACKUP_PATH/uploads"
    ls -1dt "$BACKUP_ROOT"/*/ 2>/dev/null | tail -n +$((${BACKUP_KEEP:-10} + 1)) | xargs -r rm -rf

    # RAID mirrors deletions instantly, so keep a second copy on a different disk.
    # No --delete: uploads removed from the live data stay in this copy.
    OFFSITE_DIR="${OFFSITE_BACKUP_DIR:-/home/backups/open-webui}"
    if mkdir -p "$OFFSITE_DIR/db" "$OFFSITE_DIR/uploads"; then
        cp "$BACKUP_PATH/webui.db" "$OFFSITE_DIR/db/webui-$(basename "$BACKUP_PATH").db"
        [ -d "$RAID_STORAGE/uploads" ] && rsync -a "$RAID_STORAGE/uploads/" "$OFFSITE_DIR/uploads/"
        ls -1t "$OFFSITE_DIR"/db/webui-*.db 2>/dev/null | tail -n +$((${BACKUP_KEEP:-10} + 1)) | xargs -r rm -f
        echo "  ✓ Second copy written to $OFFSITE_DIR"
    fi

    # Persisted admin config overrides OPENAI_API_* env vars, so a restored or old DB can
    # carry a stale LiteLLM key ("No models available"). Re-sync only the LiteLLM entries.
    echo "Syncing LiteLLM connection in Open WebUI config..."
    python3 - "$WEBUI_DB_FILE" "$LITELLM_MASTER_KEY" << 'PYEOF'
import json, sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1])
cfg = dict(conn.execute("SELECT key, value FROM config WHERE key IN ('openai.api_base_urls', 'openai.api_keys')").fetchall())
if "openai.api_base_urls" in cfg:
    urls = json.loads(cfg["openai.api_base_urls"])
    keys = json.loads(cfg.get("openai.api_keys") or "[]")
    keys += [""] * (len(urls) - len(keys))
    for i, url in enumerate(urls):
        if "litellm:4000" in url:
            urls[i], keys[i] = "http://litellm:4000/v1", sys.argv[2]
    now = int(time.time())
    conn.execute("UPDATE config SET value = ?, updated_at = ? WHERE key = 'openai.api_base_urls'", (json.dumps(urls), now))
    conn.execute("UPDATE config SET value = ?, updated_at = ? WHERE key = 'openai.api_keys'", (json.dumps(keys), now))
    conn.commit()
    print(f"  ✓ {sum('litellm:4000' in u for u in urls)} LiteLLM connection(s) synced")
conn.close()
PYEOF
fi

echo "Starting LiteLLM (Vertex AI & Mistral Proxy) on ${LITELLM_BIND_IP}:${LITELLM_PORT}..."
docker rm -f litellm 2>/dev/null || true
# The image defaults to UID 65532, but the handlers must write uploads and webui.db (root-owned, shared with Open WebUI).
docker run -d \
    --name litellm \
    --network "$DOCKER_NETWORK" \
    --restart unless-stopped \
    --user "${LITELLM_USER:-0:0}" \
    -p "${LITELLM_BIND_IP}:${LITELLM_PORT}:4000" \
    -v $(pwd)/litellm_config.yaml:/app/config.yaml:ro \
    -v $(pwd)/litellm_omni_handler.py:/app/litellm_omni_handler.py:ro \
    -v $(pwd)/litellm_image_handler.py:/app/litellm_image_handler.py:ro \
    -v $(pwd)/"$GCP_CREDENTIALS_FILE":/app/credentials.json:ro \
    -v $RAID_STORAGE:/app/backend/data \
    -e PYTHONPATH=/app \
    -e GOOGLE_APPLICATION_CREDENTIALS=/app/credentials.json \
    -e GCP_PROJECT_ID="${GCP_PROJECT_ID:-your-gcp-project-id}" \
    -e LITELLM_MASTER_KEY="$LITELLM_MASTER_KEY" \
    -e MISTRAL_API_KEY="${MISTRAL_API_KEY:-}" \
    -e OPENROUTER_API_KEY="${OPENROUTER_API_KEY:-}" \
    -e NVIDIA_API_KEY="${NVIDIA_API_KEY:-}" \
    -e AWS_REGION_NAME="${AWS_REGION_NAME:-eu-north-1}" \
    -e AWS_BEARER_TOKEN_BEDROCK="${AWS_BEARER_TOKEN_BEDROCK:-}" \
    "$LITELLM_IMAGE" \
    --config /app/config.yaml ${LITELLM_EXTRA_ARGS:-}

echo "Waiting for LiteLLM to be ready..."
for i in $(seq 1 45); do
    if curl -fsS "http://127.0.0.1:${LITELLM_PORT}/health/liveliness" >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

echo "Starting Apache Tika (OCR / PDF extraction) on ${TIKA_BIND_IP}:${TIKA_PORT}..."
docker rm -f tika 2>/dev/null || true
docker run -d \
    --name tika \
    --network "$DOCKER_NETWORK" \
    --restart unless-stopped \
    -p "${TIKA_BIND_IP}:${TIKA_PORT}:9998" \
    "$TIKA_IMAGE"

echo "Starting Open WebUI (with RAID storage at $RAID_STORAGE) on ${OPEN_WEBUI_BIND_IP}:${OPEN_WEBUI_PORT}..."
docker rm -f open-webui 2>/dev/null || true

docker run -d \
    --name open-webui \
    --network "$DOCKER_NETWORK" \
    --restart unless-stopped \
    -p "${OPEN_WEBUI_BIND_IP}:${OPEN_WEBUI_PORT}:8080" \
    -v $RAID_STORAGE:/app/backend/data \
    -e CONTENT_EXTRACTION_ENGINE=tika \
    -e TIKA_SERVER_URL=http://tika:9998 \
    -e RAG_PDF_EXTRACT_IMAGES=False \
    -e RAG_EMBEDDING_ENGINE=openai \
    -e RAG_OPENAI_API_BASE_URL=http://litellm:4000/v1 \
    -e RAG_OPENAI_API_KEY="$LITELLM_MASTER_KEY" \
    -e OPENAI_API_BASE_URL=http://litellm:4000/v1 \
    -e OPENAI_API_KEY="$LITELLM_MASTER_KEY" \
    -e RAG_EMBEDDING_MODEL=text-embedding-004 \
    -e BYPASS_EMBEDDING_AND_RETRIEVAL=True \
    -e ENABLE_FORWARD_USER_INFO_HEADERS=True \
    -e WEBUI_SECRET_KEY="$WEBUI_SECRET_KEY" \
    "$OPEN_WEBUI_IMAGE"

echo "Waiting for Open WebUI to be ready..."
for i in $(seq 1 30); do
    if docker exec open-webui python3 -c "import sys; sys.exit(0)" 2>/dev/null; then
        break
    fi
    sleep 2
done
echo "Installing missing Open WebUI dependencies (PDF OCR, HTML/Markdown->PDF WeasyPrint, Document generation)..."
docker exec open-webui pip install rapidocr python-docx python-pptx openpyxl pandas fpdf2 weasyprint markdown pygments --quiet 2>&1 | grep -E 'Successfully|already|ERROR' || true

echo "Patching Open WebUI frontend PDF export (html2canvas color-mix support)..."
docker exec -i open-webui python3 << 'PYEOF'
from pathlib import Path
for p in Path("/app/build").rglob("*.js"):
    if not p.is_file():
        continue
    t = p.read_text(errors="ignore")
    if 'Attempting to parse an unsupported color function' in t:
        old = 'if(typeof e>"u")throw new Error(`Attempting to parse an unsupported color function "${A.name}"`);return e(t,A.values)'
        new = 'if(typeof e>"u")return tA.TRANSPARENT;try{return e(t,A.values)}catch{return tA.TRANSPARENT}'
        if old in t:
            p.write_text(t.replace(old, new, 1))
            print(f"  ✓ Patched {p.name}")
PYEOF

# ---------------- Auto-import & Auto-enable Open WebUI Tools ----------------
echo "Auto-importing custom tools from openwebui-tools/ and enabling on active models..."
python3 - "$RAID_STORAGE/webui.db" << 'PYEOF'
import ast, json, sqlite3, sys, time
from pathlib import Path

db_path = sys.argv[1]
tools_dir = Path("openwebui-tools")
if not tools_dir.exists() or not Path(db_path).exists():
    sys.exit(0)

conn = sqlite3.connect(db_path)
c = conn.cursor()
c.execute("SELECT id FROM user WHERE role = 'admin' ORDER BY created_at ASC LIMIT 1")
row = c.fetchone()
admin_id = row[0] if row else "system"
now = int(time.time())
tool_ids = []

for tool_file in sorted(tools_dir.glob("*.py")):
    try:
        content = tool_file.read_text()
        tool_id = tool_file.stem.replace("_tool", "_tools").replace("-tool", "-tools")
        tool_ids.append(tool_id)
        tree = ast.parse(content)
        specs = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "Tools":
                for item in node.body:
                    if isinstance(item, (ast.AsyncFunctionDef, ast.FunctionDef)) and not item.name.startswith("_"):
                        all_args = [a.arg for a in item.args.args if a.arg != "self"]
                        req_cutoff = len(all_args) - len(item.args.defaults)
                        props, reqs = {}, []
                        for idx, arg_name in enumerate(all_args):
                            if arg_name.startswith("__"):
                                continue
                            props[arg_name] = {"type": "string"}
                            if idx < req_cutoff:
                                reqs.append(arg_name)
                        specs.append({
                            "name": item.name,
                            "description": (ast.get_docstring(item) or "").strip(),
                            "parameters": {"type": "object", "properties": props, "required": reqs},
                        })
        title = tool_id.replace("_", " ").title()
        for line in (ast.get_docstring(tree) or "").splitlines():
            if line.strip().startswith("title:"):
                title = line.split(":", 1)[1].strip()
                break
        meta = json.dumps({
            "description": f"Auto-imported from {tool_file.name}",
            "manifest": {"title": title, "author": "private-enterprise-ai-hub", "version": "1.0.0"},
        })
        c.execute("""
            INSERT INTO tool (id, user_id, name, content, specs, meta, valves, updated_at, created_at, is_active)
            VALUES (?, ?, ?, ?, ?, ?, '{}', ?, ?, 1)
            ON CONFLICT(id) DO UPDATE SET
                user_id = excluded.user_id, name = excluded.name, content = excluded.content,
                specs = excluded.specs, meta = excluded.meta, updated_at = excluded.updated_at, is_active = 1
        """, (tool_id, admin_id, title, content, json.dumps(specs), meta, now, now))
        # Ensure all current and future users have 'read' access to this tool
        c.execute("""
            INSERT OR IGNORE INTO access_grant (id, resource_type, resource_id, principal_type, principal_id, permission, created_at)
            VALUES (?, 'tool', ?, 'user', '*', 'read', ?)
        """, (f"tool-{tool_id}-public-read", tool_id, now))
        print(f"  ✓ Imported/Updated: {tool_id} ({title})")
    except Exception as e:
        print(f"  ✗ Failed {tool_file.name}: {e}")

c.execute("SELECT id, meta FROM model WHERE is_active = 1")
models = c.fetchall()
for model_id, meta_str in models:
    meta_obj = json.loads(meta_str) if meta_str else {}
    cur = [t for t in (meta_obj.get("toolIds") or []) if t in tool_ids]
    for tid in tool_ids:
        if tid not in cur:
            cur.append(tid)
    meta_obj["toolIds"] = cur
    meta_obj.pop("tools", None)
    c.execute("UPDATE model SET meta = ?, updated_at = ? WHERE id = ?", (json.dumps(meta_obj), now, model_id))

conn.commit()
conn.close()
print(f"  ✓ Enabled {tool_ids} for {len(models)} active models")
PYEOF

# ---------------- Optional: CAD service (DWG/DXF + XLSX) ----------------
# Non-fatal: any error here does not abort the deploy of the main stack.
CAD_SERVICE_STATUS="skipped"
if [ "$CAD_SERVICE_ENABLED" = "1" ] && [ -f "cad-service/Dockerfile" ]; then
    echo "Building CAD service image (cad-service/)..."
    if docker build -t "$CAD_SERVICE_IMAGE" cad-service/ >/tmp/cad-build.log 2>&1; then
        echo "Starting CAD service (port 8090, internal only)..."
        docker rm -f cad-service 2>/dev/null || true
        if docker run -d \
            --name cad-service \
            --network "$DOCKER_NETWORK" \
            --restart unless-stopped \
            -e MAX_UPLOAD_MB=500 \
            "$CAD_SERVICE_IMAGE" >/tmp/cad-run.log 2>&1; then
            CAD_SERVICE_STATUS="up"
        else
            CAD_SERVICE_STATUS="start_failed"
            echo "⚠️  CAD service failed to start (see /tmp/cad-run.log). Main stack unaffected."
        fi
    else
        CAD_SERVICE_STATUS="build_failed"
        echo "⚠️  CAD service image failed to build (see /tmp/cad-build.log). Main stack unaffected."
    fi
else
    echo "CAD service disabled (CAD_SERVICE_ENABLED=$CAD_SERVICE_ENABLED, dockerfile present: $([ -f cad-service/Dockerfile ] && echo yes || echo no))"
fi

echo "=========================================================================="
echo "✅ Open WebUI, LiteLLM and Tika started successfully!"
echo "✅ RAG data stored on RAID at: $RAID_STORAGE"
echo "✅ Models available: Gemini 3.1 Pro Preview, Gemini 3.8 Flash, Codestral (codestral-2508), Ministral 14B"
echo "ℹ️  CAD service status: $CAD_SERVICE_STATUS  (see CAD_README.md)"
echo "Access the beautiful interface at: http://localhost:${OPEN_WEBUI_PORT}"

echo "It might take a minute for Open WebUI to fully start."
echo "To view logs:"
echo "  Open WebUI:  docker logs -f open-webui"
echo "  LiteLLM:     docker logs -f litellm"
echo "  Tika OCR:    docker logs -f tika"
echo "  CAD service: docker logs -f cad-service   (if running)"
echo "=========================================================================="