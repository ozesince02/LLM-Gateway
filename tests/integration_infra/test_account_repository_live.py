"""Real-Postgres proof of the self-service account/key-ownership behavior
(docs/decisions.md ADR-026) that a fake can't actually exercise: the unique
email constraint, and that key ownership scoping is a real database
constraint, not just an in-memory convention.
"""

from __future__ import annotations

import uuid

import pytest

from prism.domain.entities import RateLimit, SemanticCacheConfig, VirtualKey
from prism.domain.errors import DuplicateEmailError
from prism.infrastructure.db.account_repository import AccountRepository, generate_virtual_key

pytestmark = pytest.mark.integration_infra


def _email() -> str:
    return f"acct-{uuid.uuid4().hex[:12]}@example.com"


def _key(team: str) -> VirtualKey:
    return VirtualKey(
        virtual_key=generate_virtual_key(team),
        team=team,
        monthly_budget_usd=5.0,
        rate_limit=RateLimit(requests_per_minute=10),
        model_allowlist=("fast",),
        semantic_cache=SemanticCacheConfig(enabled=False),
    )


async def test_duplicate_email_is_rejected(session_factory):
    repo = AccountRepository(session_factory)
    email = _email()
    await repo.create_account(email=email, password_hash="hash-a")

    with pytest.raises(DuplicateEmailError):
        await repo.create_account(email=email, password_hash="hash-b")


async def test_key_ownership_is_scoped_per_account(session_factory):
    repo = AccountRepository(session_factory)
    account_a = await repo.create_account(email=_email(), password_hash="hash")
    account_b = await repo.create_account(email=_email(), password_hash="hash")

    key_a = _key("team-a")
    await repo.create_virtual_key_for_account(account_id=account_a.id, key=key_a)

    assert [k.virtual_key for k in await repo.list_keys_for_account(account_a.id)] == [
        key_a.virtual_key
    ]
    assert await repo.list_keys_for_account(account_b.id) == []
    assert (
        await repo.get_owned_key(account_id=account_b.id, virtual_key=key_a.virtual_key) is None
    )
    assert (
        await repo.get_owned_key(account_id=account_a.id, virtual_key=key_a.virtual_key)
        is not None
    )


async def test_rotate_disables_old_key_and_issues_a_new_one(session_factory):
    repo = AccountRepository(session_factory)
    account = await repo.create_account(email=_email(), password_hash="hash")
    original = _key("rotate-team")
    await repo.create_virtual_key_for_account(account_id=account.id, key=original)

    rotated = await repo.rotate_key(account_id=account.id, virtual_key=original.virtual_key)

    assert rotated is not None
    assert rotated.virtual_key != original.virtual_key
    assert rotated.model_allowlist == original.model_allowlist

    old = await repo.get_owned_key(account_id=account.id, virtual_key=original.virtual_key)
    assert old is not None
    assert old.status == "disabled"

    new = await repo.get_owned_key(account_id=account.id, virtual_key=rotated.virtual_key)
    assert new is not None
    assert new.status == "active"


async def test_disable_key_not_owned_by_account_returns_false(session_factory):
    repo = AccountRepository(session_factory)
    account_a = await repo.create_account(email=_email(), password_hash="hash")
    account_b = await repo.create_account(email=_email(), password_hash="hash")
    key_a = _key("owner-team")
    await repo.create_virtual_key_for_account(account_id=account_a.id, key=key_a)

    assert (
        await repo.disable_key(account_id=account_b.id, virtual_key=key_a.virtual_key) is False
    )
    assert await repo.disable_key(account_id=account_a.id, virtual_key=key_a.virtual_key) is True
