---
paths:
  - "src/gh_mcp/graph_store.py"
  - "tests/test_graph_tools.py"
  - "src/gh_mcp/observe.py"
  - "tests/test_observe.py"
  - "pyproject.toml"
  - "uv.lock"
  - "CHANGELOG.md"
  - ".github/workflows/ci.yml"
  - ".github/workflows/release.yml"
  - "Dockerfile"
---

# Store, schema and release (state discipline)

- SQLite is the authority index; S3 is the payload truth. Never duplicate index duty onto S3 (latest.json-pointer style was rejected, decision-0001).
- `graphs` schema changes land as a fresh `CREATE TABLE IF NOT EXISTS` with the full final column set; there is no migration path — an old-schema db is deleted by decision (user ruling, 2026-12-05), so the only supported upgrade is a clean data dir.
- Record writes happen after the payload succeeds: store.put follows a completed build/restore/mirror, so a failed upload leaves no orphan row and the next build retries.
- `INSERT` uses named columns, never positional tuples — column-order drift is silent otherwise.
- LRU ordering is `last_used`, refreshed only on successful use (query success path, not failure; exit 3/4 must not refresh — P-verify).
- Concurrency is single-writer, last-writer-wins, no locks; concurrent builds of one repository race benignly (both handles work). Do not add lock files or sentinels (rejected per awslabs precedent).
- Observability conventions: httpx metrics use stable semconv (`http.client.request.duration`, seconds); `OTEL_SEMCONV_STABILITY_OPT_IN=http` with operator values winning; metrics middleware skips streaming/subscription methods.
- Release chain: tag `v*` → Release workflow (tests first, then image) → mutable major tag (`:0.5`) pushed to ghcr; deployments pin the compose image line per release (fleet face does the sed).
- CHANGELOG: Keep-a-Changelog format; every version section gets its heading at release time — nothing ships from a swollen Unreleased block; the 0.4.4 section was reconstructed after the fact as the cautionary tale.
- Deployment data location is a bind mount (`/opt/gh-mcp/data` → `/app/data`), not a docker volume; before touching production state, `docker inspect` the Mounts section first (judgment: deleted the wrong volume once, P20).
