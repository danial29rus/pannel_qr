import io
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

spec = importlib.util.spec_from_file_location("merchant_qr_cli", Path(__file__).resolve().parents[1] / "scripts/test_merchant_qr.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def payment():
    return {"id": "panel-payment", "merchant_transaction_id": "merchant-1", "amount": "100.0000",
            "currency": "RUB", "payment_url": "https://qr.nspk.ru/TEST", "qr_acquisition_ms": 1234}


def test_merchant_cli_sends_unified_contract_with_project_bearer(monkeypatch):
    received = {}

    class Opener:
        def open(self, request, timeout):
            received.update(url=request.full_url, body=json.loads(request.data), headers=dict(request.header_items()), timeout=timeout)
            return io.BytesIO(json.dumps(payment()).encode())

    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *_: Opener())
    monkeypatch.setattr(cli.time, "perf_counter", Mock(side_effect=[100.0, 101.5]))
    result, duration = cli.create_qr(cli.DEFAULT_URL, 100, "merchant-1", "project-test-token", 180)
    assert received["url"] == "https://panel.24nova-ai.ru/api/v1/transactions/qr"
    assert received["headers"]["Authorization"] == "Bearer project-test-token"
    assert received["body"]["merchant_transaction_id"] == "merchant-1"
    assert received["body"]["amount"] == "100" and received["body"]["currency"] == "RUB"
    assert "email" not in received["body"] and "user_id" not in received["body"]
    assert result["qr_acquisition_ms"] == 1234 and duration == 1.5


@pytest.mark.parametrize("changes", [
    {"merchant_transaction_id": "other"}, {"amount": "101"}, {"amount": "NaN"},
    {"currency": "USD"}, {"payment_url": "https://pay.lava.ru/invoice/test"},
    {"payment_url": "https://qr.nspk.ru.evil.example/test"},
])
def test_merchant_cli_rejects_mismatched_response(changes):
    with pytest.raises(ValueError):
        cli.validate_payment({**payment(), **changes}, "merchant-1", 100)


def test_merchant_cli_will_not_forward_token_through_redirect():
    assert cli.NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://other.example") is None


@pytest.mark.parametrize("error", [ConnectionResetError(54, "Connection reset by peer"),
                                 cli.http.client.RemoteDisconnected("Disconnected")])
def test_merchant_cli_keeps_uuid_after_connection_interruption(monkeypatch, capsys, error):
    merchant_id = "e7de771c-c8ef-47fb-b232-4cf078e832a2"
    class Opener:
        def open(self, request, timeout):
            raise error
    monkeypatch.setattr(cli.urllib.request, "build_opener", lambda *_: Opener())
    monkeypatch.setattr(cli.getpass, "getpass", lambda *_: "private-token")
    monkeypatch.setattr(cli.sys, "argv", ["test_merchant_qr.py", "--merchant-transaction-id", merchant_id])
    assert cli.main() == 1
    output = capsys.readouterr()
    assert "Connection interrupted" in output.err
    assert f"--merchant-transaction-id {merchant_id}" in output.err
    assert "private-token" not in output.err
