---
paths:
  - "src/gh_mcp/s3_store.py"
  - "src/gh_mcp/graphify_tools.py"
  - "tests/test_s3_store.py"
---

# S3 bundle mirror (graph persistence discipline)

- Bundle is always HEAD-only: `git bundle create <path> HEAD` — a `--all` bundle of a depth-1 clone is unclonable (judgment: impl E2E + verify repro, 2026-12-05).
- After `git clone <bundle>`, write `<repo>/.git/shallow` = commit — a bundle clone has no shallow boundary and a later rebundle dies with `Failed to traverse parents` on git < 2.4x (judgment: bookworm 2.39 in production, P19).
- Key equality is exact-key only: `head_object` the full key; never `list(prefix)` matching — `feature`/`feature-A` collide (judgment: awslabs #45).
- Downloads verify the stored SHA-256 against file content; never trust ETag (P5). Uploads pass a file path, never an open stream — stream bodies are not replayable on retry (dekobon #301).
- Upload is two-gated: `git bundle verify` before the bundle goes in (a prefilter — bit-flipped packs pass it, quill-router judgment) and a metadata read-back after every put (mismatch = delete + raise). A verified-but-unclonable bundle on restore is poisoned: delete that bundle key, fall back to GitHub, let the next build re-mirror — never loop on a bad object (K1/K6).
- One object per PUT, no multipart: transfer threshold stays above bundle size; RustFS MPU under concurrency is a known weak zone (#8822/#9936). No `head_bucket` — single-object `head_object` (P14).
- The bucket name is the `BUCKET` constant (`gh-mcp-data`); never take it from env or config — the credential's readwrite policy is bucket-wide, the hardcoded name is the guardrail.
- S3 is opt-in: enabled only when all four `AWS_*` env vars are present AND boto3 imports; any other state is the ordinary local-only path, byte-for-byte unchanged (test asserts the subprocess sequence).
- Local repos/ is a cache, S3 is the truth: eviction may only remove directories whose records are all mirrored; a directory holding any unmirrored record stays (that record's only copy is in it).
- A build never evicts the directory it just produced (`keep_dir`); evicting it would make a successful build fail at its own summary read (P16).
- `graph_query` refetches a missing graph.json (only the graph key, never the bundle) when the record is mirrored; failure keeps the ordinary "missing" message.
- GC (`GH_MCP_S3_KEEP_COMMITS`) deletes only keys matching `owner/repo/<40-64 hex>(.bundle|/graph.json)` — per-repo `re.escape` + fullmatch; a GC failure logs a warning and never fails the build.
- Every directory removal goes through `_rmtree` (clears the read-only bit and retries): git marks pack files read-only and plain `shutil.rmtree` dies on Windows (P17); on Python ≤3.11 it uses `onerror` (`onexc` is 3.12+, P-catch from the CI matrix).
- Tests never touch a real endpoint or real credentials: inject the FakeS3Client stub; git bundle/clone subprocesses run for real.
- Live-fire differences found only in production belong here: local git 2.56 passing what bookworm 2.39 fails — assume the oldest supported git is the real target, not the dev box's (P19 lesson).
