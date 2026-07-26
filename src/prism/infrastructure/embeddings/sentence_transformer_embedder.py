"""The real `EmbeddingPort` implementation: wraps a `SentenceTransformer`
loaded once at startup (`api.app`'s lifespan) and shared by every request.

`SentenceTransformer.encode` is synchronous and CPU-bound — running it
directly on the event loop thread would stall every other in-flight request
for the duration of one inference call. `loop.run_in_executor` offloads it to
a thread pool instead (docs/decisions.md ADR-001), the same pattern the rest
of the codebase reserves for the one CPU-bound piece of this gateway.
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import Executor

from sentence_transformers import SentenceTransformer

from prism.observability.metrics import EMBEDDING_DURATION_SECONDS


class SentenceTransformerEmbedder:
    def __init__(self, model: SentenceTransformer, *, executor: Executor | None = None):
        self._model = model
        # None -> asyncio's default executor (a shared ThreadPoolExecutor);
        # explicit only so a caller can hand in a dedicated pool if embedding
        # load ever needs isolating from other thread-offloaded work.
        self._executor = executor

    async def embed(self, text: str) -> tuple[float, ...]:
        loop = asyncio.get_running_loop()
        started = time.monotonic()
        try:
            vector = await loop.run_in_executor(self._executor, self._encode, text)
        finally:
            EMBEDDING_DURATION_SECONDS.observe(time.monotonic() - started)
        return tuple(float(x) for x in vector)

    def _encode(self, text: str):
        # normalize_embeddings=False: domain.cache.cosine_similarity already
        # normalizes by each vector's own magnitude, so pre-normalizing here
        # would be redundant, not incorrect — left off to keep this adapter
        # from silently depending on an assumption the pure function doesn't
        # actually make.
        return self._model.encode(text, convert_to_numpy=True)


__all__ = ["SentenceTransformerEmbedder"]
