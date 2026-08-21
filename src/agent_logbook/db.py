"""agent-logbook: SQLite-backed long-term memory for AI assistants.

Design principles:
- Store distillations (structured rows), never transcripts.
- Never overwrite: supersession chains preserve history.
- Retrieval is budgeted: recall() never returns more than budget_tokens.
- Salience decays over time, reinforced on use.
- Contradiction detection happens at write time, not read time.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field

VALID_TYPES = ("fact", "decision", "task", "question", "note")
SALIENCE_DEFAULT = 1.0
SALIENCE_MAX = 5.0
SALIENCE_BUMP = 0.15  # added on each successful retrieval
DECAY_FACTOR = 0.98   # multiplied per decay() call (run daily or per-session)

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    type          TEXT NOT NULL CHECK(type IN ('fact','decision','task','question','note')),
    entity        TEXT,                -- what/who this is about (e.g. 'auth', 'db-choice')
    content       TEXT NOT NULL,       -- the distilled memory, one or two sentences
    status        TEXT DEFAULT 'open', -- for tasks/questions: open | done | dropped
    salience      REAL NOT NULL DEFAULT 1.0,
    created_at    INTEGER NOT NULL,    -- unix epoch seconds
    superseded_by INTEGER REFERENCES memories(id)
);

CREATE INDEX IF NOT EXISTS idx_memories_entity ON memories(entity);
CREATE INDEX IF NOT EXISTS idx_memories_live   ON memories(superseded_by) WHERE superseded_by IS NULL;

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, entity, content='memories', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, entity)
    VALUES (new.id, new.content, coalesce(new.entity, ''));
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, entity)
    VALUES ('delete', old.id, old.content, coalesce(old.entity, ''));
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content, entity ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, entity)
    VALUES ('delete', old.id, old.content, coalesce(old.entity, ''));
    INSERT INTO memories_fts(rowid, content, entity)
    VALUES (new.id, new.content, coalesce(new.entity, ''));
END;

CREATE TABLE IF NOT EXISTS metrics (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     INTEGER NOT NULL,
    op     TEXT NOT NULL CHECK(op IN ('recall','remember','supersede')),
    tokens INTEGER NOT NULL,
    rows   INTEGER NOT NULL
);
"""


@dataclass
class Memory:
    id: int
    type: str
    entity: str | None
    content: str
    status: str
    salience: float
    created_at: int
    superseded_by: int | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "entity": self.entity,
            "content": self.content,
            "status": self.status,
            "salience": round(self.salience, 3),
            "created_at": self.created_at,
        }


@dataclass
class RememberResult:
    id: int | None                           # None if blocked by conflict
    conflicts: list[Memory] = field(default_factory=list)
    written: bool = True


