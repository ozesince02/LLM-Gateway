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

    `retryable` (docs/decisions.md ADR-018) says whether the *same* provider
    is worth trying again with backoff, as opposed to moving straight to the
    next candidate in the alias's fallback chain. Set by whichever adapter
    raises this — only the adapter that made the call knows whether the
    failure looked transient (a timeout, a connection error, a generic 5xx)
    or a clear signal that this provider specifically won't succeed right
    now (429 rate-limited, 503 down) or has a data problem (malformed body).
    `ChatCompletionUseCase` is the only thing that reads this flag; if every
    candidate in the chain is exhausted, the last `UpstreamError` still
    surfaces as a gateway 502 exactly as before this flag existed."""

    def __init__(self, provider_name: str, message: str, *, retryable: bool = True):
        self.provider_name = provider_name
        self.retryable = retryable
        super().__init__(f"Upstream error from {provider_name}: {message}")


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


class DuplicateEmailError(PrismError):
    """Self-service registration (docs/decisions.md ADR-026) attempted with an
    email already tied to an existing `Account`."""

    def __init__(self, email: str):
        self.email = email
        super().__init__(f"An account already exists for {email!r}.")
