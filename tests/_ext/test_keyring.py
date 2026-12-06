from unittest import mock

import pytest

from mopidy_spotify._ext import keyring


class MemoryBackend:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, *, service_name: str, username: str) -> str | None:
        return self.values.get((service_name, username))

    def set_password(self, *, service_name: str, username: str, password: str) -> None:
        self.values[service_name, username] = password

    def delete_password(self, *, service_name: str, username: str) -> None:
        del self.values[service_name, username]


@pytest.fixture(params=["memory", "system"])
def store(request: pytest.FixtureRequest):
    if request.param == "memory":
        yield keyring.memory()
        return
    with mock.patch.dict("sys.modules", {"keyring": MemoryBackend()}):
        yield keyring.system("example-extension")


def test_store_contract(store: keyring.Store):
    assert store.load("secret-id") is None

    store.save("secret-id", "first-secret")
    assert store.load("secret-id") == "first-secret"

    store.save("secret-id", "second-secret")
    assert store.load("secret-id") == "second-secret"

    store.clear("secret-id")
    assert store.load("secret-id") is None
    store.clear("secret-id")


def test_system_save_trusts_backend_without_readback():
    backend = mock.Mock()
    backend.get_password.side_effect = AssertionError("save must not read")
    with mock.patch.dict("sys.modules", {"keyring": backend}):
        store = keyring.system("service")

    value = "secret-value"
    store.save("secret-id", value)

    backend.set_password.assert_called_once_with(
        service_name="service", username="secret-id", password=value
    )
    backend.get_password.assert_not_called()


@pytest.mark.parametrize("operation", ["load", "save", "clear"])
def test_system_store_wraps_backend_errors(operation: str):
    backend = mock.Mock()
    method_name = {
        "load": "get_password",
        "save": "set_password",
        "clear": "get_password",
    }[operation]
    getattr(backend, method_name).side_effect = RuntimeError("backend failed")

    with mock.patch.dict("sys.modules", {"keyring": backend}):
        store = keyring.system("service")
    with pytest.raises(keyring.Error):
        getattr(store, operation)(
            "username",
            *("secret",) if operation == "save" else (),
        )


def test_system_store_reports_unavailable_backend():
    with (
        mock.patch.dict("sys.modules", {"keyring": None}),
        pytest.raises(keyring.UnavailableError, match="unavailable"),
    ):
        keyring.system("service")
