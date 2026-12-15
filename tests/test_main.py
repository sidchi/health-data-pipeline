"""Smoke tests for the Cloud Function handler's error contract."""

import pytest

import main


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    for key in ("WHOOP_CLIENT_ID", "WHOOP_CLIENT_SECRET", "GDRIVE_FOLDER_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WHOOP_EXPORTER_CONFIG", str(tmp_path / "none.json"))


def test_missing_config_returns_500_with_reason():
    body, status = main.trigger_upload(None)
    assert status == 500
    assert "GDRIVE_FOLDER_ID" in body


def test_unexpected_error_returns_generic_500(monkeypatch):
    def boom():
        raise RuntimeError("token=should-not-leak")

    monkeypatch.setattr(main, "run_export", boom)
    body, status = main.trigger_upload(None)
    assert status == 500
    assert "should-not-leak" not in body


def test_success_returns_file_id(monkeypatch):
    monkeypatch.setattr(main, "run_export", lambda: "file-42")
    body, status = main.trigger_upload(None)
    assert status == 200
    assert "file-42" in body


def test_run_export_wires_components(monkeypatch):
    monkeypatch.setenv("WHOOP_CLIENT_ID", "cid")
    monkeypatch.setenv("WHOOP_CLIENT_SECRET", "cs")
    monkeypatch.setenv("GDRIVE_FOLDER_ID", "folder-9")
    monkeypatch.setattr(main, "default_project_id", lambda: "proj")
    monkeypatch.setattr(main, "SecretManagerRefreshTokenStore", lambda p, s: (p, s))
    monkeypatch.setattr(main, "get_access_token", lambda settings, store: "tok")
    monkeypatch.setattr(main, "drive_service_from_default_credentials", lambda: "svc")

    class StubClient:
        def __init__(self, token):
            assert token == "tok"

        def fetch_export(self, days):
            return {"summary": {"2026-01-01": {}}, "days": days}

    uploads = []
    monkeypatch.setattr(main, "WhoopClient", StubClient)
    monkeypatch.setattr(main, "upsert_json", lambda *args: uploads.append(args) or ("file-1", True))

    assert main.run_export() == "file-1"
    service, folder, filename, _content = uploads[0]
    assert (service, folder) == ("svc", "folder-9")
    assert filename.startswith("WhoopExport-")


# --- webhook entry point ----------------------------------------------------------------


class _Request:
    def __init__(self, method="POST", headers=None, body=b""):
        self.method = method
        self.headers = headers or {}
        self._body = body

    def get_data(self):
        return self._body


def test_webhook_without_configuration_returns_500_without_leaking_details():
    body, status = main.whoop_webhook(_Request())
    assert status == 500
    assert body == "Configuration error"


def test_webhook_requires_the_state_bucket(monkeypatch):
    monkeypatch.setenv("WHOOP_CLIENT_ID", "cid")
    monkeypatch.setenv("WHOOP_CLIENT_SECRET", "cs")
    monkeypatch.setenv("GDRIVE_FOLDER_ID", "folder")
    with pytest.raises(main.ConfigError, match="WEBHOOK_STATE_BUCKET"):
        main.build_webhook_handler()


def _configure_webhook(monkeypatch):
    monkeypatch.setenv("WHOOP_CLIENT_ID", "cid")
    monkeypatch.setenv("WHOOP_CLIENT_SECRET", "cs")
    monkeypatch.setenv("GDRIVE_FOLDER_ID", "folder")
    monkeypatch.setenv("WEBHOOK_STATE_BUCKET", "bucket")


def test_webhook_rejects_unsigned_requests_before_creating_any_client(monkeypatch):
    _configure_webhook(monkeypatch)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a client was created for an unauthenticated request")

    monkeypatch.setattr(main, "drive_service_from_default_credentials", forbidden)
    monkeypatch.setattr(main, "default_project_id", forbidden)
    monkeypatch.setattr(main, "SecretManagerRefreshTokenStore", forbidden)
    monkeypatch.setattr(main, "get_access_token", forbidden)
    body, status = main.whoop_webhook(_Request(body=b'{"type":"sleep.updated","id":"1"}'))
    assert (status, body) == (401, "invalid signature")


def test_webhook_end_to_end_with_wired_components(monkeypatch):
    import json
    import time

    from whoop_exporter.client import WhoopClient
    from whoop_exporter.ledger import InMemoryLedger

    from .webhook_support import FakeRecordApi, MemorySink, signed_headers

    _configure_webhook(monkeypatch)
    api = FakeRecordApi({"/v2/activity/sleep/abc-1": {"id": "abc-1"}})
    sink, ledger = MemorySink(), InMemoryLedger()
    monkeypatch.setattr(main, "default_project_id", lambda: "proj")
    monkeypatch.setattr(main, "SecretManagerRefreshTokenStore", lambda p, s: (p, s))
    monkeypatch.setattr(main, "get_access_token", lambda settings, store: "tok")
    monkeypatch.setattr(main, "drive_service_from_default_credentials", lambda: "svc")
    monkeypatch.setattr(main, "DriveRecordSink", lambda service, folder: sink)
    monkeypatch.setattr(main, "storage_bucket", lambda name: name)
    monkeypatch.setattr(main, "GcsDeliveryLedger", lambda bucket: ledger)
    monkeypatch.setattr(main, "WhoopClient", lambda token: WhoopClient(token, session=api))

    body = json.dumps({"type": "sleep.updated", "id": "abc-1", "trace_id": "t"}).encode()
    request = _Request(headers=signed_headers(body, at=time.time(), secret="cs"), body=body)
    assert main.whoop_webhook(request) == ("stored record", 200)
    assert main.whoop_webhook(request) == ("duplicate: already processed", 200)
    assert list(sink.files) == ["WhoopRecord-sleep-abc-1.json"]
