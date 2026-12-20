#!/usr/bin/env python3
"""Create a fresh, separate Nova panel environment without printing secrets."""
import argparse
import os
from pathlib import Path
import re
import secrets


def render_environment(template: str, domain: str, email: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", domain) or "." not in domain:
        raise ValueError("Specify a domain without protocol, path or port")
    if not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}", email):
        raise ValueError("Specify an ACME contact email")
    values = {
        "COMPOSE_PROJECT_NAME": "panel-nova",
        "COMPOSE_PROFILES": "processing",
        "DEPLOY_MODE": "caddy-shared",
        "PANEL_DOMAIN": domain,
        "API_DOMAIN": "",
        "PROXY_NETWORK": "nova_panel_proxy",
        "PANEL_API_ALIAS": "panel-nova-api",
        "PANEL_FRONTEND_ALIAS": "panel-nova-frontend",
        "API_BIND_PORT": "18280",
        "PANEL_BIND_PORT": "15274",
        "BACKUP_DIR": "/var/backups/panel-nova",
        "ACME_EMAIL": email,
    }
    for key in ("POSTGRES_PASSWORD", "ADMIN_TOKEN", "OPERATOR_TOKEN", "VIEWER_TOKEN", "PANEL_SESSION_SECRET"):
        values[key] = secrets.token_hex(32)
    for key, value in values.items():
        pattern = rf"^{re.escape(key)}=.*$"
        line = f"{key}={value}"
        template = re.sub(pattern, lambda _: line, template, flags=re.M) if re.search(pattern, template, re.M) else template.rstrip() + "\n" + line + "\n"
    return template


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--domain", default="panel.24nova-ai.ru")
    parser.add_argument("--acme-email", required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    try:
        content = render_environment((root / ".env.production.example").read_text(), args.domain, args.acme_email)
        fd = os.open(root / ".env.production", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit(".env.production already exists; edit it manually. Existing secrets were preserved.")
    except ValueError as exc:
        parser.error(str(exc))
    with os.fdopen(fd, "w") as stream:
        stream.write(content)
    print("Created .env.production for a separate panel-nova stack. Run scripts/install-production.sh next.")


if __name__ == "__main__":
    main()
