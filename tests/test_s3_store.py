"""S3 persistence: env gating, key layout, and the graph_build integration paths.

No network, no rustfs: a stub client answers the boto3 calls a real client would make.
Real subprocesses run git only (ls-remote is scripted through the same fake layer the
graph tests use), and the restore round-trip is exercised against an actual local git
repository and an actual git bundle, so the bundle/ref semantics are the ones git ships.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
from pathlib import Path
from typing import Any

import pytest

import gh_mcp.graphify_tools as gt
from gh_mcp.graph_store import GraphStore
from gh_mcp.s3_store import (
    ACCESS_KEY_ENV,
    BUCKET,
    ENDPOINT_ENV,
    REGION_ENV,
    SECRET_ENV,
    S3Store,
    S3StoreError,
    bundle_key,
    graph_key,
    s3_configured,
    s3_store_from_env,
)

S3_ENV = {
    ENDPOINT_ENV: "http://rustfs.example:9000",
    ACCESS_KEY_ENV: "key",
    SECRET_ENV: "secret",
    REGION_ENV: "us-east-1",
}

COMMIT = "b" * 40


class ClientError(Exception):
    """botocore's ClientError shape (only the parts s3_store reads)."""

    def __init__(self, status: int, code: str, message: str = "denied") -> None:
        super().__init__(message)
        self.response = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


