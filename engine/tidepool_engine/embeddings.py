"""SPEC.md §5.1 Tier 2 v1 scope: real embeddings-based content analysis
("co-occurrence graph + on-device embeddings"). Deliberately tabled
earlier in this project (see CLAUDE.md), not deferred -- this is that
work, sequenced after other build-order items by explicit choice, not
because the spec treats it as lower priority.

`clustering.py`'s title/domain heuristic (`_content_similarity_weight`)
is a real, structural stand-in for this, not a placeholder: two pages
about the same thing that share no words or domain (e.g. "Best cast iron
skillets" vs. "How to season carbon steel pans") are invisible to it.
This module gives `clustering.py` a third signal -- real semantic
similarity between two tabs' extracted page text -- that catches exactly
that gap. The title/domain heuristic stays as a fallback, not replaced:
a target with no embedding yet (extraction failed, or the periodic pass
hasn't run) still gets *some* content signal.

**Library: `fastembed`** (Qdrant's ONNX-runtime-based embedding
library). Chosen over `sentence-transformers` specifically to avoid a
`torch` dependency (hundreds of MB, GPU-oriented) for a desktop app that
needs to run this locally and, eventually, ship it bundled -- `fastembed`
is built for exactly this "small local embedding for search/clustering"
use case. Default model (`BAAI/bge-small-en-v1.5`, 384-dim) used as-is:
a starting choice, not a measured one, same spirit as every other
constant in this engine. This is the engine's first real runtime
dependency (previously zero, by design) -- see CLAUDE.md for the
tradeoff this represents against the "entirely local" positioning: local
model over an external API call specifically because raw page text is
the most sensitive data type this product would ever touch.

**Raw page text is never stored durably.** It lands in
`pending_embedding_text` (db.py) only until the next periodic embeddings
pass (`main.py`'s `_embeddings_loop`, every 5 minutes) computes a vector
from it and deletes the row -- see that table's schema comment. Only the
embedding itself persists long-term in `target_embeddings`, and a fixed
384-dim vector isn't practically reversible to the original text.

**Computed out-of-band, off the asyncio event loop thread.** Model
inference is real CPU work, not the "fast local disk I/O" `bridge.py`'s
existing blocking-sqlite3-is-fine reasoning covers -- doing it inline in
`handle_event` would stall every other concurrent client message for the
duration of one embed call. `queue_pending_text` (called from
`handle_event`) only ever does the cheap part: hash the text, stage it.
The actual model call happens in `main.py`'s `_embeddings_loop`, via
`loop.run_in_executor`, keeping the event loop responsive. This module's
own functions don't manage threading themselves -- `process_pending`
takes an `embed_fn` parameter so the caller controls exactly where that
call runs.

**Injectable embedder, real model import deferred.** `default_embed_text`
imports `fastembed` inside itself, not at module top level, so
`import tidepool_engine.embeddings` (and therefore this whole test
suite's collection step) doesn't hard-fail if `fastembed` isn't
installed/importable in a given environment -- same "report what's real,
don't fake it, don't break on what's missing" pattern `resource_cost.py`
already establishes for a sensor that doesn't exist yet. Every test
injects a small deterministic fake `embed_fn` instead -- no network
calls, no model downloads, ever, in this test suite.

**Tab-only.** Matches the existing `kind = 'tab'` restriction already
applied in `clustering.cluster_ungrouped_targets` -- apps/files have no
page text or Chrome tab-group concept for this to feed into.

**Known, stated limitation, not solved here**: swapping the embedding
model later would silently mix incompatible-dimension vectors between
old and new `target_embeddings` rows, since `content_hash` isn't keyed
to a model version. No `model_version` guard column for v1 -- clearing
`target_embeddings` by hand is the fix if the model ever changes, not
something this code needs to handle automatically yet with only one
model ever in play.
"""

from __future__ import annotations

import array
import hashlib
import math
import sqlite3
from typing import Callable, Optional

from . import db

# How similar (cosine) two tabs' embeddings must be before this signal
# contributes anything at all -- below this, two pages just aren't
# confidently related enough to say so from content alone. Starting
# guess, not a measured value, same spirit as every other threshold in
# this engine -- tune once there's real usage to check it against.
EMBEDDING_SIMILARITY_MIN_COSINE = 0.6


def _content_hash(page_text: str) -> str:
    return hashlib.sha256(page_text.encode("utf-8")).hexdigest()


def _pack(vector: list[float]) -> bytes:
    return array.array("f", vector).tobytes()


def _unpack(blob: bytes) -> list[float]:
    values = array.array("f")
    values.frombytes(blob)
    return list(values)


