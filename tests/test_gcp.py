from types import SimpleNamespace

import pytest

from whoop_exporter.auth import TokenError
from whoop_exporter.config import Settings
from whoop_exporter.gcp import SecretManagerRefreshTokenStore, get_access_token

from .fakes import FakeResponse, FakeSession

SETTINGS = Settings(whoop_client_id="cid", whoop_client_secret="cs", gdrive_folder_id="f")


class FakeSecretClient:
    def __init__(self, value: str) -> None:
        self.value = value
        self.accessed: list[str] = []
        self.added: list[dict] = []

    def access_secret_version(self, request):
        self.accessed.append(request["name"])
        return SimpleNamespace(payload=SimpleNamespace(data=f"{self.value}\n".encode()))

    def add_secret_version(self, request):
        self.added.append(request)


def test_store_reads_latest_version_and_strips_whitespace():
    fake = FakeSecretClient("r1")
    store = SecretManagerRefreshTokenStore("proj", "whoop-refresh-token", client=fake)
    assert store.load() == "r1"
    assert fake.accessed == ["projects/proj/secrets/whoop-refresh-token/versions/latest"]


def test_rotated_refresh_token_is_persisted():
    fake = FakeSecretClient("r1")
    store = SecretManagerRefreshTokenStore("proj", "s", client=fake)
    session = FakeSession(
        {"/oauth/oauth2/token": FakeResponse({"access_token": "a2", "refresh_token": "r2"})}
    )

    assert get_access_token(SETTINGS, store, session=session) == "a2"
    assert session.calls[0][2]["data"]["refresh_token"] == "r1"
    assert fake.added == [{"parent": "projects/proj/secrets/s", "payload": {"data": b"r2"}}]


def test_no_new_version_when_refresh_token_not_rotated():
    fake = FakeSecretClient("r1")
    store = SecretManagerRefreshTokenStore("proj", "s", client=fake)
    session = FakeSession({"/oauth/oauth2/token": FakeResponse({"access_token": "a2"})})
    get_access_token(SETTINGS, store, session=session)
    assert fake.added == []


class RotatingSecretClient(FakeSecretClient):
    """Secret store whose value changes while the caller is mid-refresh (a sibling rotated it)."""

    def __init__(self, first: str, then: str) -> None:
        super().__init__(first)
        self._then = then
        self._reads = 0

    def access_secret_version(self, request):
        result = super().access_secret_version(request)
        self._reads += 1
        if self._reads == 1:
            self.value = self._then  # the other function rotated it right after our read
        return result


def _rotating_token_endpoint(valid: str):
    def handler(_url, data):
        if data["refresh_token"] != valid:
            return FakeResponse({"error": "invalid_grant"}, 400)
        return FakeResponse({"access_token": "a3", "refresh_token": "r3"})

    return handler


def test_refresh_retries_once_with_the_token_a_sibling_function_just_rotated():
    fake = RotatingSecretClient("r1", "r2")
    store = SecretManagerRefreshTokenStore("proj", "s", client=fake)
    session = FakeSession({"/oauth/oauth2/token": _rotating_token_endpoint("r2")})

    assert get_access_token(SETTINGS, store, session=session) == "a3"
    assert [c[2]["data"]["refresh_token"] for c in session.calls] == ["r1", "r2"]
    assert fake.added[0]["payload"] == {"data": b"r3"}


def test_a_genuinely_bad_refresh_token_is_not_retried():
    fake = FakeSecretClient("r1")
    store = SecretManagerRefreshTokenStore("proj", "s", client=fake)
    session = FakeSession({"/oauth/oauth2/token": _rotating_token_endpoint("other")})

    with pytest.raises(TokenError):
        get_access_token(SETTINGS, store, session=session)
    assert len(session.calls) == 1 and fake.added == []


def test_a_second_rejection_after_the_retry_propagates():
    fake = RotatingSecretClient("r1", "r2")
    store = SecretManagerRefreshTokenStore("proj", "s", client=fake)
    session = FakeSession({"/oauth/oauth2/token": _rotating_token_endpoint("r9")})

    with pytest.raises(TokenError):
        get_access_token(SETTINGS, store, session=session)
    assert len(session.calls) == 2 and fake.added == []
