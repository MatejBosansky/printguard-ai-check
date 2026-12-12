#!/usr/bin/env bash
# Builds the printguard-ai-check image and prepares its data folder. Safe to run again.
# Usage: ./install.sh          (or: sudo ./install.sh, if your user cannot run docker)
# Optional: SEED_PUSHBULLET_FROM=/path/to/other-app/config.json ./install.sh
#   copies a Pushbullet token found in another app's JSON config (a key such as
#   "pushbullet_token") into this service's config, without printing it.
# Then run "docker compose up -d", or deploy docker-compose.yml as a Portainer stack.
set -euo pipefail
cd "$(dirname "$0")"

OWNER_UID="${SUDO_UID:-$(id -u)}"
OWNER_GID="${SUDO_GID:-$(id -g)}"
DATA_DIR="$PWD/data"
IMAGE="printguard-ai-check:latest"
SEED_PUSHBULLET_FROM="${SEED_PUSHBULLET_FROM:-}"

mkdir -p "$DATA_DIR"
chown "$OWNER_UID:$OWNER_GID" "$DATA_DIR"
chmod 700 "$DATA_DIR"

docker build --build-arg UID="$OWNER_UID" --build-arg GID="$OWNER_GID" -t "$IMAGE" .

# Copy a Pushbullet token from another app's config when this service has none yet. It is never printed.
python3 - "$DATA_DIR/config.json" "$SEED_PUSHBULLET_FROM" <<'PY'
import json
import os
import sys

target, source = sys.argv[1], sys.argv[2]


def find(obj, inside=False):
    if isinstance(obj, dict):
        for key, value in obj.items():
            name = key.lower()
            named = "pushbullet" in name
            if isinstance(value, str) and value.strip() and (
                (named and ("token" in name or "key" in name))
                or (inside and name in ("token", "access_token", "api_key", "key"))
            ):
                return value.strip()
            found = find(value, inside or named)
            if found:
                return found
    return None


cfg = {}
if os.path.exists(target):
    with open(target, encoding="utf-8") as fh:
        cfg = json.load(fh)
if cfg.get("pushbullet_token"):
    print("Pushbullet token: already set")
    sys.exit(0)
if not source:
    print("Pushbullet token: enter it in the web UI")
    sys.exit(0)
if not os.path.exists(source):
    print(f"Pushbullet token: {source} not found, enter the token in the web UI")
    sys.exit(0)
with open(source, encoding="utf-8") as fh:
    token = find(json.load(fh))
if not token:
    print(f"Pushbullet token: none found in {source}, enter it in the web UI")
    sys.exit(0)
cfg["pushbullet_token"] = token
tmp = target + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(cfg, fh, indent=2, sort_keys=True)
    fh.write("\n")
os.replace(tmp, target)
print(f"Pushbullet token: copied from {source}")
PY
if [ -f "$DATA_DIR/config.json" ]; then
  chown "$OWNER_UID:$OWNER_GID" "$DATA_DIR/config.json"
  chmod 600 "$DATA_DIR/config.json"
fi

echo "Image $IMAGE is ready. Start it with \"docker compose up -d\" or (re)deploy the Portainer stack."
