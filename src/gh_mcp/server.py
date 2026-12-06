"""MCP server: the read-only GitHub tools, served over stdio (see http.py for the HTTP transport)."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from . import __version__, observe
from .github import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_LINES,
    MAX_QUERY_LENGTH,
    CommitDetail,
    CommitSort,
    GitHubClient,
    GitHubError,
    IssueKind,
    IssueSort,
    Order,
    PullDetail,
    RepoSort,
)
from .graph_store import GraphStore, StoreError
from .graphify_tools import (
    DATA_DIR_ENV,
    GraphifyError,
    graph_build,
    graph_list,
    graph_query,
)
from .render import code as render_code
from .render import commit as render_commit
from .render import commits as render_commits
from .render import file_contents as render_file_contents
from .render import issue as render_issue
from .render import issues as render_issues
from .render import repositories as render_repositories

SERVER_NAME = "gh-mcp"
TOKEN_ENV_VARS = ("GITHUB_PAT", "GITHUB_TOKEN")
"""Checked in this order. Without a token, repository search still works (unauthenticated
rate limits apply) but code search does not: GitHub requires a token for it."""

INSTRUCTIONS = """Searches public GitHub data only. Build `query` with GitHub search qualifier
syntax (`language:`, `stars:>N`, `topic:`, `repo:`, `user:`, `org:`, `in:path`, and so on);
natural-language words are also accepted. Sort is relevance unless you ask otherwise.
After a search, `get_file_contents` opens what you found: a file by path, a directory
listing, or (with `recursive`) a repository's whole tree. `search_issues` and
`search_pull_requests` find issues and PRs in public repositories; `get_issue` and
`get_pull_request` read one in full — `get_issue` can include its conversation comments,
`get_pull_request` its changed files, full diff, review comments and reviews.
`search_commits` finds individual commits; `get_commit` reads one — message, author,
touched files and per-file patches. For deep analysis of one repository, `graph_build`
turns it into a queryable knowledge graph; ask `graph_query` questions against the
returned handle, and `graph_list` recalls what is already built. All tools serve public
repositories only."""

Limit = Annotated[
    int,
    Field(ge=1, le=MAX_LIMIT, description="Maximum number of results to return (1–50)."),
]
Page = Annotated[int, Field(ge=1, description="1-based page of results; start at 1.")]
Owner = Annotated[
    str,
    Field(
        min_length=1,
        max_length=100,
        description="Repository owner: a user or organization name.",
    ),
]
Repo = Annotated[str, Field(min_length=1, max_length=100, description="Repository name.")]
IssueNumber = Annotated[int, Field(ge=1, description="Issue or pull request number, as shown in its URL.")]
Path = Annotated[
    str,
    Field(
        max_length=1000,
        description="File or directory path. Empty lists the repository root.",
    ),
]
Ref = Annotated[
    str | None,
    Field(
        max_length=200,
        description="Branch, tag or commit SHA. Defaults to the default branch.",
    ),
]
StartLine = Annotated[
    int,
    Field(ge=1, description="First line to return (1-based). Ignored for directories."),
]
EndLine = Annotated[
    int | None,
    Field(description=f"Last line to return, inclusive. At most {MAX_LINES} lines are returned per call. Ignored for directories."),
]
READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

# The graph tools clone a repository and write to the data dir: read-only with
# respect to GitHub, not with respect to the local machine.
GRAPH_TOOLS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def _require_store(app: AppContext) -> GraphStore:
    if app.store is None:
        raise ToolError(
            "The graph tools are unavailable: the data directory is not writable. "
            f"Set {DATA_DIR_ENV} to a writable path and restart the MCP server."
        )
    return app.store


NO_TOKEN_FOR_CODE = (
    "Code search needs a GitHub token: GitHub returns 401 without one. "
    f"Set one of the environment variables {', '.join(TOKEN_ENV_VARS)} on the machine running this server, "
    "then restart the MCP client. Repository search works without a token."
)


@dataclass
class AppContext:
    client: GitHubClient
    has_token: bool
    store: GraphStore | None = None
    """Handle store for built graphs. None when GH_MCP_DATA_DIR points somewhere unwritable."""


def token_from_env(env: Mapping[str, str]) -> str | None:
    for name in TOKEN_ENV_VARS:
        value = env.get(name, "").strip()
        if value:
            return value
    return None


async def search_repositories(
    app: AppContext,
    query: str,
    *,
    sort: RepoSort = "best",
    order: Order = "desc",
    limit: int = DEFAULT_LIMIT,
    page: int = 1,
) -> str:
    """Logic behind the ``search_repositories`` tool. Returns markdown text."""
    try:
        result = await app.client.search_repositories(query, sort=sort, order=order, limit=limit, page=page)
    except GitHubError as exc:
        raise ToolError(str(exc)) from exc
    return render_repositories(result, sort=sort, order=order, page=page, limit=limit)


async def search_code(app: AppContext, query: str, *, limit: int = DEFAULT_LIMIT, page: int = 1) -> str:
    """Logic behind the ``search_code`` tool. Returns markdown text."""
    if not app.has_token:
        raise ToolError(NO_TOKEN_FOR_CODE)
    try:
        result = await app.client.search_code(query, limit=limit, page=page)
    except GitHubError as exc:
        raise ToolError(str(exc)) from exc
    return render_code(result, page=page, limit=limit)


async def search_commits(
    app: AppContext,
    query: str,
    *,
    sort: CommitSort = "best",
    order: Order = "desc",
    limit: int = DEFAULT_LIMIT,
    page: int = 1,
) -> str:
    """Logic behind the ``search_commits`` tool. Returns markdown text."""
    try:
        result = await app.client.search_commits(query, sort=sort, order=order, limit=limit, page=page)
    except GitHubError as exc:
        raise ToolError(str(exc)) from exc
    return render_commits(result, sort=sort, order=order, page=page, limit=limit)


def _app(ctx: Context) -> AppContext:
    app = ctx.request_context.lifespan_context
    if not isinstance(app, AppContext):  # pragma: no cover - defensive
        raise ToolError("Server context is not initialised.")
    return app


async def search_issues(
    app: AppContext,
    query: str,
    *,
    kind: IssueKind = "issue",
    sort: IssueSort = "best",
    order: Order = "desc",
    limit: int = DEFAULT_LIMIT,
    page: int = 1,
) -> str:
    """Logic behind the ``search_issues`` and ``search_pull_requests`` tools. Returns markdown text."""
    try:
        result = await app.client.search_issues(query, kind=kind, sort=sort, order=order, limit=limit, page=page)
    except GitHubError as exc:
        raise ToolError(str(exc)) from exc
    return render_issues(result, kind=kind, sort=sort, order=order, page=page, limit=limit)


async def get_issue(
    app: AppContext,
    owner: str,
    repo: str,
    number: int,
    *,
    comments: bool = False,
) -> str:
    """Logic behind the ``get_issue`` tool. Returns markdown text."""
    try:
        result = await app.client.get_issue(owner, repo, number, comments=comments)
    except GitHubError as exc:
        raise ToolError(str(exc)) from exc
    return render_issue(result, "issue")


async def get_pull_request(
    app: AppContext,
    owner: str,
    repo: str,
    number: int,
    *,
    detail: PullDetail = "none",
    review_comments: bool = False,
    reviews: bool = False,
) -> str:
    """Logic behind the ``get_pull_request`` tool. Returns markdown text."""
    try:
        result = await app.client.get_pull_request(
            owner,
            repo,
            number,
            detail=detail,
            review_comments=review_comments,
            reviews=reviews,
        )
    except GitHubError as exc:
        raise ToolError(str(exc)) from exc
    return render_issue(result, "pull_request")


async def get_commit(
    app: AppContext,
    owner: str,
    repo: str,
    sha: str,
    *,
    detail: CommitDetail = "stats",
) -> str:
    """Logic behind the ``get_commit`` tool. Returns markdown text."""
    try:
        result = await app.client.get_commit(owner, repo, sha, detail=detail)
    except GitHubError as exc:
        raise ToolError(str(exc)) from exc
    return render_commit(result)


async def get_file_contents(
    app: AppContext,
    owner: str,
    repo: str,
    *,
    path: str = "",
    ref: str | None = None,
    recursive: bool = False,
    start_line: int = 1,
    end_line: int | None = None,
) -> str:
    """Logic behind the ``get_file_contents`` tool. Returns markdown text."""
    try:
        result = await app.client.get_file_contents(
            owner,
            repo,
            path=path,
            ref=ref,
            recursive=recursive,
            start_line=start_line,
            end_line=end_line,
        )
    except GitHubError as exc:
        raise ToolError(str(exc)) from exc
    return render_file_contents(result)


def create_server(env: Mapping[str, str] | None = None) -> MCPServer:
    """Build the server. ``env`` defaults to ``os.environ``; tests pass a mapping."""
    environ = os.environ if env is None else env

    def _open_store(environ: Mapping[str, str]) -> GraphStore | None:
        """Open the handle store under the data dir; None disables the graph tools with a clear error."""
        from .graphify_tools import data_dir as _data_dir

        try:
            return GraphStore(_data_dir(environ) / "graphs.db")
        except OSError:
            return None

    @asynccontextmanager
    async def lifespan(server: MCPServer) -> AsyncIterator[AppContext]:
        token = token_from_env(environ)
        client = GitHubClient(token)
        store = _open_store(environ)
        # Init first: install() only appends the metrics middleware when the
        # environment turned observability on, so the order matters.
        observe.init(environ)
        observe.install(server)
        if observe.observability_enabled(environ):
            observe.instrument_httpx(client)
        try:
            yield AppContext(client=client, has_token=bool(token), store=store)
        finally:
            await client.aclose()
            if store is not None:
                store.close()

    server = MCPServer(
        name=SERVER_NAME,
        version=__version__,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
    )

    @server.tool(name="search_repositories", annotations=READ_ONLY, structured_output=False)
    async def _tool_search_repositories(
        query: Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_QUERY_LENGTH,
                description="Search text with optional GitHub qualifiers, e.g. `mcp server stars:>100 language:python`.",
            ),
        ],
        ctx: Context,
        sort: RepoSort = "best",
        order: Order = "desc",
        limit: Limit = DEFAULT_LIMIT,
        page: Page = 1,
    ) -> str:
        """Search public GitHub repositories by keyword and qualifiers. Results are always restricted to public repositories."""
        return await search_repositories(_app(ctx), query, sort=sort, order=order, limit=limit, page=page)

    @server.tool(name="search_code", annotations=READ_ONLY, structured_output=False)
    async def _tool_search_code(
        query: Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_QUERY_LENGTH,
                description="Code search text with optional qualifiers, e.g. `O_NOFOLLOW language:python`.",
            ),
        ],
        ctx: Context,
        limit: Limit = DEFAULT_LIMIT,
        page: Page = 1,
    ) -> str:
        """Search code in public GitHub repositories. Results from private repositories are never returned."""
        return await search_code(_app(ctx), query, limit=limit, page=page)

    @server.tool(name="search_commits", annotations=READ_ONLY, structured_output=False)
    async def _tool_search_commits(
        query: Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_QUERY_LENGTH,
                description=(
                    "Commit search text with optional GitHub qualifiers, e.g. `fix memory leak author:torvalds "
                    "repo:rust-lang/rust` or `merge branch language:go`. Some qualifiers-only queries are refused "
                    "by GitHub; include at least one search word to be safe."
                ),
            ),
        ],
        ctx: Context,
        sort: CommitSort = "best",
        order: Order = "desc",
        limit: Limit = DEFAULT_LIMIT,
        page: Page = 1,
    ) -> str:
        """Search commits in public GitHub repositories. Results from private repositories are never returned."""
        return await search_commits(_app(ctx), query, sort=sort, order=order, limit=limit, page=page)

    @server.tool(name="get_file_contents", annotations=READ_ONLY, structured_output=False)
    async def _tool_get_file_contents(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        path: Path = "",
        ref: Ref = None,
        recursive: Annotated[
            bool,
            Field(description="For a directory: show its whole subtree instead of a single level."),
        ] = False,
        start_line: StartLine = 1,
        end_line: EndLine = None,
    ) -> str:
        """Read a text file, list a directory, or show a repository's tree, in a public GitHub repository.

        Use it after a search to open what you found."""
        return await get_file_contents(
            _app(ctx),
            owner,
            repo,
            path=path,
            ref=ref,
            recursive=recursive,
            start_line=start_line,
            end_line=end_line,
        )

    @server.tool(name="search_issues", annotations=READ_ONLY, structured_output=False)
    async def _tool_search_issues(
        query: Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_QUERY_LENGTH,
                description=(
                    "Issue search text with optional GitHub qualifiers, e.g. `memory leak repo:python/cpython state:open` "
                    "or `docker label:good-first-issue`."
                ),
            ),
        ],
        ctx: Context,
        sort: IssueSort = "best",
        order: Order = "desc",
        limit: Limit = DEFAULT_LIMIT,
        page: Page = 1,
    ) -> str:
        """Search issues in public GitHub repositories. Results are always restricted to public repositories."""
        return await search_issues(_app(ctx), query, sort=sort, order=order, limit=limit, page=page)

    @server.tool(name="search_pull_requests", annotations=READ_ONLY, structured_output=False)
    async def _tool_search_pull_requests(
        query: Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_QUERY_LENGTH,
                description=(
                    "Pull request search text with optional GitHub qualifiers, e.g. `fuzz repo:rust-lang/rust is:merged` "
                    "or `fix crash language:go`."
                ),
            ),
        ],
        ctx: Context,
        sort: IssueSort = "best",
        order: Order = "desc",
        limit: Limit = DEFAULT_LIMIT,
        page: Page = 1,
    ) -> str:
        """Search pull requests in public GitHub repositories. Results are always restricted to public repositories."""
        return await search_issues(
            _app(ctx),
            query,
            kind="pull_request",
            sort=sort,
            order=order,
            limit=limit,
            page=page,
        )

    @server.tool(name="get_issue", annotations=READ_ONLY, structured_output=False)
    async def _tool_get_issue(
        owner: Owner,
        repo: Repo,
        issue_number: IssueNumber,
        ctx: Context,
        comments: Annotated[
            bool,
            Field(
                description=(
                    "Also read the conversation comments (up to 100, newest last): author, date and body of each. "
                    "For a pull request number, these are its conversation comments; inline diff comments are read "
                    "by get_pull_request with review_comments=true."
                ),
            ),
        ] = False,
    ) -> str:
        """Read one issue in a public GitHub repository: title, state, labels, author and description.

        With comments=true, the conversation comments are included (up to 100)."""
        return await get_issue(_app(ctx), owner, repo, issue_number, comments=comments)

    @server.tool(name="get_pull_request", annotations=READ_ONLY, structured_output=False)
    async def _tool_get_pull_request(
        owner: Owner,
        repo: Repo,
        pull_number: IssueNumber,
        ctx: Context,
        detail: Annotated[
            PullDetail,
            Field(
                description=(
                    "How much of the changes to read. none (default): title, state, labels, author, description only. "
                    "stats: also the changed-file list (name, status, +adds/-dels, up to 100 files) without patch text. "
                    "full_patch: also the full diff as raw text in a diff code block, clipped to 20,000 characters."
                ),
            ),
        ] = "none",
        review_comments: Annotated[
            bool,
            Field(
                description=("Also read the inline review comments on the diff (up to 100): file, line, author and body of each."),
            ),
        ] = False,
        reviews: Annotated[
            bool,
            Field(
                description=("Also read the submitted reviews (up to 100): state (approved, changes_requested, …), author and summary."),
            ),
        ] = False,
    ) -> str:
        """Read one pull request in a public GitHub repository: title, state, labels, author and description.

        With detail=stats also its changed-file list, with detail=full_patch also the
        full diff; review_comments=true and reviews=true add those too."""
        return await get_pull_request(
            _app(ctx),
            owner,
            repo,
            pull_number,
            detail=detail,
            review_comments=review_comments,
            reviews=reviews,
        )

    @server.tool(name="get_commit", annotations=READ_ONLY, structured_output=False)
    async def _tool_get_commit(
        owner: Owner,
        repo: Repo,
        sha: Annotated[
            str,
            Field(
                min_length=1,
                max_length=100,
                description="Commit SHA (full or abbreviated) — or a branch or tag name, which the API resolves too.",
            ),
        ],
        ctx: Context,
        detail: Annotated[
            CommitDetail,
            Field(
                description=(
                    "How much of the changes to read. stats (default): message, author, date and the touched-file list "
                    "(name, status, +adds/-dels, up to 300 files) without patch text. "
                    "full_patch: also each file's patch in diff code blocks, within a shared 20,000-character budget. "
                    "none: message, author and date only."
                ),
            ),
        ] = "stats",
    ) -> str:
        """Read one commit of a public GitHub repository: message, author, date, and the files it touched with per-file patches.

        Find the SHA with search_commits, then read it here for how the change landed."""
        return await get_commit(_app(ctx), owner, repo, sha, detail=detail)

    @server.tool(name="graph_build", annotations=GRAPH_TOOLS, structured_output=False)
    async def _tool_graph_build(
        owner: Owner,
        repo: Repo,
        ctx: Context,
        rebuild: Annotated[
            bool,
            Field(description="Clone the latest commit and rebuild even if a graph already exists for this repository."),
        ] = False,
    ) -> str:
        """Build a queryable knowledge graph of a public GitHub repository: clone it, parse its code, register the graph.

        Then ask questions with graph_query."""
        app = _app(ctx)
        store = _require_store(app)
        try:
            return await graph_build(
                store,
                owner,
                repo,
                rebuild=rebuild,
                env=dict(os.environ),
                client=app.client,
            )
        except (GraphifyError, StoreError, GitHubError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(name="graph_query", annotations=GRAPH_TOOLS, structured_output=False)
    async def _tool_graph_query(
        handle: Annotated[
            str,
            Field(
                min_length=6,
                max_length=32,
                description="A graph handle returned by graph_build or graph_list, e.g. `graph_a3f9x2mq`.",
            ),
        ],
        question: Annotated[
            str,
            Field(
                min_length=1,
                max_length=1000,
                description="What to find in the graph, in plain language, e.g. `how does auth connect to storage`.",
            ),
        ],
        ctx: Context,
        budget: Annotated[
            int,
            Field(
                ge=100,
                le=10000,
                description="Answer size cap in tokens (default 2000).",
            ),
        ] = 2000,
        depth: Annotated[int, Field(ge=1, le=6, description="Graph traversal depth (default 2).")] = 2,
    ) -> str:
        """Answer a question about a built graph by traversing it, instead of grepping the repository."""
        store = _require_store(_app(ctx))
        try:
            return await graph_query(store, handle, question, budget=budget, depth=depth, env=dict(os.environ))
        except (GraphifyError, StoreError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(name="graph_list", annotations=GRAPH_TOOLS, structured_output=False)
    async def _tool_graph_list(ctx: Context) -> str:
        """List the graphs built so far, with their handles, repositories and commits."""
        return graph_list(_require_store(_app(ctx)))

    return server


def main(argv: list[str] | None = None) -> None:
    """Entry point: run the stdio server. ``--version`` prints the version and exits."""
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] in ("-V", "--version"):
        print(__version__)
        return
    if args:
        print(
            f"usage: {SERVER_NAME} [--version]  (speaks MCP over stdio)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    # httpx logs every request at INFO; that only clutters the client's log.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    create_server().run(transport="stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
