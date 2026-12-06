---
name: gh-research
description: GitHub precedent-research workflow using gh-mcp's read-only tools. Search public repositories, code, commits, issues and pull requests to find how the industry implemented a similar need, read the findings (files, issues, PRs), and build a queryable knowledge graph of one repository for architecture-level questions. Use when the user asks for precedent research, comparable projects, reference implementations, how others solved X, or test-suite analysis of an existing project. Not for writing to GitHub (all tools are read-only) or for reading one known file (call get_file_contents directly).
license: MIT
---

# gh-research: GitHub precedent research with gh-mcp

## Overview

gh-mcp is a read-only MCP server for public GitHub data. This skill turns its twelve tools into a research workflow: locate (search), understand (read), and analyze (graph). Results are always public repositories; output is compact markdown sized for a model context.

## Workflow

### Phase 1 — Locate with search tools

Pick the search tool by what the precedent lives in:

| Tool | Finds | Example query |
|---|---|---|
| `search_repositories` | candidate projects | `mcp server language:python stars:>500` |
| `search_code` | concrete implementations | `StreamableHTTPSessionManager repo:modelcontextprotocol/python-sdk` |
| `search_commits` | how a change landed | `add windows support repo:golang/go` |
| `search_issues` / `search_pull_requests` | discussions and trade-offs | `memory leak repo:python/cpython state:open` |

Queries take GitHub search qualifiers (`repo:`, `language:`, `stars:>N`, `topic:`, `label:`, `state:`); `is:public` is added automatically. Default page is 20 results; pass `page` to continue and `sort` (e.g. `stars`, `reactions`) to change ranking.

### Phase 2 — Understand with read tools

- `get_file_contents(owner, repo, path, ref, recursive, start_line, end_line)` — a file's lines (400 per window; continue with the returned `start_line`), a directory listing, or with `recursive: true` a subtree (400 entries; narrow with `path` when told to).
- `get_issue(owner, repo, issue_number, comments)` — one issue with its description (first 100 lines) and, with `comments: true`, the conversation comments (reproduction conditions and fixes usually live here). For a PR number, `comments: true` reads its conversation comments; diff-line comments are read by `get_pull_request` with `review_comments: true`.
- `get_pull_request(owner, repo, pull_number, detail, review_comments, reviews)` — one PR: description always; `detail: "stats"` adds the changed-file list (+adds/-dels per file, no patch text); `detail: "full_patch"` adds the full diff as raw text (20,000-character budget); `review_comments: true` and `reviews: true` add the inline diff comments and the submitted reviews.
- `get_commit(owner, repo, sha, detail)` — one commit: message, author, date, and with `detail: "full_patch"` each file's patch (shared 20,000-character budget). Find the SHA with `search_commits`, or read what a fix actually touched.

Standard loop: search to hit, read to verify, quote `repo:owner/name` back into the next search to narrow.

### Phase 3 — Analyze with graph tools (one repository, deep)

For "how is this codebase organized" questions:

1. `graph_build(owner, repo)` — clones (shallow, public repos only) and parses the code into a knowledge graph; returns a handle such as `graph_a3f9x2mq`. Building again is opt-in via `rebuild: true`; an existing graph is returned as-is.
2. `graph_query(handle, question, budget, depth)` — ask in plain language ("how does auth connect to storage"); the answer is a subgraph with file and line references. If truncated, the message states the budget needed to see everything — raise `budget` or lower `depth`, or ask about a more specific symbol.
3. `graph_list` — recall handles built earlier.

Graph tools need the server installed with the `[graph]` extra and `git`; if missing, the tool error names the install command.

## Test-suite analysis (frequent request)

1. `get_file_contents` with `recursive: true` on `tests` (or `test`/`spec`) to see the layout.
2. `search_code` with `path:tests language:<lang> <concept under test>` to find how a behaviour is covered.
3. `search_issues repo:<o>/<r> "test coverage"` for strategy discussions; `get_file_contents` on `conftest.py`/fixtures for the harness design.
4. For a structural view, `graph_build` then ask how tests relate to the code they cover.

## Errors are guidance

Every tool error states the cause and the next step:

- "needs a GitHub token" — the server lacks a token for code search; repository search still works.
- "not a public repository" — by design; private repositories are never served.
- "No graph is registered under handle" — the handle is unknown; call `graph_list` or rebuild.
- Rate-limit errors state how long to wait; retry after the wait, narrow the query, or continue on another tool.

## Reference

Parameter tables, qualifier cheat-sheet, worked research patterns: `reference.md` in this skill folder.
