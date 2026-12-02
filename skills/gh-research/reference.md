# gh-research reference

Full parameter tables, qualifier cheat-sheet and worked patterns. All tools are read-only and serve public repositories only; output is compact markdown.

## Tool parameters

| Tool | Key parameters | Defaults |
|---|---|---|
| `search_repositories` | query, sort (`best`/`stars`/`forks`/`help-wanted-issues`/`updated`), order, limit (1–50), page | 20 per page |
| `search_code` | query, limit, page | requires a server-side token |
| `search_commits` | query, sort (`best`/`author-date`/`committer-date`), order, limit, page | |
| `search_issues` / `search_pull_requests` | query, sort (`best`/`comments`/`reactions`/`created`/`updated`), order, limit, page | adds `is:issue` / `is:pr` automatically |
| `get_issue` / `get_pull_request` | owner, repo, issue_number / pull_number | description clipped to 100 lines |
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
2. get_pull_request for the PR the commit references — motivation and description
3. search_issues "repo:<o>/<r> <feature words>" — prior discussion
4. get_file_contents on the core files the commit touched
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
- Rate limits: 30 searches/min (code search 10) and 5,000 reads/hour; when hit, the error states the wait.
