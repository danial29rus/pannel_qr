#!/usr/bin/env bash
# Add this panel to Nova's existing Caddy after the panel is ready.
set -euo pipefail
panel_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
nova_dir="${1:-/opt/nova}"
[[ "$panel_dir" == /opt/panel-nova ]] || { echo "Install panel at /opt/panel-nova before using this script." >&2; exit 1; }
[[ -f "$nova_dir/docker-compose.yml" && -f "$nova_dir/Caddyfile" && -f "$nova_dir/.env" ]] || { echo "Nova compose, Caddyfile and .env must exist in $nova_dir" >&2; exit 1; }
cd "$nova_dir"
for path in compose.override.yaml compose.override.yml docker-compose.override.yaml docker-compose.override.yml; do
  [[ ! -e "$path" ]] || { echo "Existing $path found. Merge deploy/nova/docker-compose.panel.yml into it manually; nothing was changed." >&2; exit 1; }
done
docker network inspect nova_panel_proxy >/dev/null
backup="Caddyfile.before-panel.$(date -u +%Y%m%dT%H%M%SZ)"
cp -p Caddyfile "$backup"
cp "$panel_dir/deploy/nova/docker-compose.panel.yml" docker-compose.override.yml
rollback() {
  cp -p "$backup" Caddyfile
  rm -f docker-compose.override.yml
  echo "Proxy setup failed; original files restored. Backup: $nova_dir/$backup" >&2
}
trap rollback ERR
python3 - <<'PY'
from pathlib import Path
p = Path("Caddyfile")
text = p.read_text()
line = "import /etc/caddy/panel-sites/*.caddy"
if line not in text.splitlines():
    p.write_text(text.rstrip() + "\n\n" + line + "\n")
PY
docker compose config --quiet
docker compose run --rm --no-deps caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
# Default override survives Nova's ordinary `docker compose` update commands.
docker compose up -d --no-deps caddy
trap - ERR
echo "Nova Caddy updated. Open https://panel.24nova-ai.ru. Backup: $nova_dir/$backup"
