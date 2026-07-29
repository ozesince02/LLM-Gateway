"""Request bodies for self-service account registration and login
(docs/decisions.md ADR-026). Pydantic lives here, at the edge — not in the
domain (docs/decisions.md ADR-007).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: str
    password: str = Field(min_length=8)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: str
    password: str
