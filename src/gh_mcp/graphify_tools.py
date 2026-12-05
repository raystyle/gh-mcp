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
from .s3_store import S3Store, S3StoreError, bundle_key, graph_key, s3_store_from_env

DATA_DIR_ENV = "GH_MCP_DATA_DIR"
"""Root for clones, graphs and the handle store. Default ~/.gh-mcp; the Docker image sets /app/data."""

BUILD_TIMEOUT = 900.0
QUERY_TIMEOUT = 60.0
LS_REMOTE_TIMEOUT = 30.0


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
    """Clone a public repository (or restore it from the S3 mirror) and build its knowledge graph. Returns markdown.

    With S3 configured, a commit whose bundle and graph.json are already mirrored is restored from
    the store — no GitHub clone, no re-extraction. Without S3, or for an unmirrored commit, this
    builds the ordinary way and then uploads the snapshot (rebuild included).
    """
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
    s3 = s3_store_from_env(env)

    if repo_dir.exists() and rebuild:
        shutil.rmtree(repo_dir)
    commit = None
    if not repo_dir.exists():
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        if s3 is not None and not rebuild:
            commit = await _restore_from_s3(s3, owner, repo, repo_dir, graph_path)
        if commit is None:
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

    if commit is None:
        code, out, err = await _run(
            [*command, "extract", str(repo_dir), "--code-only"],
            timeout=BUILD_TIMEOUT,
        )
        if code != 0 or not graph_path.is_file():
            raise GraphifyError(f"graphify extract failed: {err or out or f'exit {code}'}")
        commit = await _current_commit(repo_dir, owner, repo)
        if s3 is not None:
            # Upload before registering: a failed upload raises without a store row,
            # so the next graph_build rebuilds and retries the upload.
            await _mirror_to_s3(s3, owner, repo, repo_dir, graph_path, commit)

    record = GraphRecord(
        handle=store.mint_handle(),
        owner=owner,
        repo=repo,
        repo_dir=str(repo_dir),
        graph_path=str(graph_path),
        commit=commit,
        built_at=time.time(),
    )
    store.put(record)
    return summary_payload(record, _read_graph(record))


async def _current_commit(repo_dir: Path, owner: str, repo: str) -> str:
    """The commit a local clone sits on."""
    code, out, err = await _run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], timeout=30.0)
    if code != 0:
        raise GraphifyError(f"Could not read the cloned commit of {owner}/{repo}: {err or out}")
    return out.strip()


async def _remote_head(owner: str, repo: str) -> str | None:
    """GitHub's current HEAD commit via ls-remote — one cheap request, no clone.

    None whenever the answer cannot be had (network down, repository gone); the caller then
    builds the ordinary way, which reports its own failure if GitHub is truly unreachable.
    """
    code, out, _err = await _run(
        ["git", "ls-remote", f"https://github.com/{owner}/{repo}.git", "HEAD"],
        timeout=LS_REMOTE_TIMEOUT,
    )
    if code != 0:
        return None
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == "HEAD" and len(fields[0]) in (40, 64):
            return fields[0]
    return None


async def _restore_from_s3(s3: S3Store, owner: str, repo: str, repo_dir: Path, graph_path: Path) -> str | None:
    """Restore a previous build from the S3 mirror instead of cloning GitHub.

    Returns the restored commit, or None when this commit was never mirrored (the caller then
    builds the ordinary way and uploads afterwards). Any failure — unreachable store, damaged
    object, unusable bundle — raises and leaves no partial directory behind.
    """
    commit = await _remote_head(owner, repo)
    if commit is None:
        return None
    bundle_path = repo_dir.parent / f".{repo}.{commit}.bundle"
    bundle_key_ = bundle_key(owner, repo, commit)
    graph_key_ = graph_key(owner, repo, commit)
    try:
        try:
            # Both keys must exist under exactly this commit before promising a restore.
            if not await asyncio.to_thread(s3.has, bundle_key_) or not await asyncio.to_thread(s3.has, graph_key_):
                return None
            await asyncio.to_thread(s3.download, bundle_key_, bundle_path)
        except S3StoreError as exc:
            raise GraphifyError(str(exc)) from exc

        code, out, err = await _run(["git", "clone", str(bundle_path), str(repo_dir)], timeout=BUILD_TIMEOUT)
        if code != 0:
            raise GraphifyError(f"git clone from the S3 bundle of {owner}/{repo}@{commit[:10]} failed: {err or out or f'exit {code}'}")

        try:
            await asyncio.to_thread(s3.download, graph_key_, graph_path)
        except S3StoreError as exc:
            raise GraphifyError(str(exc)) from exc
        return commit
    finally:
        bundle_path.unlink(missing_ok=True)
        # Never leave a half-restored directory; the next build must retry from a clean slate.
        if not graph_path.is_file() and repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)


async def _mirror_to_s3(s3: S3Store, owner: str, repo: str, repo_dir: Path, graph_path: Path, commit: str) -> None:
    """Upload the just-built snapshot under its commit keys: bundle plus graph.json.

    The bundle carries only the HEAD ref: a `--all` bundle of a depth-1 clone is
    unclonable ("remote did not send all necessary objects"), while a HEAD bundle
    restores the working tree and HEAD exactly.
    """
    bundle_path = repo_dir.parent / f".{repo}.{commit}.bundle"
    code, out, err = await _run(
        ["git", "-C", str(repo_dir), "bundle", "create", str(bundle_path), "HEAD"],
        timeout=BUILD_TIMEOUT,
    )
    try:
        if code != 0:
            raise GraphifyError(f"git bundle create for {owner}/{repo} failed: {err or out or f'exit {code}'}")
        try:
            await asyncio.to_thread(s3.upload, bundle_key(owner, repo, commit), bundle_path)
            await asyncio.to_thread(s3.upload, graph_key(owner, repo, commit), graph_path)
        except S3StoreError as exc:
            raise GraphifyError(str(exc)) from exc
    finally:
        bundle_path.unlink(missing_ok=True)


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
