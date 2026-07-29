"""Password hashing for self-service accounts (docs/decisions.md ADR-026).
Infrastructure-only, per ADR-007 — domain/application never import `bcrypt`
directly, only this module's plain string-in, string-out functions.

bcrypt over argon2id: bcrypt has no extra native-library build step (relevant
for the Docker image already paying a real build-time cost for
sentence-transformers/torch, ADR-004), and its fixed ~60ms-per-hash cost is
more than adequate for a capstone's traffic volume. argon2id is the stronger
choice for a real production system; that tradeoff is written up in
docs/interview_questions.md rather than silently decided.
"""

from __future__ import annotations

import bcrypt


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
