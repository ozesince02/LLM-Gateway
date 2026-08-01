"""Self-service registration/login/logout and the tenant dashboard's key
management (docs/decisions.md ADR-026) — session-cookie authenticated,
entirely separate from the data-plane's virtual-key bearer auth and the
admin plane's static token.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

CHAT_BODY = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}


def _register(client, email="new-team@example.com", password="password123"):
    return client.post(
        "/auth/register", data={"email": email, "password": password}, follow_redirects=False
    )


def test_register_creates_account_and_first_key_immediately_usable(client):
    response = _register(client)
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"

    refresh = client.get("/dashboard/refresh")
    assert refresh.status_code == 200
    keys = refresh.json()["keys"]
    assert len(keys) == 1

    chat = client.post(
        "/v1/chat/completions", json=CHAT_BODY, headers={"Authorization": f"Bearer {keys[0]}"}
    )
    assert chat.status_code == 200


def test_duplicate_email_registration_rejected(client):
    _register(client, email="dupe@example.com")
    second = _register(client, email="dupe@example.com")
    assert second.status_code == 303
    assert "error=duplicate_email" in second.headers["location"]


def test_weak_password_rejected(client):
    response = client.post(
        "/auth/register",
        data={"email": "weak@example.com", "password": "short"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "error=weak_password" in response.headers["location"]


def test_login_and_logout(client):
    _register(client, email="loginflow@example.com")
    client.post("/auth/logout", follow_redirects=False)

    unauthed = client.get("/dashboard", follow_redirects=False)
    assert unauthed.status_code == 303
    assert unauthed.headers["location"] == "/login"

    wrong = client.post(
        "/auth/login",
        data={"email": "loginflow@example.com", "password": "wrong-password"},
        follow_redirects=False,
    )
    assert "error=invalid_credentials" in wrong.headers["location"]

    right = client.post(
        "/auth/login",
        data={"email": "loginflow@example.com", "password": "password123"},
        follow_redirects=False,
    )
    assert right.status_code == 303
    assert right.headers["location"] == "/dashboard"
    assert client.get("/dashboard/refresh").status_code == 200


def test_dashboard_is_scoped_to_the_signed_in_account(client):
    _register(client, email="account-a@example.com")
    other = TestClient(client.app)
    other.post(
        "/auth/register",
        data={"email": "account-b@example.com", "password": "password123"},
    )

    a_keys = set(client.get("/dashboard/refresh").json()["keys"])
    b_keys = set(other.get("/dashboard/refresh").json()["keys"])
    assert a_keys.isdisjoint(b_keys)
    assert len(a_keys) == 1
    assert len(b_keys) == 1


def test_create_rotate_and_disable_key(client):
    _register(client, email="keymgmt@example.com")
    first_key = client.get("/dashboard/refresh").json()["keys"][0]

    created = client.post("/dashboard/keys", follow_redirects=False)
    assert created.status_code == 303
    keys_after_create = client.get("/dashboard/refresh").json()["keys"]
    assert len(keys_after_create) == 2

    rotated = client.post(f"/dashboard/keys/{first_key}/rotate", follow_redirects=False)
    assert rotated.status_code == 303
    keys_after_rotate = client.get("/dashboard/refresh").json()["keys"]
    # The rotated-out key stays visible in the account's own key history
    # (disabled, not deleted) — one more row than before, not a replacement.
    assert len(keys_after_rotate) == 3
    assert first_key in keys_after_rotate

    old_key_rejected = client.post(
        "/v1/chat/completions", json=CHAT_BODY, headers={"Authorization": f"Bearer {first_key}"}
    )
    assert old_key_rejected.status_code == 401

    new_key = next(k for k in keys_after_rotate if k not in keys_after_create)
    new_key_works = client.post(
        "/v1/chat/completions", json=CHAT_BODY, headers={"Authorization": f"Bearer {new_key}"}
    )
    assert new_key_works.status_code == 200

    disabled = client.post(f"/dashboard/keys/{new_key}/disable", follow_redirects=False)
    assert disabled.status_code == 303
    disabled_rejected = client.post(
        "/v1/chat/completions", json=CHAT_BODY, headers={"Authorization": f"Bearer {new_key}"}
    )
    assert disabled_rejected.status_code == 401


def test_cannot_rotate_or_disable_a_key_owned_by_another_account(client, auth_headers):
    _register(client, email="attacker@example.com")
    # `auth_headers`' VALID_KEY (tests/integration/conftest.py) belongs to no
    # account (a seeded demo tenant) — must not be manageable via the
    # self-service dashboard.
    seeded_key = auth_headers["Authorization"].removeprefix("Bearer ")
    response = client.post(f"/dashboard/keys/{seeded_key}/disable", follow_redirects=False)
    assert response.status_code == 404


def test_dashboard_requires_session(client):
    response = client.get("/dashboard/refresh")
    assert response.status_code == 401
