"""Admin plane: the three read-only reporting APIs (docs/API_CONTRACT.md
§4-6) and the session-based `/admin/login` flow layered on top of ADR-009's
unchanged static bearer token (docs/decisions.md ADR-025/ADR-026).
"""

from __future__ import annotations

from prism.domain.entities import UsageSummary

ADMIN_TOKEN = "dev-admin-token"  # Settings.admin_token's default


def test_admin_usage_requires_auth(client):
    response = client.get("/admin/usage")
    assert response.status_code == 401


def test_admin_usage_with_bearer_token(client, fake_accounting):
    fake_accounting.seed_usage(
        UsageSummary(
            virtual_key="prism-sk-search-1a2b3c",
            period_from="2026-07",
            period_to="2026-07",
            requests=5,
            prompt_tokens=100,
            completion_tokens=50,
            cost_usd=0.01,
            cache_hits=2,
        )
    )
    response = client.get(
        "/admin/usage", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["key"] == "prism-sk-search-1a2b3c"
    assert body[0]["requests"] == 5


def test_admin_usage_single_key_not_found(client):
    response = client.get(
        "/admin/usage",
        params={"key": "nope"},
        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
    )
    assert response.status_code == 404


def test_admin_usage_wrong_token_rejected(client):
    response = client.get("/admin/usage", headers={"Authorization": "Bearer wrong"})
    assert response.status_code == 401


def test_admin_logs_and_cache_stats(client):
    response = client.get("/admin/logs", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert response.status_code == 200
    assert response.json() == []

    response = client.get(
        "/admin/cache/stats", headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
    )
    assert response.status_code == 200
    assert response.json()["hit_rate"] == 0.0


def test_admin_login_flow(client):
    unauthed = client.get("/admin/console", follow_redirects=False)
    assert unauthed.status_code in (302, 303)
    assert unauthed.headers["location"] == "/admin/login"

    wrong = client.post(
        "/admin/login", data={"token": "wrong"}, follow_redirects=False
    )
    assert wrong.status_code == 303
    assert "error=invalid_token" in wrong.headers["location"]

    right = client.post(
        "/admin/login", data={"token": ADMIN_TOKEN}, follow_redirects=False
    )
    assert right.status_code == 303
    assert right.headers["location"] == "/admin/console"

    # Session cookie now set on the client — the console renders without
    # needing the bearer header at all.
    console = client.get("/admin/console")
    assert console.status_code == 200
    assert "Admin console" in console.text
