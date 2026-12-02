"""Build and query Graphify knowledge graphs of public GitHub repositories.

Secondary development on the Graphify library (PyPI ``graphifyy``): the library
is an optional dependency of gh-mcp, invoked through its stable CLI entry point
(``python -m graphify``) rather than its private Python APIs. Cloning uses git
directly. Everything a graph needs lives under one data directory, so a Docker
volume captures all state.

Concurrency: builds run as subprocesses; a store row is written only after a
successful build, so concurrent builds of the same repository race benignly
(last writer wins the graph; both handles work).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .graph_store import GraphRecord, GraphStore, summary_payload

DATA_DIR_ENV = "GH_MCP_DATA_DIR"
"""Root for clones, graphs and the handle store. Default ~/.gh-mcp; the Docker image sets /app/data."""

BUILD_TIMEOUT = 900.0
QUERY_TIMEOUT = 60.0


class GraphifyError(Exception):
    """A failure reported to the caller as a tool error. The message is user-facing."""


def data_dir(env: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if env is None else env
    return Path(environ.get(DATA_DIR_ENV, "")).expanduser() if environ.get(DATA_DIR_ENV) else Path.home() / ".gh-mcp"


def _graphify_command() -> list[str] | None:
    """The stable CLI entry: the console script if installed, else our interpreter's -m."""
    found = shutil.which("graphify")
    if found:
        return [found]
    return [sys.executable, "-m", "graphify"] if importlib.util.find_spec("graphify") else None


def _install_hint() -> str:
    return (
        "The graphify library is not installed and no `graphify` command is on PATH. "
        'Install it into this server\'s environment with: uv tool install "graphifyy" '
        "(the PyPI package is spelled graphifyy, double y), or add the gh-mcp[graph] extra. "
        "Then restart the MCP server."
    )


def _git_hint() -> str:
    return "The `git` command is not on PATH, but graph_build needs it to clone repositories. Install git and restart the MCP server."


async def _run(argv: list[str], timeout: float, cwd: Path | None = None) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise GraphifyError(
            f"`{argv[0]} …` did not finish within {timeout:.0f} s and was stopped. Try a smaller repository, or raise the timeout."
        ) from None
    return (
        process.returncode or 0,
        stdout.decode("utf-8", "replace").strip(),
        stderr.decode("utf-8", "replace").strip(),
    )


async def graph_build(
    store: GraphStore,
    owner: str,
    repo: str,
    *,
    rebuild: bool = False,
    env: dict[str, str] | None = None,
    client: Any = None,
) -> str:
    """Clone a public repository (if needed) and build its knowledge graph. Returns markdown."""
    existing = store.find(owner, repo)
    if existing and not rebuild and Path(existing.graph_path).is_file():
        return (
            f"A graph of {owner}/{repo} is already built.\n\n{summary_payload(existing, _read_graph(existing))}\n"
            "Pass rebuild=true to clone the latest commit and rebuild."
        )

    command = _graphify_command()
    if command is None:
        raise GraphifyError(_install_hint())
    if shutil.which("git") is None:
        raise GraphifyError(_git_hint())

    # Public-only guarantee, same as the get_* tools: refuse before cloning.
    if client is not None:
        await client.require_public(owner, repo)

    root = data_dir(env)
    repo_dir = root / "repos" / owner / repo
    graph_path = repo_dir / "graphify-out" / "graph.json"

    if repo_dir.exists() and rebuild:
        shutil.rmtree(repo_dir)
    if not repo_dir.exists():
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        code, out, err = await _run(
            [
                "git",
                "clone",
                "--depth",
                "1",
                f"https://github.com/{owner}/{repo}.git",
                str(repo_dir),
            ],
            timeout=BUILD_TIMEOUT,
        )
        if code != 0:
            raise GraphifyError(f"git clone of {owner}/{repo} failed: {err or out or f'exit {code}'}")

    code, out, err = await _run(
        [*command, "extract", str(repo_dir), "--code-only"],
        timeout=BUILD_TIMEOUT,
    )
    if code != 0 or not graph_path.is_file():
        raise GraphifyError(f"graphify extract failed: {err or out or f'exit {code}'}")

    code, out, err = await _run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], timeout=30.0)
    if code != 0:
        raise GraphifyError(f"Could not read the cloned commit of {owner}/{repo}: {err or out}")

    record = GraphRecord(
        handle=store.mint_handle(),
        owner=owner,
        repo=repo,
        repo_dir=str(repo_dir),
        graph_path=str(graph_path),
        commit=out.strip(),
        built_at=time.time(),
    )
    store.put(record)
    return summary_payload(record, _read_graph(record))


def _read_graph(record: GraphRecord) -> dict[str, Any]:
    try:
        with open(record.graph_path, encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError) as exc:
        raise GraphifyError(f"The graph file for {record.handle} is unreadable: {exc}. Rebuild with rebuild=true.") from exc


async def graph_query(
    store: GraphStore,
    handle: str,
    question: str,
    *,
    budget: int = 2000,
    depth: int = 2,
) -> str:
    """Answer a question against a built graph by traversing it. Returns the graphify output."""
    record = store.get(handle)
    if not 100 <= budget <= 10000:
        raise GraphifyError(f"budget must be between 100 and 10000, got {budget}.")
    if not 1 <= depth <= 6:
        raise GraphifyError(f"depth must be between 1 and 6, got {depth}.")
    if not Path(record.graph_path).is_file():
        raise GraphifyError(f"The graph file for {handle} is missing. Rebuild it with graph_build and rebuild=true.")

    command = _graphify_command()
    if command is None:
        raise GraphifyError(_install_hint())

    code, out, err = await _run(
        [
            *command,
            "query",
            question,
            "--graph",
            record.graph_path,
            "--budget",
            str(budget),
            "--depth",
            str(depth),
        ],
        timeout=QUERY_TIMEOUT,
    )
    if out:
        return out + "\n"
    # Exit 3 = ambiguous node name (candidates are in the message), 4 = no match.
    # Both are informative answers for the model, not server failures.
    return (err or f"graphify query exited with {code} and no output.") + "\n"


def graph_list(store: GraphStore) -> str:
    """One line per built graph, most recent first."""
    records = store.list_all()
    if not records:
        return "No graphs have been built yet. Build one with graph_build, passing owner and repo.\n"
    return (
        "\n".join(
            f"{index}. {record.handle}  {record.owner}/{record.repo}@{record.commit[:10]}" for index, record in enumerate(records, start=1)
        )
        + "\n"
    )
