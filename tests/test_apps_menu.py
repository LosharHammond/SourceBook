import httpx
from sourcebook import sso


def test_partial_registry_keeps_four_correct_destinations(monkeypatch):
    monkeypatch.delenv("SOURCEBOOK_OFFLINE", raising=False)
    monkeypatch.setattr(sso, "_apps_cache", {"at": 0.0, "apps": []})
    stale = {"client_id": "heimdall", "name": "Kenuxa Heimdall", "home_url": "https://kenuxa-heimdall.onrender.com"}
    monkeypatch.setattr(sso.httpx, "get", lambda *a, **kw: httpx.Response(200, json=[stale, stale]))
    apps = sso.kenuxa_apps()
    assert [a["client_id"] for a in apps] == ["accounts", "bask", "heimdall", "sourcebook"]
    assert [a["home_url"] for a in apps] == [
        "https://kenuxaaccounts.vercel.app", "https://kenuxabask.vercel.app",
        "https://kenuxa-heimdall.vercel.app", "https://kenuxa-sourcebook.vercel.app"]


def test_offline_menu_and_sign_in_use_the_real_accounts_address(monkeypatch):
    monkeypatch.setenv("SOURCEBOOK_OFFLINE", "1")
    monkeypatch.setattr(sso, "_apps_cache", {"at": 0.0, "apps": []})
    assert len(sso.kenuxa_apps()) == 4
    session = {}
    monkeypatch.delenv("KENUXA_ACCOUNTS_URL", raising=False)
    assert sso.start("kenuxa", "https://kenuxa-sourcebook.vercel.app/auth/callback", session, "/").startswith(
        "https://kenuxaaccounts.vercel.app/authorize?")
