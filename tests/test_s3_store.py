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
from datetime import datetime, timezone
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
    """Answers head_object / download_file / upload_file / list_objects_v2 / delete_object
    like boto3, over real bytes."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.head_calls: list[str] = []
        self.download_calls: list[str] = []
        self.upload_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.fail_heads: dict[str, Exception] = {}
        self.fail_downloads: dict[str, Exception] = {}
        self.fail_uploads: dict[str, Exception] = {}
        self.fail_deletes: dict[str, Exception] = {}
        self.list_fail: Exception | None = None
        self.mtimes: dict[str, datetime] = {}
        self.page_size: int | None = None  # None = one page; an int forces pagination

    def _put(self, key: str, data: bytes) -> None:
        digest = hashlib.sha256(data).hexdigest()
        self.objects[key] = (data, {"sha256": digest})

    def _last_modified(self, key: str) -> datetime:
        return self.mtimes.get(key, datetime(2020, 1, 1, tzinfo=timezone.utc))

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

    def list_objects_v2(self, Bucket: str, Prefix: str, ContinuationToken: str | None = None) -> dict[str, Any]:
        assert Bucket == BUCKET
        if self.list_fail is not None:
            raise self.list_fail
        keys = sorted(k for k in self.objects if k.startswith(Prefix))
        start = keys.index(ContinuationToken) if ContinuationToken else 0
        page = keys[start : start + self.page_size] if self.page_size else keys[start:]
        truncated = bool(self.page_size) and start + (self.page_size or 0) < len(keys)
        token = keys[start + self.page_size] if truncated else None
        return {
            "Contents": [{"Key": key, "LastModified": self._last_modified(key)} for key in page],
            "IsTruncated": truncated,
            **({"NextContinuationToken": token} if truncated else {}),
        }

    def delete_object(self, Bucket: str, Key: str) -> None:
        assert Bucket == BUCKET
        self.delete_calls.append(Key)
        if Key in self.fail_deletes:
            raise self.fail_deletes[Key]
        self.objects.pop(Key, None)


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
    assert client.head_calls == ["owner/repo/xyz.bundle"]  # the read-back checked what the store now serves
    got = tmp_path / "back"
    s3.download("owner/repo/xyz.bundle", got)
    assert got.read_bytes() == b"bundle-bytes"


class ManglingS3Client(FakeS3Client):
    """Serves the uploaded bytes but a dishonest sha256 metadata — the read-back must catch it."""

    def upload_file(self, Filename: str, Bucket: str, Key: str, ExtraArgs: dict | None = None, Config: Any = None) -> None:
        super().upload_file(Filename, Bucket, Key, ExtraArgs, Config)
        data, _metadata = self.objects[Key]
        self.objects[Key] = (data, {"sha256": "0" * 64})


def test_upload_readback_mismatch_deletes_and_raises(tmp_path):
    client = ManglingS3Client()
    src = tmp_path / "payload"
    src.write_bytes(b"bundle-bytes")
    with pytest.raises(S3StoreError, match="upload read-back"):
        store(client).upload("owner/repo/xyz.bundle", src)
    assert "owner/repo/xyz.bundle" not in client.objects  # the mismatched copy did not survive


def test_upload_readback_delete_failure_still_raises(tmp_path):
    key = "owner/repo/xyz.bundle"
    client = ManglingS3Client()
    client.fail_deletes = {key: ClientError(403, "AccessDenied")}
    src = tmp_path / "payload"
    src.write_bytes(b"bundle-bytes")
    with pytest.raises(S3StoreError, match="upload read-back"):  # the read-back error, not the delete failure
        store(client).upload(key, src)
    assert key in client.objects  # the delete failed; it was logged, and the raise still happened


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
    # called once for the mirror decision and once more by the eviction guard; both with our env
    assert seen and all(env == {"GH_MCP_DATA_DIR": str(tmp_path)} for env in seen)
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
    # the shallow marker is written so a later rebundle of the restored repo traverses
    # no missing parents (git < 2.4x dies with "Failed to traverse parents" without it)
    assert (repo_dir / ".git" / "shallow").read_text().strip() == commit
    import subprocess

    rebundle = tmp_path / "rebundle.bundle"
    subprocess.run(
        ["git", "-C", str(repo_dir), "bundle", "create", str(rebundle), "HEAD"],
        capture_output=True,
        check=True,
    )
    assert rebundle.is_file()  # restore → rebundle roundtrip works (S3-miss fallback needs it)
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
async def test_graph_build_bundle_verify_gate_blocks_upload(tmp_path, fake_run, monkeypatch, no_s3_env):
    """K1: the fresh bundle must pass `git bundle verify` before it is uploaded. The
    clone below cannot vouch for its own bundle (the created file is trashed), so a
    real git verify fails — and nothing reaches the store."""
    calls, _script = fake_run
    _seed_github_repo(tmp_path / "seed-repo")  # a real repo to clone; its HEAD is read by the real rev-parse
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])

    router = _real_clone_router(tmp_path, tmp_path / "seed-repo", calls, _graph_json())

    async def corrupting(argv, timeout, cwd=None):
        if len(argv) >= 6 and argv[1] == "-C" and argv[3:5] == ["bundle", "create"]:
            code, out, err = await router(argv, timeout, cwd)  # a real bundle gets created…
            pathlib.Path(argv[5]).write_bytes(b"definitely not a git bundle")  # …and then damaged on disk
            return code, out, err
        return await router(argv, timeout, cwd)

    monkeypatch.setattr(gt, "_run", corrupting)

    client = FakeS3Client()
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    with pytest.raises(gt.GraphifyError, match="bundle verify"):
        await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert any("verify" in argv for argv in calls)  # the verify really ran (real git, real failure)
    assert client.upload_calls == []  # nothing left the machine
    assert not client.objects
    assert store_db.find("owner", "repo") is None  # no row without a mirror
    assert not any(p.name.endswith(".bundle") for p in (tmp_path / "repos" / "owner").iterdir())  # temp bundle cleaned
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_rebuild_restores_when_mirrored(tmp_path, fake_run, monkeypatch, no_s3_env):
    """rebuild=true still restores when the mirror already holds GitHub's current HEAD:
    ls-remote names that HEAD, so a mirror hit is the latest commit — no GitHub clone,
    no extract. Nothing is re-uploaded either."""
    calls, script = fake_run
    commit = _seed_github_repo(tmp_path / "github-mirror" / "owner" / "repo")
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])  # availability check only; never invoked
    script(("ls-remote",), out=f"{commit}\tHEAD")

    client = FakeS3Client()
    import subprocess

    bundle = tmp_path / "seed.bundle"
    subprocess.run(
        ["git", "bundle", "create", str(bundle), "HEAD"],
        cwd=str(tmp_path / "github-mirror" / "owner" / "repo"),
        capture_output=True,
        check=True,
    )
    client._put(bundle_key("owner", "repo", commit), bundle.read_bytes())
    client._put(graph_key("owner", "repo", commit), _graph_json())
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    result = await gt.graph_build(store_db, "owner", "repo", rebuild=True, env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert "owner/repo@" + commit[:10] in result
    kinds = [argv[1] for argv in calls if len(argv) > 1]
    assert kinds == ["ls-remote", "clone"]  # no GitHub clone, no extract, no rev-parse
    clone_call = next(argv for argv in calls if argv[1] == "clone")
    assert clone_call[2].endswith(".bundle")  # restored from the mirror, not from GitHub
    assert client.upload_calls == []  # the exact snapshot is already mirrored
    registered = store_db.find("owner", "repo")
    assert registered is not None and registered.mirrored
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_rebuild_rebuilds_when_mirror_is_stale(tmp_path, fake_run, monkeypatch, no_s3_env):
    """rebuild=true with the mirror holding an older commit: the ordinary GitHub path runs
    (clone + extract) and the fresh snapshot is uploaded."""
    calls, script = fake_run
    commit = _seed_github_repo(tmp_path / "seed-repo")
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    script(("ls-remote",), out=f"{commit}\tHEAD")
    script(("extract",), out="wrote graph")
    monkeypatch.setattr(gt, "_run", _real_clone_router(tmp_path, tmp_path / "seed-repo", calls, _graph_json()))

    client = FakeS3Client()
    # the mirror holds some older commit, not the current HEAD
    client._put(bundle_key("owner", "repo", "1" * 40), b"old")
    client._put(graph_key("owner", "repo", "1" * 40), b"old")
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    result = await gt.graph_build(store_db, "owner", "repo", rebuild=True, env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert "owner/repo@" + commit[:10] in result
    kinds = [argv[1] for argv in calls if len(argv) > 1]
    assert kinds == ["ls-remote", "clone", "extract", "-C", "-C", "-C"]  # GitHub clone + extract; rev-parse, bundle create, bundle verify
    assert bundle_key("owner", "repo", commit) in client.upload_calls  # fresh snapshot uploaded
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
    # transport damage, not a poisoned object: the stored keys are left entirely alone
    # (a retry may yet download intact bytes)
    assert client.delete_calls == []
    assert bundle_key("owner", "repo", commit) in client.objects
    assert graph_key("owner", "repo", commit) in client.objects
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_poisoned_bundle_self_heals(tmp_path, fake_run, monkeypatch, no_s3_env, caplog):
    """K6: a stored bundle whose SHA-256 verifies but that git cannot clone (here: honest
    metadata over garbage bytes) is a poisoned object — the bundle key is deleted from the
    store, graph.json survives, and the build falls back to the ordinary GitHub path,
    whose fresh snapshot re-mirrors a good bundle."""
    calls, _script = fake_run
    commit = _seed_github_repo(tmp_path / "seed-repo")
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])

    router = _real_clone_router(tmp_path, tmp_path / "seed-repo", calls, _graph_json())

    async def routing(argv, timeout, cwd=None):
        if argv[:2] == ["git", "ls-remote"]:
            return 0, f"{commit}\tHEAD", ""
        if argv[:2] == ["git", "clone"] and any(a.endswith(".bundle") for a in argv[2:]):
            import subprocess

            proc = subprocess.run(argv, capture_output=True, text=True, check=False)  # real: fails on the garbage
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        return await router(argv, timeout, cwd)

    monkeypatch.setattr(gt, "_run", routing)

    client = FakeS3Client()
    # byte-perfect garbage: _put records the honest sha256, so the download verification
    # passes — only a real git clone discovers the content is unusable
    client._put(bundle_key("owner", "repo", commit), b"byte-perfect garbage: not a bundle")
    client._put(graph_key("owner", "repo", commit), _graph_json())
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    result = await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})

    assert "owner/repo@" + commit[:10] in result  # the build completed via the fallback
    assert any("poisoned" in record.message for record in caplog.records)  # the diagnosis was logged
    assert client.delete_calls == [bundle_key("owner", "repo", commit)]  # the poisoned bundle only
    assert graph_key("owner", "repo", commit) in client.objects  # graph.json is never the poison target
    assert bundle_key("owner", "repo", commit) in client.upload_calls  # a good bundle replaced it
    assert any(argv[1:3] == ["clone", "--depth"] for argv in calls)  # the GitHub fallback clone ran
    registered = store_db.find("owner", "repo")
    assert registered is not None and registered.mirrored and registered.commit == commit
    store_db.close()


@pytest.mark.anyio
async def test_graph_build_poisoned_bundle_delete_failure_still_falls_back(tmp_path, fake_run, monkeypatch, no_s3_env):
    """The poisoned-bundle delete failing must not block the fallback: the build still
    completes via GitHub (the delete failure is logged and swallowed)."""
    calls, _script = fake_run
    commit = _seed_github_repo(tmp_path / "seed-repo")
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])

    router = _real_clone_router(tmp_path, tmp_path / "seed-repo", calls, _graph_json())

    async def routing(argv, timeout, cwd=None):
        if argv[:2] == ["git", "ls-remote"]:
            return 0, f"{commit}\tHEAD", ""
        if argv[:2] == ["git", "clone"] and any(a.endswith(".bundle") for a in argv[2:]):
            import subprocess

            proc = subprocess.run(argv, capture_output=True, text=True, check=False)
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        return await router(argv, timeout, cwd)

    monkeypatch.setattr(gt, "_run", routing)

    client = FakeS3Client()
    key = bundle_key("owner", "repo", commit)
    client._put(key, b"byte-perfect garbage: not a bundle")
    client._put(graph_key("owner", "repo", commit), _graph_json())
    client.fail_deletes = {key: ClientError(403, "AccessDenied")}
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    store_db = GraphStore(tmp_path / "graphs.db")
    result = await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})

    assert "owner/repo@" + commit[:10] in result  # the fallback still ran to completion
    assert key in client.objects  # the undeletable poison stays (logged, non-fatal)
    registered = store_db.find("owner", "repo")
    assert registered is not None and registered.mirrored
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


# ---------- list_prefix / delete ----------


def test_list_prefix_pages_and_returns_keys_with_mtime():
    client = FakeS3Client()
    for i, commit in enumerate(["a" * 40, "b" * 40, "c" * 40, "d" * 40]):
        client._put(bundle_key("owner", "repo", commit), b"b")
        client.mtimes[bundle_key("owner", "repo", commit)] = datetime(2026, 1, i + 1, tzinfo=timezone.utc)
    client._put("other/repo/x.json", b"n")  # different owner: outside the prefix

    entries = store(client).list_prefix("owner/repo/")
    assert [key for key, _when in entries] == [
        f"owner/repo/{'a' * 40}.bundle",
        f"owner/repo/{'b' * 40}.bundle",
        f"owner/repo/{'c' * 40}.bundle",
        f"owner/repo/{'d' * 40}.bundle",
    ]
    assert entries[0][1] == datetime(2026, 1, 1, tzinfo=timezone.utc)

    # forced pagination: pages of one object each still collect everything
    client.page_size = 1
    paged = store(client).list_prefix("owner/repo/")
    assert [key for key, _when in paged] == [key for key, _when in entries]


def test_list_prefix_and_delete_wrap_errors():
    client = FakeS3Client()
    client._put("owner/repo/x", b"1")
    client.list_fail = ClientError(500, "InternalError", "boom")
    with pytest.raises(S3StoreError, match=r"Listing .* failed"):
        store(client).list_prefix("owner/repo/")
    client.list_fail = None
    client.fail_deletes = {"owner/repo/x": ClientError(403, "AccessDenied")}
    with pytest.raises(S3StoreError, match=r"Deleting .* failed"):
        store(client).delete("owner/repo/x")


# ---------- S3 history pruning ----------


@pytest.mark.anyio
async def test_prune_s3_history_keeps_newest_commits_only(monkeypatch, no_s3_env):
    """4 commits x 2 objects, keep 3: only the oldest commit's two objects go, and
    exactly those keys — nothing under a lookalike key is ever touched (P4)."""
    client = FakeS3Client()
    commits = {i: chr(ord("a") + i) * 40 for i in range(4)}
    for i, commit in commits.items():
        for key in (bundle_key("owner", "repo", commit), graph_key("owner", "repo", commit)):
            client._put(key, b"data")
            client.mtimes[key] = datetime(2026, 1, i + 1, tzinfo=timezone.utc)  # commit 0 is oldest
    # lookalikes under the same prefix that must never be deleted
    client._put("owner/repo/not-a-commit.bundle", b"x")
    client._put("owner/repo/" + "g" * 45 + ".bundle", b"x")  # 45 chars but 'g' is not a hex digit
    client._put("owner/repo/" + "z" * 30 + "/graph.json", b"x")  # 30-char "commit"
    client._put("owner/repo/notes.txt", b"x")
    s3 = S3Store(client)

    await gt._prune_s3_history(s3, "owner", "repo", {gt.S3_KEEP_COMMITS_ENV: "3"})

    assert sorted(client.delete_calls) == sorted([bundle_key("owner", "repo", commits[0]), graph_key("owner", "repo", commits[0])])
    for i in (1, 2, 3):
        assert bundle_key("owner", "repo", commits[i]) in client.objects
        assert graph_key("owner", "repo", commits[i]) in client.objects
    assert "owner/repo/not-a-commit.bundle" in client.objects
    assert "owner/repo/notes.txt" in client.objects


@pytest.mark.anyio
async def test_prune_s3_history_disabled_and_best_effort(monkeypatch, no_s3_env):
    client = FakeS3Client()
    for i in range(4):
        commit = chr(ord("a") + i) * 40
        for key in (bundle_key("owner", "repo", commit), graph_key("owner", "repo", commit)):
            client._put(key, b"data")
            client.mtimes[key] = datetime(2026, 1, i + 1, tzinfo=timezone.utc)  # 'a' is the oldest
    s3 = S3Store(client)

    await gt._prune_s3_history(s3, "owner", "repo", {gt.S3_KEEP_COMMITS_ENV: "0"})  # disabled
    assert client.delete_calls == []

    # a listing failure is logged and swallowed, never fatal
    client.list_fail = ClientError(500, "InternalError", "boom")
    await gt._prune_s3_history(s3, "owner", "repo", {gt.S3_KEEP_COMMITS_ENV: "3"})
    client.list_fail = None

    # one delete failing: the sibling still goes, and the failed object stays in the store
    doomed = bundle_key("owner", "repo", "a" * 40)
    client.delete_calls.clear()
    client.fail_deletes = {doomed: ClientError(500, "InternalError", "boom")}
    await gt._prune_s3_history(s3, "owner", "repo", {gt.S3_KEEP_COMMITS_ENV: "3"})
    assert graph_key("owner", "repo", "a" * 40) in client.delete_calls  # its sibling still deleted
    assert doomed in client.objects  # the failed delete left the bundle behind
    for i in (1, 2, 3):  # the three newest commits are kept whole
        commit = chr(ord("a") + i) * 40
        assert bundle_key("owner", "repo", commit) in client.objects
        assert graph_key("owner", "repo", commit) in client.objects


@pytest.mark.anyio
async def test_prune_s3_history_runs_after_upload(tmp_path, fake_run, monkeypatch, no_s3_env):
    """The GC pass is wired into graph_build's upload path."""
    calls, script = fake_run
    commit = _seed_github_repo(tmp_path / "seed-repo")
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    script(("ls-remote",), out=f"{commit}\tHEAD")
    script(("extract",), out="wrote graph")
    monkeypatch.setattr(gt, "_run", _real_clone_router(tmp_path, tmp_path / "seed-repo", calls, _graph_json()))

    client = FakeS3Client()
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    pruned: list[str] = []

    async def fake_prune(_s3, owner, repo, env):
        pruned.append(f"{owner}/{repo}")

    monkeypatch.setattr(gt, "_prune_s3_history", fake_prune)
    store_db = GraphStore(tmp_path / "graphs.db")
    await gt.graph_build(store_db, "owner", "repo", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert pruned == ["owner/repo"]
    assert store_db.find("owner", "repo").mirrored is True
    store_db.close()


# ---------- graph_query on-demand refetch ----------


@pytest.mark.anyio
async def test_graph_query_refetches_missing_graph_json(tmp_path, fake_run, monkeypatch, no_s3_env):
    """Local graph.json deleted, record mirrored: the query refetches just the graph
    from S3 and answers — no bundle, no clone, no rebuild."""
    calls, script = fake_run
    monkeypatch.setattr(gt, "_graphify_command", lambda: ["graphify"])
    graph_bytes = _graph_json()
    commit = "c" * 40
    client = FakeS3Client()
    client._put(bundle_key("owner", "repo", commit), b"bundle-bytes")
    client._put(graph_key("owner", "repo", commit), graph_bytes)
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))

    graph_path = tmp_path / "repos" / "owner" / "repo" / "graphify-out" / "graph.json"
    graph_path.parent.mkdir(parents=True)
    store_db = GraphStore(tmp_path / "graphs.db")
    store_db.put(
        gt.GraphRecord(
            handle="graph_refetch",
            owner="owner",
            repo="repo",
            repo_dir=str(tmp_path / "repos" / "owner" / "repo"),
            graph_path=str(graph_path),
            commit=commit,
            built_at=1.0,
            mirrored=True,
            last_used=0.0,
        ),
    )
    script(("query",), out="answer after refetch")

    answer = await gt.graph_query(store_db, "graph_refetch", "what is here", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    assert "answer after refetch" in answer
    assert graph_path.read_bytes() == graph_bytes  # refetched to the original path
    assert client.download_calls == [graph_key("owner", "repo", commit)]  # graph only, never the bundle
    kinds = [argv[1] for argv in calls if len(argv) > 1]
    assert kinds == ["query"]  # no clone, no extract, no rebuild
    store_db.close()


@pytest.mark.anyio
async def test_graph_query_missing_file_without_mirror_still_errors(tmp_path, fake_run, monkeypatch, no_s3_env):
    """Unmirrored record, no S3: the missing file stays the same informative error."""
    _calls, _script = fake_run
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: None)
    graph_path = tmp_path / "repos" / "owner" / "repo" / "graphify-out" / "graph.json"
    store_db = GraphStore(tmp_path / "graphs.db")
    store_db.put(
        gt.GraphRecord(
            handle="graph_gone",
            owner="owner",
            repo="repo",
            repo_dir=str(tmp_path / "repos" / "owner" / "repo"),
            graph_path=str(graph_path),
            commit="c" * 40,
            built_at=1.0,
        ),
    )
    with pytest.raises(gt.GraphifyError, match="missing"):
        await gt.graph_query(store_db, "graph_gone", "q", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    store_db.close()


@pytest.mark.anyio
async def test_graph_query_refetch_failure_falls_back_to_error(tmp_path, fake_run, monkeypatch, no_s3_env):
    """Mirrored record but the S3 download fails: the ordinary missing-file error follows."""
    _calls, _script = fake_run
    commit = "c" * 40
    client = FakeS3Client()
    client.objects[graph_key("owner", "repo", commit)] = (b"gone", {"sha256": "0" * 64})  # tampered: download fails
    monkeypatch.setattr(gt, "s3_store_from_env", lambda env: S3Store(client))
    graph_path = tmp_path / "repos" / "owner" / "repo" / "graphify-out" / "graph.json"
    store_db = GraphStore(tmp_path / "graphs.db")
    store_db.put(
        gt.GraphRecord(
            handle="graph_gone2",
            owner="owner",
            repo="repo",
            repo_dir=str(tmp_path / "repos" / "owner" / "repo"),
            graph_path=str(graph_path),
            commit=commit,
            built_at=1.0,
            mirrored=True,
        ),
    )
    with pytest.raises(gt.GraphifyError, match="missing"):
        await gt.graph_query(store_db, "graph_gone2", "q", env={"GH_MCP_DATA_DIR": str(tmp_path)})
    store_db.close()
