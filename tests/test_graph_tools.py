"""Graph handle store and the graphify tool wrappers. No network, no graphify install needed."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fake_github import FakeGitHub, ok, repo

import gh_mcp.graphify_tools as gt
from gh_mcp.graph_store import GraphRecord, GraphStore, describe, summary_payload
from gh_mcp.graphify_tools import (
    GraphifyError,
    _rmtree,
    data_dir,
    graph_build,
    graph_list,
    graph_query,
)
from gh_mcp.s3_store import S3Store


def record(**overrides: str | float | bool) -> GraphRecord:
    fields: dict[str, str | float | bool] = {
        "handle": "graph_a3f9x2mq",
        "owner": "owner",
        "repo": "repo",
        "repo_dir": "/data/repos/owner/repo",
        "graph_path": "/data/repos/owner/repo/graphify-out/graph.json",
        "commit": "a" * 40,
        "built_at": 1_800_000_000.0,
        "mirrored": False,
        "last_used": 0.0,
    }
    fields.update(overrides)
    return GraphRecord(
        handle=str(fields["handle"]),
        owner=str(fields["owner"]),
        repo=str(fields["repo"]),
        repo_dir=str(fields["repo_dir"]),
        graph_path=str(fields["graph_path"]),
        commit=str(fields["commit"]),
        built_at=float(fields["built_at"]),
        mirrored=bool(fields["mirrored"]),
        last_used=float(fields["last_used"]),
    )


# ---------- store ----------


def test_store_roundtrip_find_and_list(tmp_path):
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record())
    store.put(record(handle="graph_zzz", owner="other", repo="proj", built_at=1_900_000_000.0))

    got = store.get("graph_a3f9x2mq")
    assert got.owner == "owner" and got.repo == "repo"
    assert got.mirrored is False and got.last_used == 0.0

    found = store.find("owner", "repo")
    assert found is not None and found.handle == "graph_a3f9x2mq"
    assert store.find("no", "such") is None

    handles = [r.handle for r in store.list_all()]
    assert handles == ["graph_zzz", "graph_a3f9x2mq"]  # most recent first
    store.close()


def test_store_persists_mirrored_and_last_used(tmp_path):
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record(mirrored=True, last_used=1_234_567.0))
    reopened = GraphStore(tmp_path / "graphs.db")
    reopened._conn.close()  # reopen below with a fresh connection to prove persistence
    conn = sqlite3.connect(tmp_path / "graphs.db")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM graphs WHERE handle = 'graph_a3f9x2mq'").fetchone()
    assert row["mirrored"] == 1 and row["last_used"] == 1_234_567.0
    conn.close()
    got = store.get("graph_a3f9x2mq")
    assert got.mirrored is True and got.last_used == 1_234_567.0
    store.close()


def test_store_touch_updates_last_used(tmp_path):
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record())
    store.touch("graph_a3f9x2mq", when=2_500_000_000.0)
    assert store.get("graph_a3f9x2mq").last_used == 2_500_000_000.0
    store.touch("graph_nope")  # unknown handle: no-op, no error
    store.close()


def test_store_schema_is_created_whole(tmp_path):
    """The graphs table lands with all nine columns at once (no migration path)."""
    db = tmp_path / "graphs.db"
    GraphStore(db).close()
    conn = sqlite3.connect(db)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(graphs)")]
    conn.close()
    assert columns == ["handle", "owner", "repo", "repo_dir", "graph_path", "commit", "built_at", "mirrored", "last_used"]


def test_store_get_unknown_handle_points_to_graph_list(tmp_path):
    store = GraphStore(tmp_path / "graphs.db")
    with pytest.raises(Exception, match="graph_list"):
        store.get("graph_nope")


def test_minted_handle_shape():
    handle = GraphStore.mint_handle()
    assert handle.startswith("graph_") and len(handle) == 6 + 8


def test_summary_and_describe_lines():
    graph = {
        "nodes": [{"community": 1}, {"community": 1}, {"community": 2}],
        "edges": [{}, {}, {}, {}],
    }
    text = summary_payload(record(), graph)
    assert "graph_a3f9x2mq  owner/repo@aaaaaaaaaa" in text
    assert "3 nodes, 4 edges" in text
    assert "2 communities" in text
    assert "graph_query" in text
    assert "2027-01-15" in describe(record())  # 1_800_000_000 unix -> 2027-01-15 UTC


def test_describe_marks_mirrored_records():
    assert "[s3]" not in describe(record())
    assert describe(record(mirrored=True)).endswith("[s3]")


# ---------- data dir ----------


def test_data_dir_env_wins_and_home_is_default():
    assert data_dir({"GH_MCP_DATA_DIR": "/srv/gh-mcp"}).as_posix().endswith("srv/gh-mcp")
    assert data_dir({}).name == ".gh-mcp"


# ---------- graph_build / graph_query wrappers (fake subprocesses) ----------


class FakeProcess:
    def __init__(self, rc: int, out: str, err: str = "") -> None:
        self.returncode = rc
        self._out = out.encode()
        self._err = err.encode()

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._out, self._err

    async def wait(self) -> int:
        return self.returncode

    def kill(self) -> None:  # pragma: no cover - only on timeout
        pass


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch):
    """Script the subprocess layer: a table of argv[1:] prefixes to (rc, out, err)."""
    calls: list[list[str]] = []
    table: dict[tuple[str, ...], tuple[int, str, str]] = {}

    def script(prefix: tuple[str, ...], rc: int = 0, out: str = "", err: str = "") -> None:
        table[prefix] = (rc, out, err)

    async def fake(argv: list[str], timeout: float, cwd=None):
        calls.append(argv)
        for prefix, (rc, out, err) in table.items():
            # a scripted prefix must appear as a contiguous window anywhere in argv
            window = tuple(prefix)
            if any(tuple(argv[i : i + len(window)]) == window for i in range(len(argv) - len(window) + 1)):
                return rc, out, err
        raise AssertionError(f"unexpected subprocess: {argv}")

    import gh_mcp.graphify_tools as gt

    monkeypatch.setattr(gt, "_run", fake)
    return calls, script


@pytest.fixture
def store(tmp_path):
    s = GraphStore(tmp_path / "graphs.db")
    yield s
    s.close()


A_REPO_JSON = tmp_dir = None


@pytest.mark.anyio
async def test_graph_build_full_flow(tmp_path, fake_run, monkeypatch):
    calls, script = fake_run
    monkeypatch.setenv("GH_MCP_DATA_DIR", str(tmp_path))
    store = GraphStore(tmp_path / "graphs.db")

    fake = FakeGitHub(lambda request: ok([repo("owner/repo")]))
    fake_client = fake.client("tok")
    # repo info request (visibility check): answer with the public repo payload
    import gh_mcp.github as gh

    monkeypatch.setattr(
        gh.GitHubClient,
        "require_public",
        lambda self, owner, repo: _async_ok({"private": False, "default_branch": "main"}),
    )

    monkeypatch.setattr("gh_mcp.graphify_tools._graphify_command", lambda: ["graphify"])
    script(("clone",), out="done")
    script(("extract",), out="wrote graph")
    script(("rev-parse", "HEAD"), out="f" * 40)

    # write a real graph.json so the success path can read it
    graph_dir = tmp_path / "repos" / "owner" / "repo" / "graphify-out"
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.json").write_text('{"nodes": [{"community": 1}], "edges": []}', encoding="utf-8")

    result = await graph_build(
        store,
        "owner",
        "repo",
        env={"GH_MCP_DATA_DIR": str(tmp_path)},
        client=fake_client,
    )
    assert "owner/repo@ffffffffff" in result
    assert "1 nodes, 0 edges" in result

    registered = store.find("owner", "repo")
    assert registered is not None and registered.commit == "f" * 40

    kinds = [argv[1] for argv in calls if len(argv) > 1]
    # the repo directory was pre-seeded with graph.json, so clone is correctly skipped
    assert "extract" in kinds and "-C" in kinds
    store.close()


async def _async_ok(payload):
    return payload


@pytest.mark.anyio
async def test_graph_build_refuses_private_repository(tmp_path, fake_run, monkeypatch):
    calls, script = fake_run
    monkeypatch.setenv("GH_MCP_DATA_DIR", str(tmp_path))
    store = GraphStore(tmp_path / "graphs.db")

    import gh_mcp.github as gh
    from gh_mcp.github import GitHubError

    async def refuse(self, owner, repo):
        raise GitHubError(f"{owner}/{repo} is not a public repository. Only public repositories are served.")

    monkeypatch.setattr(gh.GitHubClient, "require_public", refuse)
    monkeypatch.setattr("gh_mcp.graphify_tools._graphify_command", lambda: ["graphify"])
    script(("clone",), out="should not run")

    from gh_mcp.github import GitHubError as GHError

    fake = FakeGitHub(lambda request: ok([repo("owner/repo")]))
    with pytest.raises(GHError, match="not a public repository"):
        await graph_build(
            store,
            "owner",
            "repo",
            env={"GH_MCP_DATA_DIR": str(tmp_path)},
            client=fake.client("tok"),
        )
    assert calls == []  # no clone, no extract
    store.close()


@pytest.mark.anyio
async def test_graph_build_reports_graphify_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_MCP_DATA_DIR", str(tmp_path))
    store = GraphStore(tmp_path / "graphs.db")
    monkeypatch.setattr("gh_mcp.graphify_tools._graphify_command", lambda: None)

    with pytest.raises(GraphifyError, match="graphifyy"):
        await graph_build(store, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    store.close()


@pytest.mark.anyio
async def test_graph_build_returns_existing_without_clone(tmp_path, fake_run, monkeypatch):
    calls, _script = fake_run
    graph_dir = tmp_path / "repos" / "owner" / "repo" / "graphify-out"
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.json").write_text('{"nodes": [], "edges": [{}, {}]}', encoding="utf-8")
    store = GraphStore(tmp_path / "graphs.db")
    store.put(
        record(
            repo_dir=str(tmp_path / "repos/owner/repo"),
            graph_path=str(graph_dir / "graph.json"),
        )
    )

    result = await graph_build(store, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert "already built" in result
    assert "rebuild=true" in result
    assert calls == []
    store.close()


@pytest.mark.anyio
async def test_graph_query_passes_handle_graph_budget_depth(fake_run, tmp_path, monkeypatch):
    monkeypatch.setattr("gh_mcp.graphify_tools._graphify_command", lambda: ["graphify"])
    graph_file = tmp_path / "graph.json"
    graph_file.write_text("{}", encoding="utf-8")
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record(graph_path=str(graph_file)))
    calls, script = fake_run
    script(("query",), out="FastAPI --uses--> ModelField")

    result = await graph_query(store, "graph_a3f9x2mq", "how does X connect to Y", budget=500, depth=3)
    assert "FastAPI" in result
    query_call = next(c for c in calls if c[1:2] == ["query"])
    assert query_call[-6:] == [
        "--graph",
        str(graph_file),
        "--budget",
        "500",
        "--depth",
        "3",
    ]
    assert "graph_a3f9x2mq" not in result  # handle is not echoed
    store.close()


@pytest.mark.anyio
async def test_graph_query_unknown_handle_and_bad_args(tmp_path):
    store = GraphStore(tmp_path / "graphs.db")
    with pytest.raises(Exception, match="graph_list"):
        await graph_query(store, "graph_missing", "q")
    graph_file = tmp_path / "graph.json"
    graph_file.write_text("{}", encoding="utf-8")
    store.put(record(graph_path=str(graph_file)))
    with pytest.raises(GraphifyError, match="budget"):
        await graph_query(store, "graph_a3f9x2mq", "q", budget=99)
    with pytest.raises(GraphifyError, match="depth"):
        await graph_query(store, "graph_a3f9x2mq", "q", depth=9)
    store.close()


@pytest.mark.anyio
async def test_graph_query_stderr_is_answered_not_failed(fake_run, tmp_path, monkeypatch):
    monkeypatch.setattr("gh_mcp.graphify_tools._graphify_command", lambda: ["graphify"])
    graph_file = tmp_path / "graph.json"
    graph_file.write_text("{}", encoding="utf-8")
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record(graph_path=str(graph_file)))
    _, script = fake_run
    script(("query",), rc=3, err="Ambiguous: APIRouter matches 3 nodes: ...")

    result = await graph_query(store, "graph_a3f9x2mq", "router")
    assert "Ambiguous" in result  # informative refusal surfaced to the model
    store.close()


@pytest.mark.anyio
async def test_graph_query_touches_last_used(fake_run, tmp_path, monkeypatch):
    monkeypatch.setattr("gh_mcp.graphify_tools._graphify_command", lambda: ["graphify"])
    graph_file = tmp_path / "graph.json"
    graph_file.write_text("{}", encoding="utf-8")
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record(graph_path=str(graph_file), last_used=5.0))
    _, script = fake_run
    script(("query",), out="answer")

    await graph_query(store, "graph_a3f9x2mq", "anything")
    touched = store.get("graph_a3f9x2mq").last_used
    assert touched > 5.0  # LRU order follows successful queries

    # an ambiguous-name refusal (exit 3) is not a use of the graph: no touch
    script(("query",), rc=3, err="Ambiguous: X matches 2 nodes")
    await graph_query(store, "graph_a3f9x2mq", "again")
    assert store.get("graph_a3f9x2mq").last_used == touched
    store.close()


def test_dir_size_skips_files_vanishing_midwalk(tmp_path, monkeypatch):
    """A file that disappears between the listing and the stat is skipped, never fatal."""
    (tmp_path / "here.bin").write_bytes(b"x" * 100)
    (tmp_path / "vanishing.bin").write_bytes(b"x" * 100)
    real_stat = Path.stat

    def racing_stat(self, **kwargs):
        if self.name == "vanishing.bin":
            raise OSError("vanished")
        return real_stat(self, **kwargs)

    monkeypatch.setattr(Path, "is_file", lambda self: True)  # passed the check; gone by stat time
    monkeypatch.setattr(Path, "stat", racing_stat)
    assert gt._dir_size(tmp_path) == 100  # the walk survives, the vanished file counts zero


# ---------- local repos/ LRU eviction ----------


def _repo_dir_with_payload(root: Path, name: str, size: int) -> Path:
    repo_dir = root / "repos" / "o" / name
    repo_dir.mkdir(parents=True)
    (repo_dir / "payload.bin").write_bytes(b"x" * size)
    return repo_dir


class _NullS3Client:
    """Just enough of boto3 for the eviction path's S3 gate: nothing is stored or listed."""

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):  # pragma: no cover - shape only
        return {"Contents": [], "IsTruncated": False}