def queue_pending_text(conn: sqlite3.Connection, profile_id: str, target_id: str, page_text: str) -> None:
    """Called from bridge.py's handle_event for a real focus event that
    carried extracted page text. Cheap and synchronous -- hashes the
    text and stages it for the next embeddings pass, never touches the
    model. No-ops if this exact content has already been embedded for
    this target (the content-hash cache -- see module docstring), so a
    tab revisited without its content changing doesn't keep re-queuing
    the same text on every focus.
    """
    content_hash = _content_hash(page_text)

    current = conn.execute(
        "SELECT content_hash FROM target_embeddings WHERE profile_id = ? AND target_id = ?",
        (profile_id, target_id),
    ).fetchone()
    if current is not None and current[0] == content_hash:
        return

    now = db.now_ms()
    conn.execute(
        """
        INSERT INTO pending_embedding_text (profile_id, target_id, content_hash, page_text, received_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(profile_id, target_id)
        DO UPDATE SET content_hash = excluded.content_hash, page_text = excluded.page_text, received_at = excluded.received_at
        """,
        (profile_id, target_id, content_hash, page_text, now),
    )
    conn.commit()


def pending_targets(
    conn: sqlite3.Connection, profile_id: str, limit: Optional[int] = None
) -> list[tuple[str, str, str]]:
    """Staged (target_id, content_hash, page_text) rows awaiting
    embedding, oldest first -- what `main.py`'s `_embeddings_loop` reads
    on each pass.
    """
    query = (
        "SELECT target_id, content_hash, page_text FROM pending_embedding_text "
        "WHERE profile_id = ? ORDER BY received_at ASC"
    )
    params: tuple = (profile_id,)
    if limit is not None:
        query += " LIMIT ?"
        params = (profile_id, limit)
    return conn.execute(query, params).fetchall()


def store_embedding(
    conn: sqlite3.Connection, profile_id: str, target_id: str, content_hash: str, vector: list[float]
) -> None:
    """Persists a computed embedding and clears the staged raw text that
    produced it -- the raw text's job is done the moment this is called.
    """
    now = db.now_ms()
    conn.execute(
        """
        INSERT INTO target_embeddings (profile_id, target_id, content_hash, embedding, computed_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(profile_id, target_id)
        DO UPDATE SET content_hash = excluded.content_hash, embedding = excluded.embedding, computed_at = excluded.computed_at
        """,
        (profile_id, target_id, content_hash, _pack(vector), now),
    )
    conn.execute(
        "DELETE FROM pending_embedding_text WHERE profile_id = ? AND target_id = ?", (profile_id, target_id)
    )
    conn.commit()


def process_pending(
    conn: sqlite3.Connection, profile_id: str, embed_fn: Callable[[str], list[float]], limit: Optional[int] = None
) -> int:
    """Synchronous convenience wrapper around
    queue-read -> embed -> store, for callers with no event loop to keep
    responsive -- tests, chiefly, which always pass a fast deterministic
    fake `embed_fn` here (never the real model). `main.py`'s real
    `_embeddings_loop` does NOT call this directly: it needs to `await
    loop.run_in_executor(...)` between each item (see that loop's own
    doc comment for why), which this synchronous, plain-`embed_fn`
    signature can't express -- so it hand-rolls the same
    read/embed/store sequence with an `await` per item instead. Both
    paths call the same underlying `pending_targets`/`store_embedding`
    primitives, so they can't disagree about the actual embed/store
    logic, only about how the model call is scheduled. Returns how many
    were processed.
    """
    processed = 0
    for target_id, content_hash, page_text in pending_targets(conn, profile_id, limit=limit):
        vector = embed_fn(page_text)
        store_embedding(conn, profile_id, target_id, content_hash, vector)
        processed += 1
    return processed


_model = None


def default_embed_text(text: str) -> list[float]:
    """The real embedder -- lazily loads and reuses one `fastembed`
    model instance for the life of the process ("cached... pay once"
    per SPEC.md's own framing, applied to the model itself as well as
    per-text results). `import fastembed` is deliberately inside this
    function, not at module top level -- see the module docstring for
    why.
    """
    global _model
    if _model is None:
        from fastembed import TextEmbedding

        _model = TextEmbedding()
    (vector,) = _model.embed([text])
    return list(vector)


def get_embeddings_for_targets(
    conn: sqlite3.Connection, profile_id: str, target_ids: list[str]
) -> dict[str, list[float]]:
    """Batch fetch for `clustering.py`'s O(n) prefetch, mirroring how it
    already batch-fetches `edges` once before its O(n^2) pairwise loop
    rather than querying per-pair. A target with no row yet (extraction
    failed, or the periodic pass hasn't caught up) is simply absent from
    the result -- callers treat that as "no signal", not an error.
    """
    if not target_ids:
        return {}
    placeholders = ",".join("?" * len(target_ids))
    rows = conn.execute(
        f"SELECT target_id, embedding FROM target_embeddings WHERE profile_id = ? AND target_id IN ({placeholders})",
        (profile_id, *target_ids),
    ).fetchall()
    return {target_id: _unpack(blob) for target_id, blob in rows}


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Pure stdlib `math`, no numpy dependency for this comparison --
    keeps storage/retrieval/comparison decoupled from whatever library
    actually produces the vectors. Returns 0.0 for a zero-length vector
    (rather than dividing by zero) -- shouldn't happen with a real
    model's output, but this is a pure function with no way to assume
    that of its inputs.
    """
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)
