"""Handle-addressed store for built Graphify graphs, after mcpstate's handle pattern.

The MCP protocol is stateless; a stateful server mints an opaque handle from one
tool call and the model passes it back as an ordinary argument. Here a handle
(``graph_<8 chars>``) names "the knowledge graph built from one GitHub
repository". The store itself is one SQLite file — no external dependency.
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HANDLE_PREFIX = "graph_"


@dataclass(frozen=True)
class GraphRecord:
    handle: str
    owner: str
    repo: str
    repo_dir: str
    graph_path: str
    commit: str
    built_at: float  # unix seconds
    mirrored: bool = False  # bundle + graph.json of this record are in the S3 mirror
    last_used: float = 0.0  # unix seconds; LRU order for local repo-dir eviction


class StoreError(Exception):
    """A failure reported to the caller as a tool error. The message is user-facing."""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS graphs (
            handle     TEXT PRIMARY KEY,
            owner      TEXT NOT NULL,
            repo       TEXT NOT NULL,
            repo_dir   TEXT NOT NULL,
            graph_path TEXT NOT NULL,
            "commit"   TEXT NOT NULL,
            built_at   REAL NOT NULL,
            mirrored   INTEGER NOT NULL DEFAULT 0,
            last_used  REAL NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_graphs_owner_repo ON graphs(owner, repo)")
    return conn


class GraphStore:
    def __init__(self, db_path: Path) -> None:
        self._conn = _connect(db_path)
        self._conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def mint_handle() -> str:
        return HANDLE_PREFIX + secrets.token_hex(4)

    def put(self, record: GraphRecord) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO graphs
                    (handle, owner, repo, repo_dir, graph_path, "commit", built_at, mirrored, last_used)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.handle,
                    record.owner,
                    record.repo,
                    record.repo_dir,
                    record.graph_path,
                    record.commit,
                    record.built_at,
                    int(record.mirrored),
                    record.last_used,
                ),
            )

    def touch(self, handle: str, when: float | None = None) -> None:
        """Bump a record's last_used (LRU order). Unknown handles are a no-op."""
        with self._conn:
            self._conn.execute(
                "UPDATE graphs SET last_used = ? WHERE handle = ?",
                (time.time() if when is None else when, handle),
            )

    def get(self, handle: str) -> GraphRecord:
        row = self._conn.execute("SELECT * FROM graphs WHERE handle = ?", (handle,)).fetchone()
        if row is None:
            raise StoreError(f"No graph is registered under handle `{handle}`. Call graph_list to see what exists.")
        return self._row_to_record(row)

    def find(self, owner: str, repo: str) -> GraphRecord | None:
        row = self._conn.execute(
            "SELECT * FROM graphs WHERE owner = ? AND repo = ? ORDER BY built_at DESC LIMIT 1",
            (owner, repo),
        ).fetchone()
        return None if row is None else self._row_to_record(row)

    def list_all(self) -> list[GraphRecord]:
        rows = self._conn.execute("SELECT * FROM graphs ORDER BY built_at DESC").fetchall()
        return [self._row_to_record(row) for row in rows]

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> GraphRecord:
        return GraphRecord(
            handle=row["handle"],
            owner=row["owner"],
            repo=row["repo"],
            repo_dir=row["repo_dir"],
            graph_path=row["graph_path"],
            commit=row["commit"],
            built_at=row["built_at"],
            mirrored=bool(row["mirrored"]),
            last_used=row["last_used"],
        )


def describe(record: GraphRecord) -> str:
    """One compact line for graph_list output."""
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(record.built_at))
    mirror = "  [s3]" if record.mirrored else ""
    return f"{record.handle}  {record.owner}/{record.repo}@{record.commit[:10]}  built {when}{mirror}"


def summary_payload(record: GraphRecord, graph: dict[str, Any]) -> str:
    """The build result: record line plus the graph's shape, so the model knows what it can query."""
    nodes = graph.get("nodes") or []
    edges = graph.get("edges") or graph.get("links") or []
    communities = len({n.get("community") for n in nodes if isinstance(n, dict) and n.get("community") is not None})
    community_note = f"{communities} communities" if communities else "no community clustering"
    lines = [
        describe(record),
        f"{len(nodes)} nodes, {len(edges)} edges, {community_note}.",
        f"Graph file: {record.graph_path}",
        f"Query it with graph_query, passing handle `{record.handle}` and a question in plain language.",
    ]
    return "\n".join(lines) + "\n"