async def _noop_mirror(s3, owner, repo, repo_dir, graph_path, commit) -> None:
    """Stand-in for the mirror upload so eviction tests need no real bundle bytes."""
    return None


@pytest.mark.anyio
async def test_evict_repo_cache_lru_with_protection(tmp_path, monkeypatch):
    """Over budget: the least-recently-used mirrored directory goes first; a directory
    holding any unmirrored record is never evicted, however old it is."""
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: object())  # mirror on
    old = _repo_dir_with_payload(tmp_path, "old", 600_000)
    fresh = _repo_dir_with_payload(tmp_path, "fresh", 600_000)
    unmirrored = _repo_dir_with_payload(tmp_path, "unmirrored", 600_000)

    store = GraphStore(tmp_path / "graphs.db")
    store.put(record(handle="graph_old", repo="old", repo_dir=str(old), graph_path=str(old / "g.json"), last_used=100.0, mirrored=True))
    store.put(
        record(handle="graph_new", repo="fresh", repo_dir=str(fresh), graph_path=str(fresh / "g.json"), last_used=200.0, mirrored=True),
    )
    store.put(
        record(handle="graph_local", repo="unmirrored", repo_dir=str(unmirrored), graph_path=str(unmirrored / "g.json"), last_used=1.0),
    )

    # mirrored dirs total 1.2 MB against a 1 MiB budget: one eviction fits
    await gt._evict_repo_cache(store, tmp_path, {gt.REPO_CACHE_MB_ENV: "1"})

    assert not old.exists()  # oldest mirrored record evicted
    assert fresh.exists()  # recent enough to keep: now within budget
    assert unmirrored.exists()  # protected by its unmirrored record, despite being oldest
    store.close()


