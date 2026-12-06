---
paths:
  - "src/gh_mcp/server.py"
  - "src/gh_mcp/__init__.py"
  - "src/gh_mcp/__main__.py"
  - "src/gh_mcp/github.py"
  - "src/gh_mcp/http.py"
  - "src/gh_mcp/render.py"
  - "tests/test_server.py"
  - "tests/test_github.py"
  - "tests/test_http.py"
  - "tests/test_render.py"
  - "tests/test_file_contents.py"
  - "tests/test_issues.py"
  - "tests/conftest.py"
  - "tests/fake_github.py"
---

# Server conventions (tool surface discipline)

- Every tool is read-only and public-only: queries carry `is:public`, private matches are dropped client-side, and content endpoints refuse non-public repositories before any fetch — the same guard runs before a graph clone.
- Tool errors are user-facing: raise the domain exception (`GraphifyError` shape), never a bare stack trace; tool descriptions say exactly what works, not what the search API might refuse.
- Optional features (graph, s3, observability) gate on an optional extra + an env var and degrade with a clear hint, never a crash at import time.
- Visibility checks and content fetches for one call run concurrently where correctness allows (get_issue/get_file_contents pattern); a refusal must still surface before any content is returned.
- Diff text is always raw (media-type fetch + markdown code block), never JSON-string-wrapped — wrapping inflated a 73KB diff to 125KB (official #2242). File lists at the stats level carry no patch text (official #3236); big diffs are not paginated but budget-clipped (official #625 not_planned), and every truncation footnote must say where the rest is (URL or stats level).
- Comment endpoints keep the official split: PR conversation comments ride `issues/{n}/comments`, code-line comments ride `pulls/{n}/comments`, review summaries ride `pulls/{n}/reviews`.
- A list that hits its API cap must flag truncated at `>=` the cap (the cap itself is the truncation signal; `>` is unreachable in production — verify finding, 2026-12-06).
- `--version`, the MCP initialize handshake and the `service.version` telemetry attribute all resolve from the installed package metadata — never hardcode a version (judgment: drifted to 0.2.0 at 0.4.x, fixed 0.4.4).
- Tests script subprocess boundaries (fake_run/fake_github) and never hit the network; the release workflow runs tests before the image build and the CI matrix covers 3.10–3.12 — an API that is 3.12+ only needs the compat branch (judgment: `onexc` TypeError caught only by the 3.10 matrix).
- Tests first: a behavior change lands with its test in the same commit; verify-style review (independent read of diff + fresh command runs) is the gate, author self-report is not.
- Version bumps touch the trio together: `pyproject.toml`, `uv.lock`, and the CHANGELOG section header — a release with an unresected Unreleased block is a documentation debt, not a style choice.
- The skills/ directory ships an agentskills.io-format skill (`gh-research`); its twelve-tool inventory must stay in sync with the tool surface — a new tool or a renamed tool updates SKILL.md in the same change.
