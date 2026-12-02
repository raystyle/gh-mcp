"""Graph handle store and the graphify tool wrappers. No network, no graphify install needed."""

from __future__ import annotations

import pytest
from fake_github import FakeGitHub, ok, repo

from gh_mcp.graph_store import GraphRecord, GraphStore, describe, summary_payload
from gh_mcp.graphify_tools import (
    GraphifyError,
    data_dir,
    graph_build,
    graph_list,
    graph_query,
)


def record(**overrides: str | float) -> GraphRecord:
    fields: dict[str, str | float] = {
        "handle": "graph_a3f9x2mq",
        "owner": "owner",
        "repo": "repo",
        "repo_dir": "/data/repos/owner/repo",
        "graph_path": "/data/repos/owner/repo/graphify-out/graph.json",
        "commit": "a" * 40,
        "built_at": 1_800_000_000.0,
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
    )


# ---------- store ----------


def test_store_roundtrip_find_and_list(tmp_path):
    store = GraphStore(tmp_path / "graphs.db")
    store.put(record())
    store.put(record(handle="graph_zzz", owner="other", repo="proj", built_at=1_900_000_000.0))

    got = store.get("graph_a3f9x2mq")
    assert got.owner == "owner" and got.repo == "repo"

    found = store.find("owner", "repo")
    assert found is not None and found.handle == "graph_a3f9x2mq"
    assert store.find("no", "such") is None

    handles = [r.handle for r in store.list_all()]
    assert handles == ["graph_zzz", "graph_a3f9x2mq"]  # most recent first
    store.close()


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


def test_graph_list_empty_and_filled(tmp_path):
    store = GraphStore(tmp_path / "graphs.db")
    assert "No graphs" in graph_list(store)
    store.put(record())
    store.put(record(handle="graph_bbbb", owner="o2", repo="r2", built_at=2_000_000_000.0))
    listing = graph_list(store)
    assert "1. graph_bbbb  o2/r2@" in listing
    assert "2. graph_a3f9x2mq  owner/repo@" in listing
    store.close()
