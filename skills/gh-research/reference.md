# gh-research reference

Full parameter tables, qualifier cheat-sheet and worked patterns. All tools are read-only and serve public repositories only; output is compact markdown.

## Tool parameters

| Tool | Key parameters | Defaults |
|---|---|---|
| `search_repositories` | query, sort (`best`/`stars`/`forks`/`help-wanted-issues`/`updated`), order, limit (1–50), page | 20 per page |
| `search_code` | query, limit, page | requires a server-side token |
| `search_commits` | query, sort (`best`/`author-date`/`committer-date`), order, limit, page | |
| `search_issues` / `search_pull_requests` | query, sort (`best`/`comments`/`reactions`/`created`/`updated`), order, limit, page | adds `is:issue` / `is:pr` automatically |
| `get_issue` | owner, repo, issue_number, comments | description and comment bodies clipped to 100 lines |
| `get_pull_request` | owner, repo, pull_number, detail (`none`/`stats`/`full_patch`), review_comments, reviews | diff clipped to 20,000 characters |
| `get_commit` | owner, repo, sha (SHA or resolvable ref), detail (`stats`/`full_patch`/`none`) | patches share a 20,000-character budget |
| `get_file_contents` | owner, repo, path, ref, recursive, start_line, end_line | 400 lines / 32k chars per window |
| `graph_build` | owner, repo, rebuild | idempotent; reuses the registered handle |
| `graph_query` | handle, question, budget (100–10000), depth (1–6) | 2000 tokens / depth 2 |
| `graph_list` | — | |

## Search qualifier cheat-sheet

| Goal | Qualifier |
|---|---|
| Pin a repository | `repo:owner/name` |
| Language / topic | `language:python`, `topic:mcp` |
| Activity | `stars:>1000`, `pushed:>2026-01-01` |
| State | `state:open`, `is:merged`, `is:draft` |
| Label | `label:good-first-issue` |
| Path (code search) | `path:tests` |
| Exclude | `-repo:owner/exclude-me` |

`query` is capped at 256 characters. `is:public` is appended automatically; writing it again is harmless.

## Worked patterns

### Compare three candidate approaches

```
1. search_repositories "<need> language:<lang> stars:>500" limit=10
2. get_file_contents on each candidate's README.md (first 60 lines)
3. search_issues "repo:<o>/<r> <differentiator>" for each trade-off found
4. Output a table: repo | approach | trade-off (with issue links)
```

### Trace how a feature landed

```
1. search_commits "<feature words> repo:<o>/<r>" — find the landing commit
2. get_pull_request with detail=full_patch for the PR the commit references — motivation and diff
3. search_issues "repo:<o>/<r> <feature words>" — prior discussion
4. get_file_contents on the core files the commit touched
```

### Close the loop on a bug: report, discussion, fix

```
1. search_issues "repo:<o>/<r> <bug words>" — find the report
2. get_issue with comments=true — reproduction conditions in the comment thread
3. get_pull_request with detail=full_patch — the fix and its diff
4. get_commit on the merged SHA with detail=full_patch — the exact lines the fix landed on
```

### Map an unfamiliar large repository

```
1. graph_build(owner, repo) — tens of seconds on large repos
2. graph_query(handle, "what are the main subsystems") — the overview
3. graph_query(handle, "how do <subsystem A> and <subsystem B> interact", depth=2)
4. Drop back to get_file_contents for exact lines (graph nodes carry file:line)
```

## Behaviour details

- Searches return up to 50 per page; when the footer says more results exist, continue with `page`.
- File windows announce their bounds and the `start_line` to continue with.
- Recursive trees cap at 400 entries and say how to narrow; GitHub-side truncation of huge trees is reported too.
- Binary files and files over 1 MB are refused with the reason.
- Issue/PR descriptions and comment bodies are clipped to their first 100 lines; the note points at the URL for the rest.
- Comments are read in one page of up to 100 per call: conversation comments via `get_issue` (`comments: true`), inline diff comments via `get_pull_request` (`review_comments: true`), reviews via `reviews: true`. When more exist, the note says so and points at the URL.
- Diffs are raw text in diff code blocks (never JSON-escaped), clipped to 20,000 characters with the file list at `detail: "stats"` unaffected; per-commit patches share the same budget and stop with the remaining files still listed.
- Rate limits: 30 searches/min (code search 10) and 5,000 reads/hour; when hit, the error states the wait.
