"""Build and query Graphify knowledge graphs of public GitHub repositories.

Secondary development on the Graphify library (PyPI ``graphifyy``): the library
is an optional dependency of gh-mcp, invoked through its stable CLI entry point
(``python -m graphify``) rather than its private Python APIs. Cloning uses git
directly. Everything a graph needs lives under one data directory, so a Docker
volume captures all state.

Concurrency: builds run as subprocesses; a store row is written only after a
successful build, so concurrent builds of the same repository race benignly
(last writer wins the graph; both handles work).

Growth control: the local ``repos/`` tree is an LRU cache — with S3 enabled,
repo directories past the size budget are evicted (least-recently-used first,
never a directory that still holds an unmirrored record) and fetched back from
the mirror on demand. The S3 side keeps only the newest ``GH_MCP_S3_KEEP_COMMITS``
commits per repository; older mirror objects are deleted after each upload.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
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

REPO_CACHE_MB_ENV = "GH_MCP_REPO_CACHE_MB"
"""Budget for root/repos in megabytes; 0 disables local eviction. Default 2048."""

S3_KEEP_COMMITS_ENV = "GH_MCP_S3_KEEP_COMMITS"
"""Mirror history per repository: newest N commits kept in S3; 0 disables pruning. Default 3."""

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


def _rmtree(path: Path) -> None:
    """rmtree that clears the read-only bit first — git marks pack files read-only,
    which makes plain shutil.rmtree fail with PermissionError on Windows.

    onexc is 3.12+; on 3.10/3.11 the deprecated onerror has the same callback shape
    for our purposes (we ignore the exception argument)."""

    def _clear_and_retry(func, target, _exc):
        Path(target).chmod(Path(target).stat().st_mode | 0o200)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_and_retry)
    else:
        shutil.rmtree(path, onerror=_clear_and_retry)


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
    the store — no GitHub clone, no re-extraction (rebuild included: ls-remote already names
    GitHub's current HEAD, so a mirror hit is that latest commit). Without S3, or for an unmirrored
    commit, this builds the ordinary way and then uploads the snapshot. After a successful build
    or restore, the local repos/ tree is trimmed back under its size budget (LRU, mirrored only).
    """
    existing = store.find(owner, repo)
    if existing and not rebuild and Path(existing.graph_path).is_file():
        store.touch(existing.handle)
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
    mirrored = False

    if repo_dir.exists() and rebuild:
        _rmtree(repo_dir)
    commit = None
    if not repo_dir.exists():
        repo_dir.parent.mkdir(parents=True, exist_ok=True)
        if s3 is not None:
            commit = await _restore_from_s3(s3, owner, repo, repo_dir, graph_path)
            mirrored = commit is not None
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
            mirrored = True
            await _prune_s3_history(s3, owner, repo, env)

    record = GraphRecord(
        handle=store.mint_handle(),
        owner=owner,
        repo=repo,
        repo_dir=str(repo_dir),
        graph_path=str(graph_path),
        commit=commit,
        built_at=time.time(),
        mirrored=mirrored,
        last_used=time.time(),
    )
    store.put(record)
    await _evict_repo_cache(store, root, env, keep_dir=repo_dir)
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
    builds the ordinary way and uploads afterwards). Failures split in two (K6): a download
    that cannot verify is transport damage — it raises and leaves the stored object alone,
    since a retry may yet succeed — while a bundle that verified byte-perfect yet still fails
    to clone proves the stored object itself is bad: the poisoned bundle is deleted (graph.json
    stays — it is small and independent) and None is returned, so the caller rebuilds from
    GitHub and the next mirror pass uploads a fresh, good bundle. Either way no partial
    directory is left behind.
    """
    commit = await _remote_head(owner, repo)
    if commit is None:
        return None
    bundle_path = repo_dir.parent / f".{repo}.{commit}.bundle"
    bundle_key_ = bundle_key(owner, repo, commit)
    graph_key_ = graph_key(owner, repo, commit)
    log = logging.getLogger(__name__)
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
            # The download above verified the bundle's SHA-256 (S3Store.download raises on a
            # mismatch or on missing metadata), so these bytes are the store's bytes — and git
            # still cannot clone them. That is a poisoned object, not transport damage: delete
            # it and fall back to GitHub. A failed delete is only logged — the fallback and the
            # next mirror attempt proceed regardless.
            log.warning(
                "The S3 bundle %s verified byte-perfect but git cannot clone it (%s); treating it as poisoned and deleting it.",
                bundle_key_,
                err or out or f"exit {code}",
            )
            try:
                await asyncio.to_thread(s3.delete, bundle_key_)
            except S3StoreError as exc:
                log.warning("Could not delete the poisoned bundle %s: %s", bundle_key_, exc)
            return None

        # A clone from a HEAD-only bundle lacks .git/shallow, so git treats the missing
        # parent as corruption; with the marker it stops traversal at this commit —
        # without it, a later `git bundle create HEAD` on the restored repo dies with
        # "Failed to traverse parents" on git < 2.4x (bookworm 2.39 in the container).
        (repo_dir / ".git" / "shallow").write_text(f"{commit}\n", encoding="utf-8")

        try:
            await asyncio.to_thread(s3.download, graph_key_, graph_path)
        except S3StoreError as exc:
            raise GraphifyError(str(exc)) from exc
        return commit
    finally:
        bundle_path.unlink(missing_ok=True)
        # Never leave a half-restored directory; the next build must retry from a clean slate.
        if not graph_path.is_file() and repo_dir.exists():
            _rmtree(repo_dir)


async def _mirror_to_s3(s3: S3Store, owner: str, repo: str, repo_dir: Path, graph_path: Path, commit: str) -> None:
    """Upload the just-built snapshot under its commit keys: bundle plus graph.json.

    The bundle carries only the HEAD ref: a `--all` bundle of a depth-1 clone is
    unclonable ("remote did not send all necessary objects"), while a HEAD bundle
    restores the working tree and HEAD exactly.

    Two gates stand around the upload (K1): the bundle must pass `git bundle verify`
    against the clone that just made it — a working clone that cannot vouch for its
    own bundle is itself damaged and must not be mirrored — and S3Store.upload reads
    back what the store serves and compares hashes, so a mangling endpoint cannot
    keep the bad copy. verify checks prerequisite satisfiability only (bit-flipped
    packs can still pass it), which is why it is a pre-screen, not the only gate.
    """
    bundle_path = repo_dir.parent / f".{repo}.{commit}.bundle"
    code, out, err = await _run(
        ["git", "-C", str(repo_dir), "bundle", "create", str(bundle_path), "HEAD"],
        timeout=BUILD_TIMEOUT,
    )
    try:
        if code != 0:
            raise GraphifyError(f"git bundle create for {owner}/{repo} failed: {err or out or f'exit {code}'}")
        code, out, err = await _run(
            ["git", "-C", str(repo_dir), "bundle", "verify", str(bundle_path)],
            timeout=BUILD_TIMEOUT,
        )
        if code != 0:
            raise GraphifyError(
                f"git bundle verify rejected the fresh bundle of {owner}/{repo}@{commit[:10]}: "
                f"{err or out or f'exit {code}'}. The local clone is damaged; nothing was uploaded. "
                "Rebuild with rebuild=true to re-clone and retry."
            )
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


async def _refetch_graph(record: GraphRecord, env: Mapping[str, str] | None) -> bool:
    """Fetch a mirrored record's graph.json back from S3 (graph only — never the bundle).

    True when the file is on disk afterwards. Records that were never mirrored, an
    unavailable store, or a failed download all return False; the caller then reports
    the missing file the ordinary way.
    """
    if not record.mirrored:
        return False
    s3 = s3_store_from_env(env)
    if s3 is None:
        return False
    try:
        await asyncio.to_thread(s3.download, graph_key(record.owner, record.repo, record.commit), Path(record.graph_path))
    except S3StoreError:
        return False
    return Path(record.graph_path).is_file()


async def graph_query(
    store: GraphStore,
    handle: str,
    question: str,
    *,
    budget: int = 2000,
    depth: int = 2,
    env: dict[str, str] | None = None,
) -> str:
    """Answer a question against a built graph by traversing it. Returns the graphify output."""
    record = store.get(handle)
    if not 100 <= budget <= 10000:
        raise GraphifyError(f"budget must be between 100 and 10000, got {budget}.")
    if not 1 <= depth <= 6:
        raise GraphifyError(f"depth must be between 1 and 6, got {depth}.")
    if not Path(record.graph_path).is_file() and not await _refetch_graph(record, env):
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
        store.touch(handle)  # an answer came back; LRU order follows successful queries only
        return out + "\n"
    # Exit 3 = ambiguous node name (candidates are in the message), 4 = no match.
    # Both are informative answers for the model, not server failures — but not uses
    # of the graph either, so they do not touch the record.
    return (err or f"graphify query exited with {code} and no output.") + "\n"


def graph_list(store: GraphStore) -> str:
    """One line per built graph, most recent first. Mirrored records carry [s3]: restorable elsewhere."""
    records = store.list_all()
    if not records:
        return "No graphs have been built yet. Build one with graph_build, passing owner and repo.\n"
    return (
        "\n".join(
            f"{index}. {record.handle}  {record.owner}/{record.repo}@{record.commit[:10]}{' [s3]' if record.mirrored else ''}"
            for index, record in enumerate(records, start=1)
        )
        + "\n"
    )


def _dir_size(path: Path) -> int:
    total = 0
    for entry in path.rglob("*"):
        try:
            if entry.is_file():
                total += entry.stat().st_size
        except OSError:  # noqa: PERF203 - best effort by design: a file vanishing mid-walk is skipped, not fatal
            continue
    return total


def _env_int(env: Mapping[str, str] | None, name: str, default: int) -> int:
    environ = os.environ if env is None else env
    try:
        return int(environ.get(name, "") or default)
    except ValueError:
        return default


async def _evict_repo_cache(store: GraphStore, root: Path, env: Mapping[str, str] | None, keep_dir: Path | None = None) -> None:
    """Trim root/repos back under GH_MCP_REPO_CACHE_MB (2048 default, 0 disables).

    S3 is the durable layer, so eviction only runs when the mirror is enabled — without it
    a local repo directory is the only copy and must stay. Candidates are the store's repo
    directories grouped per repository, least-recently-used first; a directory holding any
    unmirrored record is never touched (that record's only copy is in it). Unregistered
    directories on disk are left alone. ``keep_dir`` — the directory this very build just
    produced or restored — is exempt: evicting it would make a fully successful build fail
    at its own summary read, and every rebuild retry would fail the same way.
    """
    if s3_store_from_env(env) is None:
        return
    budget = _env_int(env, REPO_CACHE_MB_ENV, 2048) * 1024 * 1024
    if budget <= 0:
        return
    keep = str(keep_dir) if keep_dir is not None else ""
    repos_root = root / "repos"
    groups: dict[str, list[GraphRecord]] = {}
    for rec in store.list_all():
        if Path(rec.repo_dir).is_relative_to(repos_root):
            groups.setdefault(rec.repo_dir, []).append(rec)
    candidates: list[tuple[float, int, str]] = []  # (last_used, size, dir)
    total = 0
    for repo_dir, records in groups.items():
        if repo_dir == keep:
            continue  # the directory this build just produced: never its own eviction target
        if any(not rec.mirrored for rec in records):
            continue  # one unmirrored record in the directory protects the whole directory
        path = Path(repo_dir)
        if not path.is_dir():
            continue
        size = await asyncio.to_thread(_dir_size, path)
        total += size
        candidates.append((max(rec.last_used for rec in records), size, repo_dir))
    if total <= budget:
        return
    for _last_used, size, repo_dir in sorted(candidates):  # oldest first; stop as soon as we fit
        if total <= budget:
            break
        _rmtree(Path(repo_dir))
        total -= size


async def _prune_s3_history(s3: S3Store, owner: str, repo: str, env: Mapping[str, str] | None) -> None:
    """Keep only the newest GH_MCP_S3_KEEP_COMMITS commits (3 default, 0 disables) of one
    repository in the mirror; older commits' bundle and graph.json are deleted.

    Best effort: the fresh upload already succeeded, so a listing or delete failure is
    logged and skipped, never fatal. Only keys that full-match the mirror layout for this
    exact owner/repo are deletable (P4) — anything else under the prefix is left alone.
    """
    keep = _env_int(env, S3_KEEP_COMMITS_ENV, 3)
    if keep <= 0:
        return
    log = logging.getLogger(__name__)
    try:
        entries = await asyncio.to_thread(s3.list_prefix, f"{owner}/{repo}/")
    except S3StoreError as exc:
        log.warning("S3 history pruning for %s/%s skipped — listing failed: %s", owner, repo, exc)
        return
    key_re = re.compile(rf"^{re.escape(owner)}/{re.escape(repo)}/([0-9a-f]{{40,64}})(\.bundle|/graph\.json)$")
    newest: dict[str, float] = {}
    keys_by_commit: dict[str, list[str]] = {}
    for key, last_modified in entries:
        match = key_re.fullmatch(key)
        if match is None:
            continue
        commit = match.group(1)
        keys_by_commit.setdefault(commit, []).append(key)
        when = last_modified.timestamp() if last_modified is not None else 0.0
        newest[commit] = max(newest.get(commit, 0.0), when)
    if len(newest) <= keep:
        return
    doomed = sorted(newest, key=newest.get, reverse=True)[keep:]
    for commit in doomed:
        await _delete_quietly(s3, keys_by_commit[commit])


async def _delete_quietly(s3: S3Store, keys: list[str]) -> None:
    """Delete keys one exact key at a time; a failure on one is logged and the rest proceed."""
    log = logging.getLogger(__name__)
    for key in keys:
        try:
            await asyncio.to_thread(s3.delete, key)
        except S3StoreError as exc:  # noqa: PERF203 - best effort by design: one bad key must not stop the rest
            log.warning("S3 history pruning could not delete %s: %s", key, exc)
