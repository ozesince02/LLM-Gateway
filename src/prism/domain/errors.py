"""Domain-level errors. These carry no HTTP knowledge (no status codes) — the
api/ layer maps each one to the documented (status, type, code) tuple from
docs/API_CONTRACT.md. Keeping HTTP concerns out of the domain is what lets
these exceptions be raised and asserted on in plain unit tests.
"""

from __future__ import annotations


class PrismError(Exception):
    """Base class for all domain errors Prism raises deliberately."""


class ConfigError(PrismError):
    """The loaded configuration/seed data is internally inconsistent
    (e.g. a model alias points at a provider that doesn't exist)."""


class UnknownModelError(PrismError):
    """The caller requested a model or alias the gateway doesn't recognize."""

    def __init__(self, model: str):
        self.model = model
        super().__init__(f"Unknown model or alias: {model!r}")


class UpstreamError(PrismError):
    """A provider call failed (non-2xx, timeout, or malformed response).
    Milestone 1 has no retry/failover yet (see docs/roadmap.md Milestone 3),
    so any upstream failure surfaces directly as a gateway error."""

    def __init__(self, provider_name: str, message: str):
        self.provider_name = provider_name
        super().__init__(f"Upstream error from {provider_name}: {message}")


class StreamingNotSupportedError(PrismError):
    """`"stream": true` is accepted by the wire format but not yet implemented
    (see docs/roadmap.md Milestone 3: Streaming & Reliability) — a deliberate,
    named gap rather than a silently buffered fake stream."""

    def __init__(self) -> None:
        super().__init__(
            "Streaming is not yet supported by this gateway (see docs/roadmap.md Milestone 3)."
        )


class AuthenticationError(PrismError):
    """The caller's virtual key is missing, unrecognized, or disabled. Never
    distinguishes "unknown key" from "disabled key" in the response body —
    that distinction is an enumeration oracle, not useful to a legitimate
    caller."""

    def __init__(self, message: str = "Invalid or missing virtual key."):
        super().__init__(message)


class ModelNotAllowedError(PrismError):
    """The caller's virtual key does not have `model` on its allowlist.
    Raised *before* alias resolution is attempted (docs/architecture.md's
    fixed check order) — a disallowed, nonexistent alias is rejected the same
    way as a disallowed, real one, so this response never confirms which
    aliases exist system-wide to a caller not entitled to use them."""

    def __init__(self, model: str):
        self.model = model
        super().__init__(f"Model {model!r} is not on this key's allowlist.")


class RateLimitExceededError(PrismError):
    """The virtual key exceeded its requests-per-minute limit (fixed-window
    count in Redis — see docs/decisions.md ADR-003/ADR-012)."""

    def __init__(self, virtual_key: str):
        self.virtual_key = virtual_key
        super().__init__(f"Rate limit exceeded for key {virtual_key!r}.")


class BudgetExceededError(PrismError):
    """The virtual key's monthly budget is exhausted (Redis fast-path check,
    Postgres durable truth — docs/decisions.md ADR-002/ADR-003)."""

    def __init__(self, virtual_key: str, monthly_budget_usd: float):
        self.virtual_key = virtual_key
        self.monthly_budget_usd = monthly_budget_usd
        super().__init__(
            f"Monthly budget of ${monthly_budget_usd:.2f} exhausted for key {virtual_key!r}."
        )