def estimate_tokens(text: str) -> int:
    """Cheap token estimate (~4 chars/token). Deliberately conservative."""
    return max(1, len(text) // 4)


def _log_metric(conn: sqlite3.Connection, op: str, tokens: int, rows: int) -> None:
    """Record one metrics row. Never let metrics logging break the caller."""
    try:
        conn.execute(
            "INSERT INTO metrics (ts, op, tokens, rows) VALUES (?,?,?,?)",
            (int(time.time()), op, tokens, rows),
        )
        conn.commit()
    except sqlite3.Error:
        pass


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


def _row_to_memory(row: sqlite3.Row) -> Memory:
    return Memory(
        id=row["id"], type=row["type"], entity=row["entity"],
        content=row["content"], status=row["status"],
        salience=row["salience"], created_at=row["created_at"],
        superseded_by=row["superseded_by"],
    )


def _fts_sanitize(query: str) -> str:
    """Turn free text into a safe FTS5 OR-query of quoted tokens."""
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    if not tokens:
        return ""
    # Quoted-token prefix queries: safe against FTS5 operators, and 'token'
    # matches 'tokens', 'deploy' matches 'deployment', etc.
    return " OR ".join(f'"{t}"*' for t in tokens)


# ---------------------------------------------------------------- write path

def remember(
    conn: sqlite3.Connection,
    type: str,
    content: str,
    entity: str | None = None,
    force: bool = False,
) -> RememberResult:
    """Write one memory. If a live memory exists for the same (type, entity),
    it is a potential contradiction: we refuse to write unless force=True,
    and return the conflicting rows so the caller (the model) can decide to
    supersede() instead, or confirm with the user.
    """
    if type not in VALID_TYPES:
        raise ValueError(f"type must be one of {VALID_TYPES}")
    content = content.strip()
    if not content:
        raise ValueError("content must be non-empty")

    conflicts: list[Memory] = []
    if entity:
        rows = conn.execute(
            """SELECT * FROM memories
               WHERE entity = ? AND type = ? AND superseded_by IS NULL
                 AND status != 'dropped'""",
            (entity, type),
        ).fetchall()
        conflicts = [_row_to_memory(r) for r in rows]

    if conflicts and not force:
        return RememberResult(id=None, conflicts=conflicts, written=False)

    cur = conn.execute(
        "INSERT INTO memories (type, entity, content, salience, created_at) VALUES (?,?,?,?,?)",
        (type, entity, content, SALIENCE_DEFAULT, int(time.time())),
    )
    conn.commit()
    _log_metric(conn, "remember", estimate_tokens(content), 1)
    return RememberResult(id=cur.lastrowid, conflicts=conflicts, written=True)


def supersede(conn: sqlite3.Connection, old_id: int, content: str) -> int:
    """Replace a memory via chain: old row is kept, marked superseded."""
    old = conn.execute("SELECT * FROM memories WHERE id = ?", (old_id,)).fetchone()
    if old is None:
        raise ValueError(f"no memory with id {old_id}")
    if old["superseded_by"] is not None:
        raise ValueError(f"memory {old_id} is already superseded by {old['superseded_by']}; supersede the head of the chain")
    cur = conn.execute(
        "INSERT INTO memories (type, entity, content, salience, created_at) VALUES (?,?,?,?,?)",
        (old["type"], old["entity"], content.strip(), max(old["salience"], SALIENCE_DEFAULT), int(time.time())),
    )
    new_id = cur.lastrowid
    conn.execute("UPDATE memories SET superseded_by = ? WHERE id = ?", (new_id, old_id))
    conn.commit()
    _log_metric(conn, "supersede", estimate_tokens(content.strip()), 1)
    return new_id


def set_status(conn: sqlite3.Connection, memory_id: int, status: str) -> None:
    if status not in ("open", "done", "dropped"):
        raise ValueError("status must be open | done | dropped")
    conn.execute("UPDATE memories SET status = ? WHERE id = ?", (status, memory_id))
    conn.commit()


# ----------------------------------------------------------------- read path

def recall(
    conn: sqlite3.Connection,
    query: str,
    budget_tokens: int = 1500,
    types: list[str] | None = None,
) -> list[Memory]:
    """Hybrid ranked retrieval within a token budget.

    Rank = bm25 relevance x salience. Only live (non-superseded, non-dropped)
    memories are eligible. Retrieved memories get a salience bump.
    """
    fts_query = _fts_sanitize(query)
    if not fts_query:
        _log_metric(conn, "recall", 0, 0)
        return []

    type_filter = ""
    params: list = [fts_query]
    if types:
        placeholders = ",".join("?" for _ in types)
        type_filter = f"AND m.type IN ({placeholders})"
        params.extend(types)

    rows = conn.execute(
        f"""SELECT m.*, bm25(memories_fts) AS rank
            FROM memories_fts f
            JOIN memories m ON m.id = f.rowid
            WHERE memories_fts MATCH ?
              AND m.superseded_by IS NULL
              AND m.status != 'dropped'
              {type_filter}
            ORDER BY bm25(memories_fts) * (1.0 / m.salience)
            LIMIT 50""",
        params,
    ).fetchall()

    selected: list[Memory] = []
    used = 0
    for row in rows:
        cost = estimate_tokens(row["content"])
        if used + cost > budget_tokens:
            continue
        used += cost
        selected.append(_row_to_memory(row))

    if selected:
        ids = [m.id for m in selected]
        conn.execute(
            f"""UPDATE memories
                SET salience = min(salience + ?, ?)
                WHERE id IN ({','.join('?' for _ in ids)})""",
            [SALIENCE_BUMP, SALIENCE_MAX, *ids],
        )
        conn.commit()
    _log_metric(conn, "recall", used, len(selected))
    return selected


def all_live(conn: sqlite3.Connection) -> list[Memory]:
    """All live (non-superseded, non-dropped) memories, newest first."""
    rows = conn.execute(
        """SELECT * FROM memories WHERE superseded_by IS NULL AND status != 'dropped'
           ORDER BY created_at DESC"""
    ).fetchall()
    return [_row_to_memory(r) for r in rows]


def list_open(conn: sqlite3.Connection, type: str | None = None) -> list[Memory]:
    """Open tasks and questions (or any one type), newest first."""
    if type:
        rows = conn.execute(
            """SELECT * FROM memories WHERE type = ? AND status = 'open'
               AND superseded_by IS NULL ORDER BY created_at DESC""",
            (type,),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT * FROM memories WHERE type IN ('task','question')
               AND status = 'open' AND superseded_by IS NULL
               ORDER BY created_at DESC""",
        ).fetchall()
    return [_row_to_memory(r) for r in rows]


def history(conn: sqlite3.Connection, memory_id: int) -> list[Memory]:
    """Full supersession chain (oldest -> newest) containing the given node."""
    # Rewind to the root of the chain first...
    row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
    if row is None:
        return []
    while True:
        prev = conn.execute(
            "SELECT * FROM memories WHERE superseded_by = ?", (row["id"],)
        ).fetchone()
        if prev is None:
            break
        row = prev
    # ...then walk forward along superseded_by pointers.
    chain: list[Memory] = []
    while row is not None:
        chain.append(_row_to_memory(row))
        nxt = row["superseded_by"]
        row = (
            conn.execute("SELECT * FROM memories WHERE id = ?", (nxt,)).fetchone()
            if nxt is not None else None
        )
    return chain


def decay(conn: sqlite3.Connection, factor: float = DECAY_FACTOR) -> int:
    """Apply salience decay to all live memories. Returns rows affected.
    Run once per session or per day."""
    cur = conn.execute(
        "UPDATE memories SET salience = max(salience * ?, 0.1) WHERE superseded_by IS NULL",
        (factor,),
    )
    conn.commit()
    return cur.rowcount


def stats(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """SELECT
             count(*) AS total,
             sum(CASE WHEN superseded_by IS NULL THEN 1 ELSE 0 END) AS live,
             sum(CASE WHEN type='task' AND status='open' THEN 1 ELSE 0 END) AS open_tasks,
             sum(CASE WHEN type='question' AND status='open' THEN 1 ELSE 0 END) AS open_questions
           FROM memories"""
    ).fetchone()
    result = dict(row)

    recall_row = conn.execute(
        "SELECT count(*) AS n, sum(tokens) AS total_tokens FROM metrics WHERE op='recall'"
    ).fetchone()
    recall_count = recall_row["n"] or 0
    total_tokens_served = recall_row["total_tokens"] or 0
    avg_tokens_per_recall = (total_tokens_served / recall_count) if recall_count else 0

    live_corpus_tokens = 0
    for r in conn.execute(
        "SELECT content FROM memories WHERE superseded_by IS NULL AND status != 'dropped'"
    ).fetchall():
        live_corpus_tokens += estimate_tokens(r["content"])

    savings_ratio = (
        round(live_corpus_tokens / avg_tokens_per_recall, 1) if avg_tokens_per_recall else None
    )

    result.update({
        "recall_count": recall_count,
        "avg_tokens_per_recall": avg_tokens_per_recall,
        "total_tokens_served": total_tokens_served,
        "live_corpus_tokens": live_corpus_tokens,
        "savings_ratio": savings_ratio,
    })
    return result
