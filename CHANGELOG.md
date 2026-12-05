# Changelog

Notable changes to gh-mcp. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [Unreleased]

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