class FakeS3Client:
    """Answers head_object / download_file / upload_file like boto3, over real bytes."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.head_calls: list[str] = []
        self.download_calls: list[str] = []
        self.upload_calls: list[str] = []
        self.fail_heads: dict[str, Exception] = {}
        self.fail_downloads: dict[str, Exception] = {}
        self.fail_uploads: dict[str, Exception] = {}

    def _put(self, key: str, data: bytes) -> None:
        digest = hashlib.sha256(data).hexdigest()
        self.objects[key] = (data, {"sha256": digest})

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        assert Bucket == BUCKET  # the hardcoded bucket: containment is not configurable
        self.head_calls.append(Key)
        if Key in self.fail_heads:
            raise self.fail_heads[Key]
        if Key not in self.objects:
            raise ClientError(404, "404", "Not Found")
        _data, metadata = self.objects[Key]
        return {"Metadata": metadata}

    def download_file(self, Bucket: str, Key: str, Filename: str) -> None:
        assert Bucket == BUCKET
        self.download_calls.append(Key)
        if Key in self.fail_downloads:
            raise self.fail_downloads[Key]
        data, _metadata = self.objects[Key]
        Path(Filename).write_bytes(data)

    def upload_file(self, Filename: str, Bucket: str, Key: str, ExtraArgs: dict | None = None, Config: Any = None) -> None:
        assert Bucket == BUCKET
        self.upload_calls.append(Key)
        if Key in self.fail_uploads:
            raise self.fail_uploads[Key]
        data = Path(Filename).read_bytes()
        metadata = dict((ExtraArgs or {}).get("Metadata") or {})
        self.objects[Key] = (data, metadata)


def store(client: FakeS3Client) -> S3Store:
    return S3Store(client)


# ---------- gating ----------


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, False),
        (S3_ENV, True),
        ({**S3_ENV, ENDPOINT_ENV: "  "}, False),  # blank is unset
        ({k: v for k, v in S3_ENV.items() if k != REGION_ENV}, False),  # missing one of four = off
        ({k: v for k, v in S3_ENV.items() if k != SECRET_ENV}, False),
    ],
)
def test_s3_configured_requires_all_four_vars(env, expected):
    assert s3_configured(env) is expected


def test_store_from_env_off_or_missing_boto3(monkeypatch: pytest.MonkeyPatch):
    assert s3_store_from_env({}) is None
    monkeypatch.setitem(__import__("sys").modules, "boto3", None)  # force ImportError on import
    assert s3_store_from_env(S3_ENV) is None  # degraded, not raised


# ---------- key layout ----------


def test_key_layout():
    assert bundle_key("owner", "repo", COMMIT) == f"owner/repo/{COMMIT}.bundle"
    assert graph_key("owner", "repo", COMMIT) == f"owner/repo/{COMMIT}/graph.json"
    # P4: the graph key cannot byte-prefix-match the bundle key of any commit
    assert not bundle_key("owner", "repo", COMMIT).startswith(graph_key("owner", "repo", COMMIT))
    assert graph_key("owner", "repo", COMMIT + "x") != bundle_key("owner", "repo", COMMIT)


# ---------- S3Store against the stub client ----------


def test_has_is_exact_key_lookup():
    client = FakeS3Client()
    client._put("owner/repo/dead.beef.bundle", b"x")
    s3 = store(client)
    assert s3.has("owner/repo/dead.beef.bundle") is True
    # P4: a shared-prefix object must not satisfy a different key
    assert s3.has("owner/repo/dead.beef") is False
    assert client.head_calls == ["owner/repo/dead.beef.bundle", "owner/repo/dead.beef"]  # P14: head_object, single calls


def test_download_verifies_sha256(tmp_path):
    client = FakeS3Client()
    client._put(f"owner/repo/{COMMIT}/graph.json", b'{"nodes": [], "edges": []}')
    dest = tmp_path / "graph.json"
    store(client).download(f"owner/repo/{COMMIT}/graph.json", dest)
    assert dest.read_bytes() == b'{"nodes": [], "edges": []}'


def test_download_rejects_tampered_content(tmp_path):
    client = FakeS3Client()
    key = f"owner/repo/{COMMIT}.bundle"
    client._put(key, b"real bundle bytes")
    client.objects[key] = (b"tampered!", client.objects[key][1])  # keep the honest sha256 metadata
    dest = tmp_path / "bundle"
    with pytest.raises(S3StoreError, match="integrity check"):
        store(client).download(key, dest)
    assert not dest.exists()  # the damaged file is not left behind


def test_download_requires_stored_sha256(tmp_path):
    client = FakeS3Client()
    client.objects[f"owner/repo/{COMMIT}/graph.json"] = (b"{}", {})  # no metadata (P5: ETag never trusted)
    with pytest.raises(S3StoreError, match="no sha256 metadata"):
        store(client).download(f"owner/repo/{COMMIT}/graph.json", tmp_path / "graph.json")


def test_s3_errors_are_wrapped_friendly(tmp_path):
    client = FakeS3Client()
    key = f"owner/repo/{COMMIT}.bundle"
    client._put(key, b"x")
    client.fail_heads = {key: ClientError(403, "AccessDenied", "no readwrite on that bucket")}
    with pytest.raises(S3StoreError, match="readwrite permission"):
        store(client).has(key)
    client.fail_heads = {}
    client.fail_downloads = {key: ClientError(500, "InternalError", "boom")}
    with pytest.raises(S3StoreError, match=r"Downloading .* failed"):
        store(client).download(key, tmp_path / "b")
    client.fail_uploads = {key: ClientError(403, "AccessDenied")}
    src = tmp_path / "src"
    src.write_bytes(b"data")
    with pytest.raises(S3StoreError, match=r"Uploading .* failed"):
        store(client).upload(key, src)


def test_upload_roundtrip_and_calls(tmp_path):
    client = FakeS3Client()
    src = tmp_path / "payload"
    src.write_bytes(b"bundle-bytes")
    s3 = store(client)
    s3.upload("owner/repo/xyz.bundle", src)
    assert client.upload_calls == ["owner/repo/xyz.bundle"]
    got = tmp_path / "back"
    s3.download("owner/repo/xyz.bundle", got)
    assert got.read_bytes() == b"bundle-bytes"


# ---------- graph_build integration (fake subprocesses + real git bundle) ----------


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch):
    """Script the subprocess layer, except that clone-from-a-bundle runs for real
    (git must actually materialize the repo from the downloaded bundle)."""
    calls: list[list[str]] = []
    table: dict[tuple[str, ...], tuple[int, str, str]] = {}

    def script(prefix: tuple[str, ...], rc: int = 0, out: str = "", err: str = "") -> None:
        table[prefix] = (rc, out, err)

    async def fake(argv: list[str], timeout: float, cwd=None):
        calls.append(argv)
        if argv[:2] == ["git", "clone"] and any(a.endswith(".bundle") for a in argv[2:]):
            import subprocess

            proc = subprocess.run(argv, capture_output=True, text=True, check=False)
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        for prefix, (rc, out, err) in table.items():
            window = tuple(prefix)
            if any(tuple(argv[i : i + len(window)]) == window for i in range(len(argv) - len(window) + 1)):
                return rc, out, err
        raise AssertionError(f"unexpected subprocess: {argv}")

    monkeypatch.setattr(gt, "_run", fake)
    return calls, script


def _seed_github_repo(path: Path) -> str:
    """A real local git repo standing in for the GitHub clone; returns its HEAD sha."""
    import subprocess

    path.mkdir(parents=True)

    def run(*argv: str) -> str:
        result = subprocess.run(argv, cwd=str(path), capture_output=True, text=True, check=True)
        return result.stdout.strip()

    run("git", "init", "-q", "-b", "main", ".")
    run("git", "config", "user.email", "t@t")
    run("git", "config", "user.name", "t")
    (path / "code.py").write_text("def api():\n    return 1\n", encoding="utf-8")
    run("git", "add", ".")
    run("git", "commit", "-qm", "one")
    return run("git", "rev-parse", "HEAD")


def _real_clone_router(tmp_path: Path, source: Path, calls: list[list[str]], graph_bytes: bytes | None = None):
    """A fake _run: the GitHub-clone command keeps its real argv (depth, URL, target) but the URL
    is swapped for the local seed repo, so a genuine clone lands in the target directory and
    graph.json is laid down where the scripted extract would write it. rev-parse reads the real
    HEAD; everything else exits zero."""

    async def routing(argv, timeout, cwd=None):
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            import subprocess

            mapped = [argv[0], "clone", *argv[2:-2], str(source), argv[-1]]
            proc = subprocess.run(mapped, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
            if graph_bytes is not None:
                out_dir = pathlib.Path(argv[-1]) / "graphify-out"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "graph.json").write_bytes(graph_bytes)
            return 0, "done", ""
        if argv[1] == "-C" and "rev-parse" in argv:
            import subprocess

            out = subprocess.run([argv[0], *argv[3:]], cwd=argv[2], capture_output=True, text=True, check=True).stdout.strip()
            return 0, out, ""
        if argv[1] == "-C" and "bundle" in argv:
            import subprocess

            proc = subprocess.run([argv[0], *argv[3:]], cwd=argv[2], capture_output=True, text=True, check=False)
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        return 0, "", ""

    return routing


def _graph_json() -> bytes:
    return json.dumps({"nodes": [{"community": 1}, {"community": 1}], "edges": [{}]}).encode()


@pytest.fixture
def no_s3_env(monkeypatch: pytest.MonkeyPatch):
    """Guarantee the ambient environment never turns S3 on inside a test."""
    for name in (ENDPOINT_ENV, ACCESS_KEY_ENV, SECRET_ENV, REGION_ENV):
        monkeypatch.delenv(name, raising=False)


async def _require_public_ok(self, owner, repo):  # pragma: no cover - replaced per-test
    return {"private": False}


@pytest.mark.anyio
async def test_graph_build_degrades_without_s3(tmp_path, fake_run, monkeypatch, no_s3_env):
    """S3 off: the classic path, byte for byte. No ls-remote, no S3 client at all."""
    calls, script = fake_run
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    script(("clone",), out="done")
    script(("extract",), out="wrote graph")
    script(("rev-parse", "HEAD"), out=COMMIT)
    graph_dir = tmp_path / "repos" / "owner" / "repo" / "graphify-out"
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.json").write_text('{"nodes": [{"community": 1}], "edges": []}', encoding="utf-8")

    store_db = GraphStore(tmp_path / "graphs.db")
    seen = []

    def fake_from_env(env):
        seen.append(env)

    monkeypatch.setattr(gt, "s3_store_from_env", fake_from_env)
    result = await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert "owner/repo@" + COMMIT[:10] in result
    assert seen == [{"GH_MCP_DATA_DIR": str(tmp_path)}]
    kinds = [argv[1] for argv in calls if len(argv) > 1]
    assert "ls-remote" not in kinds and "bundle" not in kinds
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_restores_from_s3_without_github_clone(tmp_path, fake_run, monkeypatch, no_s3_env):
    """The acceptance path: empty machine, S3 has the commit — no GitHub clone, no extract."""
    calls, script = fake_run
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])  # must pass the availability check; never invoked
    commit = _seed_github_repo(tmp_path / "github-mirror" / "owner" / "repo")
    script(("ls-remote",), out=f"{commit}\tHEAD")

    client = FakeS3Client()
    # build the bundle exactly as _mirror_to_s3 would: HEAD ref only
    bundle = tmp_path / "seed.bundle"
    import subprocess

    subprocess.run(
        ["git", "bundle", "create", str(bundle), "HEAD"],
        cwd=str(tmp_path / "github-mirror" / "owner" / "repo"),
        capture_output=True,
        check=True,
    )
    client._put(bundle_key("owner", "repo", commit), bundle.read_bytes())
    client._put(graph_key("owner", "repo", commit), _graph_json())
    # the bundle clone runs as a REAL subprocess (not scripted), so script nothing else

    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    result = await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})

    assert "owner/repo@" + commit[:10] in result
    assert "2 nodes, 1 edges" in result
    registered = store_db.find("owner", "repo")
    assert registered is not None and registered.commit == commit

    kinds = [argv[1] for argv in calls if len(argv) > 1]
    assert kinds == ["ls-remote", "clone"]  # no GitHub clone, no graphify extract, no rev-parse
    clone_call = next(argv for argv in calls if argv[1] == "clone")
    assert clone_call[2].endswith(".bundle") and clone_call[3].endswith("repo")  # cloned from the downloaded bundle
    assert client.download_calls == [bundle_key("owner", "repo", commit), graph_key("owner", "repo", commit)]
    assert client.upload_calls == []  # restore path uploads nothing

    repo_dir = tmp_path / "repos" / "owner" / "repo"
    assert (repo_dir / ".git").exists()
    assert not any(p.name.endswith(".bundle") for p in repo_dir.parent.iterdir())  # temp bundle cleaned up
    # graph_query works: a real query call reads the restored graph.json
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    script(("query",), out="answer from the restored graph")
    answer = await gt.graph_query(store_db, registered.handle, "what is in the graph")
    assert "answer from the restored graph" in answer
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_s3_miss_builds_and_uploads(tmp_path, fake_run, monkeypatch, no_s3_env):
    """Commit not mirrored: ordinary clone + extract, then bundle and graph.json uploaded."""
    calls, script = fake_run
    commit = _seed_github_repo(tmp_path / "seed-repo")
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    script(("ls-remote",), out=f"{commit}\tHEAD")
    script(("clone",), out="done")
    script(("extract",), out="wrote graph")
    script(("rev-parse", "HEAD"), out=commit)

    # the github clone is replaced by a real local clone; graph.json is laid down at clone time
    graph_bytes = json.dumps({"nodes": [{"community": 1}], "edges": [{}]}).encode()
    monkeypatch.setattr(gt, "_run", _real_clone_router(tmp_path, tmp_path / "seed-repo", calls, graph_bytes))

    client = FakeS3Client()
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    result = await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert "owner/repo@" + commit[:10] in result

    assert bundle_key("owner", "repo", commit) in client.upload_calls
    assert graph_key("owner", "repo", commit) in client.upload_calls
    # uploaded bundle restores: clone it back from the stub's stored bytes
    import subprocess

    stored = tmp_path / "verify.bundle"
    stored.write_bytes(client.objects[bundle_key("owner", "repo", commit)][0])
    restored_dir = tmp_path / "restored"
    subprocess.run(["git", "clone", str(stored), str(restored_dir)], capture_output=True, check=True)
    revparse = subprocess.run(["git", "-C", str(restored_dir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    assert revparse.stdout.strip() == commit
    assert client.objects[graph_key("owner", "repo", commit)][0] == graph_bytes
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_restores_not_on_rebuild(tmp_path, fake_run, monkeypatch, no_s3_env):
    """rebuild=true re-clones from GitHub even when S3 has the commit; the upload still runs."""
    calls, script = fake_run
    commit = _seed_github_repo(tmp_path / "seed-repo")
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    script(("extract",), out="wrote graph")
    monkeypatch.setattr(gt, "_run", _real_clone_router(tmp_path, tmp_path / "seed-repo", calls, _graph_json()))

    client = FakeS3Client()
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))
    # pre-seed S3 as if a previous build had been mirrored
    client._put(bundle_key("owner", "repo", commit), b"stale")
    client._put(graph_key("owner", "repo", commit), b"stale")

    store_db = GraphStore(tmp_path / "graphs.db")
    result = await gt.graph_build(store_db, "owner", "repo", rebuild=True, env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert "owner/repo@" + commit[:10] in result
    kinds = [argv[1] for argv in calls if len(argv) > 1]
    assert "ls-remote" not in kinds  # no S3 consultation on rebuild
    assert bundle_key("owner", "repo", commit) in client.upload_calls  # S3 upload still happens
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_integrity_failure_cleans_up(tmp_path, fake_run, monkeypatch, no_s3_env):
    """Downloaded bundle is damaged: the error is wrapped, no repo dir, no store row."""
    _calls, script = fake_run
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    commit = _seed_github_repo(tmp_path / "seed-repo")
    script(("ls-remote",), out=f"{commit}\tHEAD")

    client = FakeS3Client()
    client.objects[bundle_key("owner", "repo", commit)] = (b"corrupt", {"sha256": hashlib.sha256(b"real").hexdigest()})
    client.objects[graph_key("owner", "repo", commit)] = (_graph_json(), {"sha256": hashlib.sha256(_graph_json()).hexdigest()})
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    with pytest.raises(gt.GraphifyError, match="integrity check"):
        await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert not (tmp_path / "repos" / "owner" / "repo").exists()
    assert store_db.find("owner", "repo") is None
    assert not any(p.name.endswith(".bundle") for p in (tmp_path / "repos" / "owner").iterdir())
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_s3_error_is_wrapped(tmp_path, fake_run, monkeypatch, no_s3_env):
    """A 403 (IAM-shaped) S3 failure surfaces as a friendly GraphifyError, not a bare botocore crash."""
    calls, _script = fake_run
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    commit = _seed_github_repo(tmp_path / "seed-repo")
    monkeypatch.setattr(gt, "_run", _real_clone_router(tmp_path, tmp_path / "seed-repo", calls, _graph_json()))

    client = FakeS3Client()
    client.fail_uploads = {bundle_key("owner", "repo", commit): ClientError(403, "AccessDenied")}
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    with pytest.raises(gt.GraphifyError, match="readwrite permission"):
        await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert store_db.find("owner", "repo") is None  # no row registered when the mirror step failed
    store_db.close()