@pytest.mark.anyio
async def test_evict_repo_cache_stays_put_without_s3_or_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: object())  # mirror on...
    old = _repo_dir_with_payload(tmp_path, "old", 600_000)
    fresh = _repo_dir_with_payload(tmp_path, "fresh", 600_000)
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record(handle="graph_old", repo="old", repo_dir=str(old), graph_path=str(old / "g.json"), last_used=100.0, mirrored=True))
    store.put(
        record(handle="graph_new", repo="fresh", repo_dir=str(fresh), graph_path=str(fresh / "g.json"), last_used=200.0, mirrored=True),
    )

    await gt._evict_repo_cache(store, tmp_path, {gt.REPO_CACHE_MB_ENV: "0"})  # budget 0: disabled
    assert old.exists() and fresh.exists()

    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: None)  # mirror off: local is the only copy
    await gt._evict_repo_cache(store, tmp_path, {gt.REPO_CACHE_MB_ENV: "1"})
    assert old.exists() and fresh.exists()
    store.close()


@pytest.mark.anyio
async def test_evict_repo_cache_spares_unmirrored_even_over_budget(tmp_path, monkeypatch):
    """The directory is far over budget but holds one unmirrored record alongside a
    mirrored one: still protected (the unmirrored record's only copy is in it)."""
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: object())
    keep = _repo_dir_with_payload(tmp_path, "keep", 900_000)
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record(handle="graph_m", repo="keep", repo_dir=str(keep), graph_path=str(keep / "g.json"), last_used=10.0, mirrored=True))
    store.put(record(handle="graph_local", repo="keep", repo_dir=str(keep), graph_path=str(keep / "g2.json"), last_used=1.0))

    await gt._evict_repo_cache(store, tmp_path, {gt.REPO_CACHE_MB_ENV: "0.1"})  # 900 KB >> 0.1 MiB
    assert keep.exists()  # protected despite being the only (over-budget) candidate
    store.close()


