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
