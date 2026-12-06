# Changelog

Notable changes to gh-mcp. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

### Added

- Read-surface completion, modeled on the official github/github-mcp-server tool semantics:
  - `get_pull_request` grows a `detail` parameter — `none` (default, unchanged behavior), `stats` (changed-file list: name, status, +adds/-dels per file, up to 100 files, deliberately without patch text) and `full_patch` (the full diff fetched with `Accept: application/vnd.github.diff` and rendered as raw text in a diff code block — never JSON-wrapped — clipped to 20,000 characters, file list unaffected). Large diffs are not paginated (official #625 ruling); the character budget and a truncation note pointing at the URL protect the model context instead.
  - `get_issue` grows `comments` (conversation comments, up to 100; the same endpoint serves a PR's conversation comments, with a note that diff-line comments are read via `get_pull_request`); `get_pull_request` grows `review_comments` (inline comments on the diff) and `reviews` (submitted reviews: state, author, summary), each capped at 100 per call.
  - New tool `get_commit`: message, author, date and the touched files (up to 300, GitHub's cap) with a `detail` level — `stats` (default, no patches), `full_patch` (per-file patches within a shared 20,000-character budget), `none` (metadata only). Comment bodies follow the existing 100-line description discipline.
- The visibility check now runs alongside every requested view's request concurrently (same get_file_contents pattern); a private repository is still refused before any content is returned.

### Fixed

- S3 mirror poisoning, upload side: a freshly created bundle must pass `git bundle verify` against the clone that produced it before it is uploaded (a working clone that cannot vouch for its own bundle is damaged and was previously mirrored anyway), and `S3Store.upload` now reads the object's SHA-256 metadata back after the PUT and compares it with the local hash — a mismatch deletes the object and fails the build instead of leaving a bad copy in the store. verify checks prerequisite satisfiability only (bit-flipped packs can pass it), which is why the read-back exists as the second gate.
- S3 mirror poisoning, restore side: a mirrored bundle whose SHA-256 verifies byte-perfect but that git still cannot clone is treated as a poisoned object — the bundle is deleted from the store (graph.json stays, it is small and independent) and the build falls back to the ordinary GitHub clone, which re-mirrors a good bundle on success. Transport damage (a download that fails its SHA-256 check) still raises and leaves the stored object alone, since a retry may succeed; a delete failure on the poisoned bundle is logged and never blocks the fallback.

## [0.5.1] — 2026-12-05

### Fixed

- Restoring from an S3 bundle now writes the `.git/shallow` marker: a repo cloned from a HEAD-only bundle has no shallow boundary, so a later re-mirror of that repo died with `Failed to traverse parents` on git < 2.4x (the bookworm container's 2.39). Found on the production deploy.
- `shutil.rmtree(onexc=…)` is Python 3.12+; on 3.10/3.11 the read-only-bit helper now falls back to `onerror` (CI matrix caught the TypeError).

## [0.5.0] — 2026-12-05

### Added

- S3 persistence for graph builds, opt-in via the four `AWS_*` environment variables plus the `[s3]` extra (boto3, path-style, SigV4): each build mirrors a HEAD-only git bundle and its graph.json to the bucket under `owner/repo/<commit>`, and a later build (rebuild included) whose remote HEAD is already mirrored restores from S3 — no GitHub clone, no re-extraction. SHA-256 content verification on download, exact-key lookups, single-PUT uploads, all S3 errors surfaced as GraphifyError. Without S3 configured, behavior is unchanged. Decision record: vault gh-mcp/decision-0001.
- Bounded growth: local `repos/` becomes an LRU cache under `GH_MCP_REPO_CACHE_MB` (default 2048, 0 disables) — mirrored directories are evicted least-recently-used first, and `graph_query` refetches a missing graph.json from S3 on demand. On the S3 side each repository keeps only the newest `GH_MCP_S3_KEEP_COMMITS` commits (default 3, 0 disables). `graph_list` and build output mark mirrored records with `[s3]`.

### Fixed

- Windows: git marks `.git/objects/pack` files read-only, which made rebuilds and cache evictions die with PermissionError — directory removals now clear the read-only bit and retry.
- Self-eviction guard: a build never evicts the directory it just produced (previously a tiny cache budget could make a fully successful build fail at its own summary read and trap every rebuild retry).

## [0.4.4] — 2026-12-05

### Fixed

- `__version__` was hardcoded and drifted to 0.2.0 while the package was at 0.4.x — `--version`, the MCP `initialize` handshake and the `service.version` telemetry attribute all reported the stale number, which made release-to-release comparisons meaningless. It now resolves from the installed package metadata.
- Observability: httpx metrics now use the stable HTTP semantic conventions — `http.client.request.duration` in seconds instead of the legacy `http.client.duration` in milliseconds — so the GitHub-API latency histogram reads in the same unit as `mcp.request_duration` and mixed dashboards no longer show a 1000× illusion (743 ms looked like 743 s). The opt-in is set via `OTEL_SEMCONV_STABILITY_OPT_IN=http` (operator-provided values win).
- `search_commits` no longer claims qualifiers-only queries are always refused (a plain `repo:` query works; only some qualifier combinations are rejected). Tool description and READMEs corrected.
- The "result set may be incomplete" note is no longer printed for empty search results — it was noise when there was nothing to be incomplete about.
- Metrics middleware skips streaming/subscription methods: an open `subscriptions/listen` SSE connection was recorded as the slowest "request" (825 s) and dominated every latency ranking.

### Added

- `skills/gh-research/`: a standard Agent Skills-format skill (SKILL.md + reference.md, agentskills.io spec, structured after anthropics/skills and openserv-labs/skills precedents) teaching agents the precedent-research workflow across all eleven tools.

### Performance

- `get_file_contents`, `get_issue` and `get_pull_request` now send their visibility check and content request concurrently instead of serially: measured end-to-end latency on the deployed service dropped 39–62% (get_issue 1404→856 ms, get_file_contents 2204→846 ms in OpenObserve traces). A private repository is still refused — the visibility error is raised before any content is returned — only the parallel request itself now also goes out.

## [0.4.4] — 2026-12-05

### Added

- Optional observability (0.4.0), gated by `OPENOBSERVE_URL` and shipped as the `[observability]` extra: per-message MCP spans (via the SDK's OpenTelemetry middleware), `mcp_requests` / `mcp_request_duration` metrics from a custom middleware (in-band tool errors count as errors), httpx spans for GitHub API calls, and WARNING+ process logs — all to a shared OpenObserve backend, distinguished by `OTEL_SERVICE_NAME`.
- Graph tools, built on the Graphify library (optional `[graph]` extra): `graph_build` turns a public repository into a queryable knowledge graph under an opaque handle, `graph_query` answers questions by traversing it, `graph_list` recalls what is built. State lives under one data directory (`GH_MCP_DATA_DIR`, default `~/.gh-mcp`); the handle pattern keeps the server stateless per request.
- `search_commits`: search commits in public repositories, with `author-date`/`committer-date` sorting; private-repository matches are dropped client-side.
- Docker image and `gh-mcp-http` entry point: the same tools as a remote MCP server over Streamable HTTP (`/mcp`, stateless), with optional pre-shared bearer-token authentication (`GH_MCP_BEARER_TOKEN`).

## [0.2.0] — 2026-11-27

### Added

- `search_issues` and `search_pull_requests`: issue/PR search in public repositories, with comments/reactions/created/updated sorting and one-line description excerpts.
- `get_issue` and `get_pull_request`: read one issue or PR with its description (clipped to 100 lines).
- `get_file_contents` grows `recursive` (repository subtree, up to 400 entries), `start_line`/`end_line` windows and branch/tag/commit `ref`.

### Changed

- **Breaking:** renamed from `gh-search-mcp` to `gh-mcp` (Python package `gh_search_mcp` → `gh_mcp`). The `uv tool install` command and import paths change accordingly.

## [0.1.0] — 2026-11-25

### Added

- Read-only stdio MCP server with `search_repositories`, `search_code` and `get_file_contents`.
- Public-only guarantee: queries carry `is:public`, private code matches are dropped, and content endpoints refuse non-public repositories.
- Anonymous mode: repository search works without a token; code search explains that GitHub requires one.
