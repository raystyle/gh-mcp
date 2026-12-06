# gh-mcp

[English](README.md) | [中文](README.zh-CN.md)

A read-only [MCP](https://modelcontextprotocol.io) server that lets an agent search **public** GitHub repositories, code, commits, issues and pull requests, and read what it finds — files, issues with their comment threads, pull requests with their diffs and reviews, and single commits. It runs over stdio for local use, and as a Docker container speaking Streamable HTTP for remote MCP access. It exposes nine read-only GitHub tools (plus three optional graph tools) and nothing that can write.

```text
search_repositories   keyword + qualifiers  →  public repositories
search_code           keyword + qualifiers  →  code in public repositories
search_commits        keyword + qualifiers  →  commits in public repositories
search_issues         keyword + qualifiers  →  issues in public repositories
search_pull_requests  keyword + qualifiers  →  pull requests in public repositories
get_file_contents     owner/repo + path     →  a file, a directory listing, or a repository tree
get_issue             owner/repo + number   →  one issue, with description and (on request) comments
get_pull_request      owner/repo + number   →  one pull request, with description, files, diff, review comments and reviews on request
get_commit            owner/repo + sha      →  one commit: message, author, touched files, patches

graph_build           owner/repo            →  a knowledge graph of the repository (optional)
graph_query           handle + question     →  the relevant subgraph, as the answer
graph_list            —                     →  the graphs built so far
```

## Fleet

gh-mcp runs alongside pve-mcp and vuln-db-server in the same home lab, and was a member of the [ohmymcp fleet](https://github.com/raystyle/ohmymcp) until that control plane was retired (2026-12). Deployment is now self-managed: `deploy/compose.yml` is the live definition the LAN host runs.

## Why

GitHub's own remote MCP server is the right tool if you want all of GitHub in your agent. If you only want "find public repos, code, commits, issues and PRs, then read them", it brings 40+ tools (creating repositories, pushing files, merging pull requests) into every conversation. This server is the narrow version:

- **Twelve tools, all read-only.** Nine GitHub reads plus three optional graph tools, all annotated `readOnlyHint` with respect to GitHub; there is no code path that writes to GitHub.
- **Public only.** Repository, issue and pull request queries always carry `is:public`, so GitHub filters them server-side. Code results that come from private repositories are dropped before the model sees them, and every read tool — `get_file_contents`, `get_issue`, `get_pull_request`, `get_commit` — refuses any repository that is not public before it asks for content.
- **Small output.** Results are rendered as compact markdown instead of raw API JSON; long descriptions are clipped.
- **Async, standard stack.** Built on the official Python SDK (`mcp`) and `httpx.AsyncClient`.

## Install

See [CHANGELOG.md](CHANGELOG.md) for release history. Requires [uv](https://docs.astral.sh/uv/).

```bash
uv tool install git+https://github.com/raystyle/gh-mcp
gh-mcp --version
```

Or run it without installing:

```bash
uvx --from git+https://github.com/raystyle/gh-mcp gh-mcp --version
```

The server itself takes no arguments and speaks MCP on stdin/stdout.

## Token

The token is read from the environment when the server starts: `GITHUB_PAT`, or `GITHUB_TOKEN` as the fallback.

| Tool                  | Without a token                    | With a token |
| --------------------- | ---------------------------------- | ------------ |
| `search_repositories` | Works (lower GitHub rate limits)   | Works        |
| `search_code`         | Refused with an explanatory error  | Works        |
| `search_commits`      | Works (lower GitHub rate limits)   | Works        |
| `search_issues`       | Works (lower GitHub rate limits)   | Works        |
| `search_pull_requests`| Works (lower GitHub rate limits)   | Works        |
| `get_file_contents`   | Works (lower GitHub rate limits)   | Works        |
| `get_issue`           | Works (lower GitHub rate limits)   | Works        |
| `get_pull_request`    | Works (lower GitHub rate limits)   | Works        |
| `get_commit`          | Works (lower GitHub rate limits)   | Works        |

GitHub requires authentication for code search, which is why that tool cannot run anonymously. The token decides what is reachable: a token limited to public repositories never sees private matches, while a broader token's private matches are removed by this server where the API allows it (repository and code search items carry a visibility flag; issue search items do not, so filtering there relies on the `is:public` qualifier, which GitHub applies server-side).

## Use with an MCP client

Claude Code:

```bash
claude mcp add-json gh-mcp '{"command":"gh-mcp","env":{"GITHUB_PAT":"<your token>"}}'
```

Any client that takes a stdio server command:

```json
{
  "mcpServers": {
    "gh-mcp": {
      "command": "gh-mcp",
      "env": { "GITHUB_PAT": "<your token>" }
    }
  }
}
```

If the token is already in the server process's environment, the `env` block can be omitted.

## Run as a Docker service (remote MCP)

The same server is available as a Docker image speaking Streamable HTTP, for agents that connect remotely instead of spawning a process.

```bash
docker build -t gh-mcp .
docker run -d --name gh-mcp -p 8080:8080 \
  -e GITHUB_PAT=<your token> \
  -e GH_MCP_BEARER_TOKEN=<an access token of your choosing> \
  gh-mcp
```

Or with `docker compose up -d` (reads `GITHUB_PAT` and `GH_MCP_BEARER_TOKEN` from the environment or a `.env` file; compose refuses to start without the bearer token set).

The server listens on `0.0.0.0:8080` with the MCP endpoint at `/mcp` (stateless, so any HTTP load balancer can sit in front). Two independent layers of credentials:

- **`GH_MCP_BEARER_TOKEN`** — gates access to *this server*. Every client must send `Authorization: Bearer <token>`. Leave it unset only on a trusted network; without it anyone who reaches the port spends your GitHub token's rate limits.
- **`GITHUB_PAT` / `GITHUB_TOKEN`** — the server's own GitHub credential, used for all upstream requests. Optional, same behaviour as the stdio server.

Point a remote-capable MCP client at it:

```bash
claude mcp add --transport http gh-mcp http://<host>:8080/mcp --header "Authorization: Bearer <token>"
```

Or put the same connection in the project's `.mcp.json`:

```json
{
  "mcpServers": {
    "gh-mcp": {
      "type": "http",
      "url": "http://<host>:8080/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

Behind TLS, use `--transport sse`-style URLs per your client's docs; the endpoint is transport-agnostic Streamable HTTP.

### Deploying on a LAN machine (notes from a real deployment)

Release tags publish `ghcr.io/raystyle/gh-mcp` (multi-arch), so a deployment pulls instead of building. Verified on an Ubuntu host with Docker:

```bash
mkdir -p ~/srv/gh-mcp/data
printf 'GH_MCP_BEARER_TOKEN=%s\n' "$(openssl rand -hex 24)" > ~/srv/gh-mcp/.env
docker run -d --name gh-mcp --restart unless-stopped -p 8080:8080 \
  -v ~/srv/gh-mcp/data:/app/data --env-file ~/srv/gh-mcp/.env \
  ghcr.io/raystyle/gh-mcp:0.4
```

Updates are manual (`docker compose pull && docker compose up -d` — the fleet's shared watchtower has been retired). The `:0.4` minor tag means pulling picks up patch releases and minors never drift; pin an exact tag (e.g. `:0.4.2`) to freeze updates.

Two things the first run got wrong, both worth checking on yours:

- **Bind-mount ownership.** The mount is owned by the host user (often uid 1000) but the container runs as a non-root `gh-mcp` user (uid 999), so `/app/data` starts unwritable and the graph tools refuse with a clear error. `chown -R 999:999 ~/srv/gh-mcp/data` on the host fixes it; the image itself already sets `GH_MCP_DATA_DIR=/app/data`.
- **Reachable address.** A multi-homed host answers on one interface only — probe with `curl -X POST http://<ip>:8080/mcp ...` from the client machine before pointing `.mcp.json` at it.

Check the gate once it is up: a POST without the token must answer 401, with the token 200.

## Tools

### `search_repositories`

Search public repositories. `query` takes GitHub's repository search syntax, for example `mcp server stars:>100 language:python`, `topic:openwrt`, or plain words.

| Parameter | Type   | Default | Notes                                              |
| --------- | ------ | ------- | -------------------------------------------------- |
| `query`   | string | —       | Required, at most 256 characters                   |
| `sort`    | string | `best`  | `best`, `stars`, `forks`, `help-wanted-issues`, `updated` |
| `order`   | string | `desc`  | Only used when `sort` is not `best`                |
| `limit`   | int    | 20      | 1–50                                               |
| `page`   | int    | 1       | 1-based                                             |

### `search_code`

Search code in public repositories. `query` takes GitHub's code search syntax, for example `O_NOFOLLOW language:python` or `create_connected_server_and_client_remote_streams repo:modelcontextprotocol/python-sdk`. Up to two matching text fragments are returned per result.

| Parameter | Type   | Default | Notes                            |
| --------- | ------ | ------- | -------------------------------- |
| `query`   | string | —       | Required, at most 256 characters |
| `limit`   | int    | 20      | 1–50                             |
| `page`   | int    | 1       | 1-based                           |

### `search_commits`

Search commits in public repositories — how a feature landed, or how a bug was fixed. `query` takes GitHub's commit search syntax: `fix memory leak repo:golang/go`, `add windows support language:go`, `author:torvalds`. Some qualifiers-only queries are refused by GitHub; include a search word to be safe.

| Parameter | Type   | Default | Notes                                |
| --------- | ------ | ------- | ------------------------------------ |
| `query`   | string | —       | Required, at most 256 characters     |
| `sort`    | string | `best`  | `best`, `author-date`, `committer-date` |
| `order`   | string | `desc`  | Only used when `sort` is not `best`  |
| `limit`   | int    | 20      | 1–50                                 |
| `page`    | int    | 1       | 1-based                              |

### `search_issues` / `search_pull_requests`

Search issues (or pull requests) in public repositories. `query` takes GitHub's issue search syntax: `memory leak repo:python/cpython state:open`, `docker label:good-first-issue`, `fuzz repo:rust-lang/rust is:merged`, and so on. The tool adds `is:issue` (or `is:pr`) and `is:public` for you; each result shows its state, labels, comment count and a one-line excerpt of the description.

| Parameter | Type   | Default | Notes                                    |
| --------- | ------ | ------- | ---------------------------------------- |
| `query`   | string | —       | Required, at most 256 characters         |
| `sort`    | string | `best`  | `best`, `comments`, `reactions`, `created`, `updated` |
| `order`   | string | `desc`  | Only used when `sort` is not `best`      |
| `limit`   | int    | 20      | 1–50                                     |
| `page`   | int    | 1       | 1-based                                   |

### `get_issue` / `get_pull_request`

Read one issue or pull request in a public repository: title, state, labels, author, comment count and up to 100 lines of the description. `get_issue` takes `comments` to also read the conversation comments (up to 100, each body clipped like a description). For a pull request number, those are its conversation comments; comments on diff lines are review comments, which `get_pull_request` reads with `review_comments=true`. `get_pull_request` takes a `detail` level for the changes — `none` (default) reads the description only, `stats` adds the changed-file list (name, status, +adds/-dels per file, up to 100 files, no patch text), `full_patch` adds the full diff as raw text in a diff code block, clipped to 20,000 characters — plus `review_comments=true` for the inline comments on the diff (file, line, author, body) and `reviews=true` for the submitted reviews (state, author, summary).

| Parameter      | Type   | Default | Notes                                     |
| -------------- | ------ | ------- | ----------------------------------------- |
| `owner`        | string | —       | Required                                  |
| `repo`         | string | —       | Required                                  |
| `issue_number` / `pull_number` | int | — | Required; the number in the issue/PR URL |
| `comments` (get_issue) | bool | `false` | Include the conversation comments, up to 100 |
| `detail` (get_pull_request) | string | `none` | `none`, `stats`, `full_patch`            |
| `review_comments` (get_pull_request) | bool | `false` | Include inline diff comments, up to 100  |
| `reviews` (get_pull_request) | bool | `false` | Include submitted reviews, up to 100     |

### `get_commit`

Read one commit of a public repository: message, author, date, and the files it touched. Find the SHA with `search_commits` (or take it from a PR); `sha` also accepts a branch or tag name, which GitHub resolves.

| Parameter | Type   | Default | Notes                                                |
| --------- | ------ | ------- | ---------------------------------------------------- |
| `owner`   | string | —       | Required                                             |
| `repo`    | string | —       | Required                                             |
| `sha`     | string | —       | Required; commit SHA or a resolvable branch/tag name |
| `detail`  | string | `stats` | `stats`: files with +adds/-dels, no patches. `full_patch`: also each file's patch, within a shared 20,000-character budget. `none`: message and metadata only |

### `get_file_contents`

Read a text file, list a directory, or show a repository tree in a public repository. What you get depends on `path`:

| `path` points to               | With `recursive` | Result                                         |
| ------------------------------ | ---------------- | ---------------------------------------------- |
| a file                         | —                | The file's lines, at most 400 per call        |
| a directory                    | `false` (default) | The entries directly inside it                |
| a directory, or empty for root | `true`           | The whole subtree, as an indented tree        |

| Parameter    | Type          | Default | Notes                                                       |
| ------------ | ------------- | ------- | ----------------------------------------------------------- |
| `owner`      | string        | —       | Required                                                    |
| `repo`       | string        | —       | Required                                                    |
| `path`       | string        | `""`    | Empty means the repository root                             |
| `ref`        | string or null | `null` | Branch, tag or commit SHA; the default branch when omitted |
| `recursive`  | bool          | `false` | Show a directory's whole subtree instead of one level       |
| `start_line` | int           | 1       | First line to return; ignored for directories               |
| `end_line`   | int or null   | `null`  | Last line to return; ignored for directories                |

The search tools return markdown: a header with the result window and total, one entry per result, and a note when more pages exist or when private matches were hidden. Large files come back in windows: the header says which lines are shown and which `start_line` continues. Binary files and files over 1 MB (GitHub's limit for this endpoint) are refused with a message that says so. A recursive tree shows at most 400 entries; narrow it with `path`. An issue or pull request description is clipped to its first 100 lines, with a note pointing to the URL for the rest. Comment bodies follow the same 100-line discipline. Diff text — a pull request's `full_patch`, or a commit's file patches — is raw text in diff code blocks (never JSON-escaped) with a 20,000-character budget and a note pointing at the URL and at `detail=stats` when clipped; the file lists themselves are unaffected by diff clipping. Every truncation note says what is missing and where to read it.

## Graph tools (optional)

Three more tools turn a public repository into a queryable knowledge graph, built on the [Graphify](https://github.com/Graphify-Labs/graphify) library (PyPI package `graphifyy`, Apache-2.0). They need the optional dependency and `git` on PATH:

```bash
uv tool install "gh-mcp[graph]"   # or: uv tool install gh-mcp && uv tool install "graphifyy"
```

| Tool           | What it does |
| -------------- | ------------ |
| `graph_build`  | Clone a public repository (shallow), parse its code with tree-sitter into a knowledge graph, and register it under an opaque handle such as `graph_a3f9x2mq`. Rebuilding is opt-in with `rebuild: true`. |
| `graph_query`  | Ask a question in plain language — `how does auth connect to storage` — and get the relevant subgraph with a token `budget` (default 2000) and traversal `depth` (1–6, default 2). |
| `graph_list`   | List the graphs built so far, with their handles, repositories and commits. |

The server is otherwise stateless; a handle is just an argument the model passes back, and everything a graph needs (clone, graph JSON, handle store) lives under one data directory: `~/.gh-mcp` by default, `GH_MCP_DATA_DIR` to override, `/app/data` in the Docker image. Code parsing is local and deterministic (tree-sitter, no LLM, nothing leaves the machine). Clones and graphs are public repositories only; `graph_build` refuses a non-public repository before cloning, like every other tool.

### S3 persistence (optional)

With S3 configured, every build is mirrored to an object store — a HEAD-only git bundle and the graph.json, keyed `owner/repo/<commit>` — and a later build of the same commit (rebuild included) restores from the mirror: no GitHub clone, no re-extraction. `graph_list` and build output mark mirrored graphs with `[s3]`.

Enabled when all four environment variables are present and the `[s3]` extra (boto3) is installed; missing any one leaves the server fully functional, just local-only:

```bash
uv tool install "gh-mcp[graph,s3]"
export AWS_ACCESS_KEY_ID=… AWS_SECRET_ACCESS_KEY=… AWS_ENDPOINT_URL=https://… AWS_DEFAULT_REGION=us-east-1
```

Works with any S3-compatible store that speaks SigV4 path-style requests. Downloads verify the content SHA-256; uploads are single PUTs.

Local disk stays bounded: `GH_MCP_REPO_CACHE_MB` (default 2048, `0` disables) evicts least-recently-used mirrored clones when the cache exceeds it — `graph_query` simply refetches a missing graph.json from S3 on demand. On the store side, `GH_MCP_S3_KEEP_COMMITS` (default 3, `0` disables) keeps only the newest N commits per repository.

## Agent skill

[`skills/gh-research/`](skills/gh-research/) is a standard [Agent Skills](https://agentskills.io)-format skill that turns the twelve tools into a precedent-research workflow: locate with search, understand with reads, analyze with graphs, plus test-suite-analysis and error-recovery patterns. Install it into any skills-compatible agent (Claude Code, Cursor, and others):

```bash
npx skills add raystyle/gh-mcp
```

Or copy `skills/gh-research/` into your agent's skills directory; the loader only needs `SKILL.md`.

## Observability (optional)

Logs, metrics and traces ship to an [OpenObserve](https://github.com/openobserve/openobserve) instance when `OPENOBSERVE_URL` is set; unset, the server behaves exactly as before (nothing imports an OTLP SDK). Enable with the `[observability]` extra:

```bash
uv tool install "gh-mcp[observability]"
```

```bash
OPENOBSERVE_URL=http://observe.internal:5080
OPENOBSERVE_ORG=gh_mcp
OPENOBSERVE_AUTH_TOKEN=Basic <base64 of email:password>
OTEL_SERVICE_NAME=gh-mcp            # distinguishes services sharing one backend
```

What lands where:

- **Traces** — a span per MCP message (`tools/call search_repositories …`) with tool name, protocol version and error status; httpx spans cover the GitHub API call underneath.
- **Metrics** — `mcp_requests` (calls and errors per method/tool) and `mcp_request_duration` (per-tool latency histogram). Tool errors reported in-band (`isError`) count as errors, not successes.
- **Logs** — WARNING-and-up records from the whole process, via the standard `logging` bridge.

The backend is a shared LAN service: every service (this one, `vuln-db-server`, …) points at the same OTLP endpoint with the same Basic token and separates itself by `OTEL_SERVICE_NAME`. Deploy one with:

```bash
docker run -d --name openobserve --restart unless-stopped -p 5080:5080 \
  -v ~/srv/openobserve/data:/data \
  -e ZO_ROOT_USER_EMAIL=observe@your.domain \
  -e ZO_ROOT_USER_PASSWORD="$(openssl rand -base64 18)" \
  public.ecr.aws/zinclabs/openobserve:latest
```

(Mind the email domain: it must be a syntactically valid one — `root@host` without a TLD panics the server at startup.)

## Limits

GitHub rate limits search separately from the rest of the API: 30 requests per minute for repository search, 30 for issue/PR search, 30 for commit search and 10 for code search with a token (10 per minute without one). The file, tree, issue, pull request and commit endpoints use GitHub's general limit instead: 5,000 requests per hour with a token and 60 per hour without one. When a limit is hit, the tool returns an error that says how long to wait. Each search call is one GitHub request. Every read tool (`get_file_contents`, `get_issue`, `get_pull_request`, `get_commit`) issues its visibility check and content request(s) in parallel — one request per requested view — and surfaces the visibility error first, because those endpoints do not say whether a repository is private.

## Development

```bash
uv sync --group dev
uv run pytest
uv run python -m gh_mcp   # run the server from the working tree
```

The tests use an in-memory fake of the GitHub API and need no network or token. `src/gh_mcp/github.py` is the API client, `render.py` turns results into markdown, and `server.py` wires them to MCP.

## License

MIT