@pytest.mark.anyio
async def test_graph_build_runs_eviction_after_success(tmp_path, fake_run, monkeypatch):
    """A successful build hands over to the cache-eviction pass (which no-ops without S3)."""
    _calls, script = fake_run
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    script(("clone",), out="done")
    script(("extract",), out="wrote graph")
    script(("rev-parse", "HEAD"), out="f" * 40)
    graph_dir = tmp_path / "repos" / "owner" / "repo" / "graphify-out"
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.json").write_text('{"nodes": [], "edges": []}', encoding="utf-8")
    store = GraphStore(tmp_path / "graphs.db")

    seen: list[tuple[Path, Path]] = []

    async def fake_evict(_store, root, env, keep_dir=None):
        seen.append((root, keep_dir))

    monkeypatch.setattr(gt, "_evict_repo_cache", fake_evict)
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: None)
    await graph_build(store, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    # the eviction pass exempts exactly the directory this build produced
    assert seen == [(tmp_path, tmp_path / "repos" / "owner" / "repo")]
    store.close()


@pytest.mark.anyio
async def test_graph_build_survives_tiny_cache_budget(tmp_path, fake_run, monkeypatch):
    """The just-built directory alone blows the budget: the build still succeeds — the
    summary read follows the eviction pass, and a build never evicts its own output."""
    _calls, script = fake_run
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(_NullS3Client()))  # mirror on
    monkeypatch.setattr(gt, "_mirror_to_s3", _noop_mirror)  # the mirror mechanics are s3_store tests' beat
    script(("clone",), out="done")
    script(("extract",), out="wrote graph")
    script(("rev-parse", "HEAD"), out="f" * 40)
    graph_dir = tmp_path / "repos" / "owner" / "repo" / "graphify-out"
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.json").write_text('{"nodes": [], "edges": []}', encoding="utf-8")
    (graph_dir / "big.bin").write_bytes(b"x" * 1_100_000)  # the directory alone exceeds 1 MiB
    store = GraphStore(tmp_path / "graphs.db")

    result = await graph_build(store, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path), gt.REPO_CACHE_MB_ENV: "1"})
    assert "owner/repo@ffffffffff" in result  # built, summarized, no self-eviction error
    assert (graph_dir / "graph.json").is_file()  # the fresh build's directory is intact
    store.close()


def test_rmtree_removes_readonly_files(tmp_path):
    """git marks pack files read-only; plain shutil.rmtree dies with PermissionError on Windows."""
    target = tmp_path / "repo" / ".git" / "objects" / "pack"
    target.mkdir(parents=True)
    pack = target / "pack-abc123.pack"
    pack.write_bytes(b"pack")
    pack.chmod(0o444)
    _rmtree(tmp_path / "repo")
    assert not (tmp_path / "repo").exists()


def test_graph_list_empty_and_filled(tmp_path):
    store = GraphStore(tmp_path / "graphs.db")
    assert "No graphs" in graph_list(store)
    store.put(record())
    store.put(record(handle="graph_bbbb", owner="o2", repo="r2", built_at=2_000_000_000.0))
    store.put(record(handle="graph_cccc", owner="o3", repo="r3", commit="c" * 40, built_at=2_100_000_000.0, mirrored=True))
    listing = graph_list(store)
    assert "1. graph_cccc  o3/r3@cccccccccc [s3]" in listing
    assert "2. graph_bbbb  o2/r2@" in listing
    assert "3. graph_a3f9x2mq  owner/repo@" in listing
    assert listing.count("[s3]") == 1
    store.close()
