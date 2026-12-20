import os
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_fresh_nova_environment_has_separate_names_and_preserves_existing_secrets(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "configure_nova_panel.py"
    script.write_bytes((ROOT / "scripts/configure_nova_panel.py").read_bytes())
    (tmp_path / ".env.production.example").write_bytes((ROOT / ".env.production.example").read_bytes())
    args = [sys.executable, str(script), "--acme-email", "admin@24nova-ai.ru"]
    first = subprocess.run(args, capture_output=True, text=True)
    assert first.returncode == 0, first.stderr
    output = tmp_path / ".env.production"
    text = output.read_text()
    assert "COMPOSE_PROJECT_NAME=panel-nova\n" in text
    assert "PANEL_DOMAIN=panel.24nova-ai.ru\n" in text
    assert "PROXY_NETWORK=nova_panel_proxy\n" in text
    assert "PANEL_API_ALIAS=panel-nova-api\n" in text
    assert os.stat(output).st_mode & 0o777 == 0o600
    assert "ADMIN_TOKEN=" not in first.stdout
    second = subprocess.run(args, capture_output=True, text=True)
    assert second.returncode != 0
    assert output.read_text() == text


@pytest.mark.parametrize("email", ["admin;touch@24nova-ai.ru", "$(id)@24nova-ai.ru", "admin@24nova-ai.ru\nADMIN_TOKEN=x"])
def test_nova_environment_rejects_shell_metacharacters(email):
    render = runpy.run_path(str(ROOT / "scripts/configure_nova_panel.py"))["render_environment"]
    with pytest.raises(ValueError):
        render("", "panel.24nova-ai.ru", email)
