"""Self-service accounts and tenant-owned key management (docs/decisions.md
ADR-026, Milestone 5) — the dashboard's equivalent of `VirtualKeyRepository`,
kept as its own module rather than folded into `repositories.py` because it
serves a genuinely different concern: interactive account signup and
self-service key CRUD, not the write-once-per-request accounting path
`PostgresAccountingRepository` implements `AccountingPort` for.

Not part of `application/ports.py` for the same reason as the admin
reporting queries in `repositories.py` (ADR-025): nothing here is called
through `ChatCompletionUseCase`, so there is no port to satisfy.
"""

from __future__ import annotations

import secrets
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from prism.domain.entities import (
    Account,
    RateLimit,
    SemanticCacheConfig,
    VirtualKey,
)
from prism.domain.errors import DuplicateEmailError
from prism.infrastructure.db.models import AccountModel, VirtualKeyModel

# Default tier for every self-service key, whether it's a registration's
# first key or a later "+ New virtual key" (docs/decisions.md ADR-026 point
# 6: the pricing page is static marketing copy, not enforced — every
# self-registered key gets this same shape regardless of which pricing card
# a visitor read). Matches the seeded `free-tier` tenant's shape.
DEFAULT_MONTHLY_BUDGET_USD = 5.0
DEFAULT_RATE_LIMIT = RateLimit(requests_per_minute=10, tokens_per_minute=20000)
DEFAULT_MODEL_ALLOWLIST = ("fast", "smart", "auto")
DEFAULT_SEMANTIC_CACHE = SemanticCacheConfig(enabled=True, similarity_threshold=0.85)


def generate_virtual_key(seed: str) -> str:
    """`prism-sk-{slug}-{random suffix}`, matching data/seed_keys.json's own
    naming convention. `seed` is typically the account's email local-part —
    purely cosmetic, never parsed back out."""
    slug = "".join(ch for ch in seed.lower() if ch.isalnum())[:12] or "team"
    return f"prism-sk-{slug}-{secrets.token_hex(4)}"


def _virtual_key_entity(row: VirtualKeyModel) -> VirtualKey:
    """Inverse of the construction in `VirtualKeyRepository.upsert_all` —
    needed here because, unlike seed sync, self-service keys are read back
    from Postgres (for the dashboard) rather than only ever written."""
    return VirtualKey(
        virtual_key=row.virtual_key,
        team=row.team,
        monthly_budget_usd=float(row.monthly_budget_usd),
        rate_limit=RateLimit(requests_per_minute=row.rate_limit_rpm),
        model_allowlist=tuple(row.model_allowlist),
        semantic_cache=SemanticCacheConfig(
            enabled=row.cache_enabled,
            similarity_threshold=(
                float(row.cache_threshold) if row.cache_threshold is not None else None
            ),
        ),
        status=row.status,
        created_at=row.created_at,
        account_id=row.account_id,
    )


def _account_entity(row: AccountModel) -> Account:
    return Account(
        id=row.id, email=row.email, password_hash=row.password_hash, created_at=row.created_at
    )


class AccountRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self._session_factory = session_factory

    async def create_account(self, *, email: str, password_hash: str) -> Account:
        async with self._session_factory() as session:
            model = AccountModel(email=email, password_hash=password_hash)
            session.add(model)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise DuplicateEmailError(email) from exc
            await session.refresh(model)
            return _account_entity(model)

    async def get_account_by_email(self, email: str) -> Account | None:
        async with self._session_factory() as session:
            result = await session.execute(
                select(AccountModel).where(AccountModel.email == email)
            )
            row = result.scalar_one_or_none()
            return _account_entity(row) if row else None

    async def get_account_by_id(self, account_id: int) -> Account | None:
        async with self._session_factory() as session:
            row = await session.get(AccountModel, account_id)
            return _account_entity(row) if row else None

    async def create_virtual_key_for_account(
        self, *, account_id: int, key: VirtualKey
    ) -> VirtualKey:
        async with self._session_factory() as session:
            session.add(
                VirtualKeyModel(
                    virtual_key=key.virtual_key,
                    team=key.team,
                    monthly_budget_usd=Decimal(str(key.monthly_budget_usd)),
                    rate_limit_rpm=key.rate_limit.requests_per_minute,
                    model_allowlist=list(key.model_allowlist),
                    cache_enabled=key.semantic_cache.enabled,
                    cache_threshold=(
                        Decimal(str(key.semantic_cache.similarity_threshold))
                        if key.semantic_cache.similarity_threshold is not None
                        else None
                    ),
                    status=key.status,
                    account_id=account_id,
                )
            )
            await session.commit()
            return key

    async def list_keys_for_account(self, account_id: int) -> list[VirtualKey]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(VirtualKeyModel)
                .where(VirtualKeyModel.account_id == account_id)
                .order_by(VirtualKeyModel.created_at.asc())
            )
            return [_virtual_key_entity(row) for row in result.scalars().all()]

    async def list_all_self_service_keys(self) -> list[VirtualKey]:
        """Every virtual key ever created through `/register`/`/dashboard/keys`
        (`account_id IS NOT NULL`), across every account, active and
        disabled alike — used only at gateway startup to warm
        `app.state.virtual_keys` with self-service keys created in a
        *previous* process lifetime, symmetric with how
        `VirtualKeyRepository.upsert_all` seeds the dict from
        `seed_keys.json`. Callers are responsible for filtering to
        `status == "active"` before admitting a key on the data plane — see
        `api.app`'s lifespan."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(VirtualKeyModel).where(VirtualKeyModel.account_id.is_not(None))
            )
            return [_virtual_key_entity(row) for row in result.scalars().all()]

    async def get_owned_key(self, *, account_id: int, virtual_key: str) -> VirtualKey | None:
        """`None` both when the key doesn't exist and when it exists but
        belongs to a different account — same "don't distinguish the
        rejection reason" posture as the data-plane's own auth (ADR-026),
        here to avoid leaking whether a given key string belongs to *someone
        else's* account."""
        async with self._session_factory() as session:
            result = await session.execute(
                select(VirtualKeyModel).where(
                    VirtualKeyModel.virtual_key == virtual_key,
                    VirtualKeyModel.account_id == account_id,
                )
            )
            row = result.scalar_one_or_none()
            return _virtual_key_entity(row) if row else None

    async def disable_key(self, *, account_id: int, virtual_key: str) -> bool:
        async with self._session_factory() as session:
            result = await session.execute(
                select(VirtualKeyModel).where(
                    VirtualKeyModel.virtual_key == virtual_key,
                    VirtualKeyModel.account_id == account_id,
                )
            )
            row = result.scalar_one_or_none()
            if row is None:
                return False
            row.status = "disabled"
            await session.commit()
            return True

    async def rotate_key(self, *, account_id: int, virtual_key: str) -> VirtualKey | None:
        """Issues a brand-new key value and disables the old one
        (docs/decisions.md ADR-026 point 4) rather than mutating the
        existing row's identifier in place — `virtual_key` is a foreign key
        elsewhere (usage_records/request_log/cache_entries), so the old
        identifier must keep existing, just stop authenticating."""
        old = await self.get_owned_key(account_id=account_id, virtual_key=virtual_key)
        if old is None:
            return None
        await self.disable_key(account_id=account_id, virtual_key=virtual_key)
        new_key = VirtualKey(
            virtual_key=generate_virtual_key(old.team),
            team=old.team,
            monthly_budget_usd=old.monthly_budget_usd,
            rate_limit=old.rate_limit,
            model_allowlist=old.model_allowlist,
            semantic_cache=old.semantic_cache,
            account_id=account_id,
        )
        return await self.create_virtual_key_for_account(account_id=account_id, key=new_key)
