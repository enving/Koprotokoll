import pytest


@pytest.fixture(autouse=True)
def _isolated_keychain(monkeypatch):
    """Tests duerfen nie den echten macOS-Schluesselbund lesen/schreiben (01.12.)."""
    from koprotokoll import auth
    monkeypatch.setattr(auth, "keychain_key", lambda: "kp_testkeychain0000000000000000000000")
    monkeypatch.setattr(auth, "_write_keychain", lambda key: None)
