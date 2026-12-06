"""Async client for the GitHub Search API endpoints this server exposes.

Only public data leaves this module: repository queries carry the ``is:public``
qualifier so GitHub filters them server-side, and code results that come from
private repositories are dropped before the caller sees them.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import time
from collections.abc import Coroutine, Mapping
from typing import Any, Literal
from urllib.parse import quote

import httpx
from typing_extensions import Self

from . import __version__

API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"

MAX_QUERY_LENGTH = 256
"""GitHub's limit for the search ``q`` parameter, in characters."""

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
"""Per-call result cap. GitHub allows 100; the cap keeps tool output small."""

MAX_LINES = 400
"""Lines returned per file read at most."""

MAX_CHARS = 32_000
"""Characters returned per file read at most."""

MAX_TREE_ENTRIES = 400
"""Entries listed per recursive directory tree at most."""

MAX_BODY_LINES = 100
"""Lines of an issue or pull request description shown at most."""

MAX_BODY_CHARS = 8_000
"""Characters of an issue or pull request description shown at most."""

MAX_DIFF_CHARS = 20_000
"""Characters of diff text shown at most (the diff itself is not paginated)."""

MAX_PR_FILES = 100
"""Pull request files listed per call (per_page=100, single page)."""

MAX_COMMENTS = 100
"""Issue comments, review comments or reviews listed per call (per_page=100, single page)."""

MAX_COMMIT_FILES = 300
"""GitHub caps the file list of one commit response at this many entries."""

RepoSort = Literal["best", "stars", "forks", "help-wanted-issues", "updated"]
IssueSort = Literal["best", "comments", "reactions", "created", "updated"]
CommitSort = Literal["best", "author-date", "committer-date"]
IssueKind = Literal["issue", "pull_request"]
Order = Literal["desc", "asc"]
PullDetail = Literal["none", "stats", "full_patch"]
CommitDetail = Literal["none", "stats", "full_patch"]


class GitHubError(Exception):
    """A failure reported to the caller as a tool error. The message is user-facing."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _check_page_args(query: str, limit: int, page: int) -> None:
    if not query or not query.strip():
        raise GitHubError("query must not be empty.")
    if len(query) > MAX_QUERY_LENGTH:
        raise GitHubError(f"query is {len(query)} characters; GitHub allows at most {MAX_QUERY_LENGTH}.")
    if not 1 <= limit <= MAX_LIMIT:
        raise GitHubError(f"limit must be between 1 and {MAX_LIMIT}, got {limit}.")
    if page < 1:
        raise GitHubError(f"page must be 1 or greater, got {page}.")


def _public_query(query: str) -> str:
    """Add ``is:public`` unless the caller already wrote it."""
    if "is:public" in query.lower():
        return query
    return f"{query} is:public"


def _is_public_repo(item: dict[str, Any]) -> bool:
    return not item.get("private")


def _is_public_code(item: dict[str, Any]) -> bool:
    return not (item.get("repository") or {}).get("private")


def _is_public_issue(item: dict[str, Any]) -> bool:
    # Search items carry no repository visibility flag; a repository_url outside
    # ``/repos/`` cannot happen, so treat a missing owner/repo as suspicious and drop it.
    url = str(item.get("repository_url") or "")
    owner_repo = url.removeprefix("https://api.github.com/repos/") if url.startswith("https://api.github.com/repos/") else ""
    return bool(owner_repo) and "/" in owner_repo


def _login(item: dict[str, Any]) -> str:
    return str((item.get("user") or {}).get("login") or "")


def _file_counts(data: dict[str, Any]) -> list[int] | None:
    additions, deletions = data.get("additions"), data.get("deletions")
    if additions is None or deletions is None:
        return None
    try:
        return [int(additions), int(deletions)]
    except (TypeError, ValueError):
        return None


def _body_clip(text: str) -> dict[str, Any]:
    """Clip a description to a line and character budget."""
    lines = _split_lines(text)
    shown: list[str] = []
    used = 0
    for line in lines[:MAX_BODY_LINES]:
        if used + len(line) + 1 > MAX_BODY_CHARS:
            if not shown:  # always show where the first line starts
                shown.append(line[:MAX_BODY_CHARS])
            return {"total_lines": len(lines), "lines": shown, "truncated": True}
        shown.append(line)
        used += len(line) + 1
    return {
        "total_lines": len(lines),
        "lines": shown,
        "truncated": len(shown) < len(lines),
    }


def _diff_clip(text: str) -> dict[str, Any]:
    """Clip diff text to a character budget, cutting at the last complete line that fits."""
    if len(text) <= MAX_DIFF_CHARS:
        return {"text": text, "total_chars": len(text), "truncated": False}
    window = text[:MAX_DIFF_CHARS]
    cut = window.rfind("\n")
    shown = window if cut < 0 else window[:cut]  # a monster first line still shows its start
    return {"text": shown, "total_chars": len(text), "truncated": True}


def _split_rate_limited(response: httpx.Response) -> tuple[bool, str]:
    """Report whether GitHub is rate limiting, and for how long to wait."""
    retry_after = response.headers.get("retry-after")
    if retry_after is not None:
        return True, retry_after
    if response.headers.get("x-ratelimit-remaining") == "0":
        reset = response.headers.get("x-ratelimit-reset", "")
        if reset.isdigit():
            return True, str(max(0, int(reset) - int(time.time())))
    return False, ""


def _error_message(response: httpx.Response, path: str) -> str:
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    detail = ""
    if isinstance(body, dict):
        detail = str(body.get("message") or "")
        errors = body.get("errors")
        if isinstance(errors, list):
            extra = "; ".join(str(e.get("message", e)) for e in errors if isinstance(e, dict))
            if extra:
                detail = f"{detail} ({extra[:300]})"

    if status in (401, 403) and "bad credentials" in detail.lower():
        return "GitHub rejected the token. Check that GITHUB_PAT holds a valid, unexpired token."
    limited, wait = _split_rate_limited(response)
    if status == 429 or (status == 403 and limited) or "rate limit" in detail.lower():
        if wait.isdigit():
            minutes, seconds = divmod(int(wait), 60)
            when = f"{minutes} min {seconds} s" if minutes else f"{seconds} s"
        else:
            when = "about a minute"
        return f"GitHub search rate limit reached (HTTP {status}). Retry in {when}."
    if status == 401:
        return "GitHub requires a token for this search (HTTP 401). Set GITHUB_PAT and try again."
    if status == 422:
        return f"GitHub rejected the query (HTTP 422): {detail or 'validation failed'}."
    return f"GitHub API returned HTTP {status} for {path}{': ' + detail if detail else ''}."


def _describe(exc: BaseException) -> str:
    """Name the exception class too: some low-level errors carry an empty message."""
    parts = [type(exc).__name__]
    text = str(exc)
    if text:
        parts.append(text)
    cause = exc.__cause__
    if cause is not None and str(cause) and str(cause) not in text:
        parts.append(f"caused by {type(cause).__name__}: {cause}")
    return ": ".join(parts)


def _repo_names(owner: str, repo: str) -> tuple[str, str]:
    owner, repo = owner.strip(), repo.strip()
    for label, value in (("owner", owner), ("repo", repo)):
        if not value or len(value) > 100 or "/" in value or any(ch.isspace() for ch in value):
            raise GitHubError(f"{label} must be a single GitHub {label} name without spaces or slashes, got {value!r}.")
    return owner, repo


def _split_lines(text: str) -> list[str]:
    """Split on newlines only, drop the trailing empty line and CR line endings."""
    if not text:
        return []
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        kb = size / 1024
        return f"{kb:.0f} KB" if kb >= 100 else f"{kb:.1f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


class GitHubClient:
    """A thin async wrapper over the public GitHub REST endpoints this server exposes."""

    def __init__(
        self,
        token: str | None = None,
        *,
        base_url: str = API_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"gh-mcp/{__version__}",
            "X-GitHub-Api-Version": API_VERSION,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers=headers,
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=True,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def search_repositories(
        self,
        query: str,
        *,
        sort: RepoSort = "best",
        order: Order = "desc",
        limit: int = DEFAULT_LIMIT,
        page: int = 1,
    ) -> dict[str, Any]:
        """Search public repositories. ``sort="best"`` leaves GitHub's relevance ranking in place."""
        _check_page_args(query, limit, page)
        qualified = _public_query(query)
        params: dict[str, Any] = {"q": qualified, "per_page": limit, "page": page}
        if sort != "best":
            params["sort"] = sort
            params["order"] = order
        data = await self._get("/search/repositories", params)
        raw = data.get("items") or []
        items = [item for item in raw if _is_public_repo(item)]
        return {
            "query": qualified,
            "total_count": int(data.get("total_count") or 0),
            "incomplete_results": bool(data.get("incomplete_results")),
            "items": items,
            "hidden_private": len(raw) - len(items),
        }

    async def search_code(
        self,
        query: str,
        *,
        limit: int = DEFAULT_LIMIT,
        page: int = 1,
    ) -> dict[str, Any]:
        """Search code in public repositories. Requires a token (GitHub returns 401 without one)."""
        _check_page_args(query, limit, page)
        params = {"q": query, "per_page": limit, "page": page}
        data = await self._get("/search/code", params, accept="application/vnd.github.text-match+json")
        raw = data.get("items") or []
        items = [item for item in raw if _is_public_code(item)]
        return {
            "query": query,
            "total_count": int(data.get("total_count") or 0),
            "incomplete_results": bool(data.get("incomplete_results")),
            "items": items,
            "hidden_private": len(raw) - len(items),
        }

    async def search_commits(
        self,
        query: str,
        *,
        sort: CommitSort = "best",
        order: Order = "desc",
        limit: int = DEFAULT_LIMIT,
        page: int = 1,
    ) -> dict[str, Any]:
        """Search commits in public repositories, via ``GET /search/commits``.

        Unlike code search, this works without a token (at lower rate limits). Each
        result carries a ``repository`` object with a visibility flag, so private
        matches are dropped here rather than filtered server-side.
        """
        _check_page_args(query, limit, page)
        # GitHub refuses qualifiers-only commit queries ("Search text is required");
        # is:public is a qualifier, so a word-only query still needs it spelled out.
        qualified = f"{query} is:public" if "is:public" not in query.lower() else query
        params: dict[str, Any] = {"q": qualified, "per_page": limit, "page": page}
        if sort != "best":
            params["sort"] = sort
            params["order"] = order
        data = await self._get("/search/commits", params, accept="application/vnd.github.text-match+json")
        raw = data.get("items") or []
        items = [item for item in raw if _is_public_code(item)]
        return {
            "query": qualified,
            "total_count": int(data.get("total_count") or 0),
            "incomplete_results": bool(data.get("incomplete_results")),
            "items": items,
            "hidden_private": len(raw) - len(items),
        }

    async def get_file_contents(
        self,
        owner: str,
        repo: str,
        *,
        path: str = "",
        ref: str | None = None,
        recursive: bool = False,
        start_line: int = 1,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        """Read a text file, list a directory, or (with ``recursive``) show a directory tree of a public repository."""
        owner, repo = _repo_names(owner, repo)
        path = "/".join(part for part in (path or "").strip().strip("/").split("/") if part)
        if ref is not None and not ref.strip():
            ref = None
        if start_line < 1:
            raise GitHubError(f"start_line must be 1 or greater, got {start_line}.")
        if end_line is not None and end_line < start_line:
            raise GitHubError("end_line must not be before start_line.")

        # The visibility check is what keeps this public-only: the contents endpoint
        # itself does not say whether the repository is private.
        info_task = asyncio.ensure_future(self._require_public(owner, repo))
        try:
            if recursive:
                # _tree needs the default branch when ref is unset, so it waits for info.
                info = await info_task
                shown_ref = ref or str(info.get("default_branch") or "default branch")
                return await self._tree(owner, repo, path, shown_ref)

            contents_task = asyncio.ensure_future(
                self._get(
                    f"/repos/{owner}/{repo}/contents/{quote(path, safe='/')}",
                    {"ref": ref} if ref else {},
                )
            )
            # Concurrent visibility check and content fetch: the check gates the
            # response, not the request — a private repository's contents call 404s
            # at GitHub either way, and the check's message is the one surfaced.
            info_result, data_result = await asyncio.gather(info_task, contents_task, return_exceptions=True)
            if isinstance(info_result, BaseException):
                raise info_result
            info = info_result
            if isinstance(data_result, BaseException):
                if getattr(data_result, "status_code", None) == 404:
                    shown_ref = ref or str(info.get("default_branch") or "default branch")
                    raise GitHubError(
                        f"Nothing found at `{path or '/'}` in {owner}/{repo} at `{shown_ref}`. Check the path and ref."
                    ) from data_result
                raise data_result
            data = data_result
        finally:
            if not info_task.done():
                info_task.cancel()
        shown_ref = ref or str(info.get("default_branch") or "default branch")

        where = f"{owner}/{repo} at `{shown_ref}`"
        if isinstance(data, list):
            entries = [
                {
                    "name": str(entry.get("name", "")),
                    "path": str(entry.get("path", "")),
                    "type": str(entry.get("type", "")),
                    "size": int(entry.get("size") or 0),
                    "target": entry.get("target"),
                }
                for entry in data
                if isinstance(entry, dict)
            ]
            return {
                "kind": "directory",
                "owner": owner,
                "repo": repo,
                "ref": shown_ref,
                "path": path,
                "entries": entries,
            }
        if isinstance(data, dict) and data.get("type") == "file":
            return self._file(owner, repo, shown_ref, path, data, start_line, end_line)
        kind = data.get("type") if isinstance(data, dict) else "unknown"
        raise GitHubError(f"`{path}` in {where} is a {kind}, not a file or directory.")

    async def search_issues(
        self,
        query: str,
        *,
        kind: IssueKind = "issue",
        sort: IssueSort = "best",
        order: Order = "desc",
        limit: int = DEFAULT_LIMIT,
        page: int = 1,
    ) -> dict[str, Any]:
        """Search issues or pull requests in public repositories, via ``GET /search/issues``."""
        _check_page_args(query, limit, page)
        qualifier = "is:pr" if kind == "pull_request" else "is:issue"
        qualified = _public_query(f"{query} {qualifier}")
        params: dict[str, Any] = {
            "q": qualified,
            "per_page": limit,
            "page": page,
            "advanced_search": "true",
        }
        if sort != "best":
            params["sort"] = sort
            params["order"] = order
        data = await self._get("/search/issues", params, accept="application/vnd.github.text-match+json")
        raw = data.get("items") or []
        items = [item for item in raw if _is_public_issue(item)]
        return {
            "query": qualified,
            "kind": kind,
            "total_count": int(data.get("total_count") or 0),
            "incomplete_results": bool(data.get("incomplete_results")),
            "items": items,
            "hidden_private": len(raw) - len(items),
        }

    async def get_issue(self, owner: str, repo: str, number: int, *, comments: bool = False) -> dict[str, Any]:
        """Read one issue in a public repository, with its description body.

        With ``comments=True``, the conversation comments follow (the same endpoint
        serves a pull request's conversation comments too).
        """
        return await self._issue_or_pull(owner, repo, number, "issues", comments=comments)

    async def get_pull_request(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        detail: PullDetail = "none",
        review_comments: bool = False,
        reviews: bool = False,
    ) -> dict[str, Any]:
        """Read one pull request in a public repository, with its description body.

        ``detail`` adds the changed-file list (``stats``) or that plus the full diff
        text (``full_patch``); ``review_comments`` and ``reviews`` add the inline
        review comments and the submitted reviews.
        """
        return await self._issue_or_pull(
            owner,
            repo,
            number,
            "pulls",
            detail=detail,
            review_comments=review_comments,
            reviews=reviews,
        )

    async def _issue_or_pull(
        self,
        owner: str,
        repo: str,
        number: int,
        endpoint: str,
        *,
        comments: bool = False,
        detail: PullDetail = "none",
        review_comments: bool = False,
        reviews: bool = False,
    ) -> dict[str, Any]:
        owner, repo = _repo_names(owner, repo)
        if number < 1:
            raise GitHubError(f"number must be 1 or greater, got {number}.")
        # Same visibility check as get_file_contents: the issues/pulls endpoints do not
        # reveal visibility. Every request goes out concurrently; the check's error is
        # the one surfaced for private repositories (their content calls 404 anyway).
        what = "issue" if endpoint == "issues" else "pull request"
        not_found = f"No {what} #{number} found in {owner}/{repo}. Check the number, or whether it is the other kind."
        jobs: dict[str, Coroutine[Any, Any, Any]] = {
            "item": self._get(f"/repos/{owner}/{repo}/{endpoint}/{number}", {}, not_found=not_found)
        }
        if comments:
            # PR conversation comments live on the issues endpoint too; only inline
            # review comments on the diff live on /pulls/{n}/comments.
            jobs["issue_comments"] = self._get(f"/repos/{owner}/{repo}/issues/{number}/comments", {"per_page": MAX_COMMENTS})
        if detail != "none":
            jobs["files"] = self._get(
                f"/repos/{owner}/{repo}/pulls/{number}/files",
                {"per_page": MAX_PR_FILES},
                not_found=not_found,
            )
        if detail == "full_patch":
            # The raw diff of the same endpoint under a different media type: plain
            # text, never JSON-wrapped (a JSON round-trip inflates diffs badly).
            jobs["diff"] = self._get_text(
                f"/repos/{owner}/{repo}/pulls/{number}",
                accept="application/vnd.github.diff",
                not_found=not_found,
            )
        if review_comments:
            jobs["review_comments"] = self._get(
                f"/repos/{owner}/{repo}/pulls/{number}/comments",
                {"per_page": MAX_COMMENTS},
                not_found=not_found,
            )
        if reviews:
            jobs["reviews"] = self._get(
                f"/repos/{owner}/{repo}/pulls/{number}/reviews",
                {"per_page": MAX_COMMENTS},
                not_found=not_found,
            )
        data = await self._gather_checked(owner, repo, jobs)
        item = data["item"]
        result: dict[str, Any] = {
            "owner": owner,
            "repo": repo,
            "number": number,
            "title": str(item.get("title") or ""),
            "state": str(item.get("state") or ""),
            "user": _login(item),
            "created_at": str(item.get("created_at") or ""),
            "updated_at": str(item.get("updated_at") or ""),
            "closed_at": item.get("closed_at"),
            "labels": [str(label.get("name", "")) for label in item.get("labels") or [] if isinstance(label, dict)],
            "comments": int(item.get("comments") or 0),
            "html_url": str(item.get("html_url") or ""),
            "body": _body_clip(str(item.get("body") or "")),
            "is_pull_request": bool(item.get("pull_request")) or endpoint == "pulls",
        }
        if "issue_comments" in data:
            raw = [entry for entry in data["issue_comments"] or [] if isinstance(entry, dict)]
            result["issue_comments"] = {
                "items": [
                    {
                        "user": _login(entry),
                        "created_at": str(entry.get("created_at") or ""),
                        "body": _body_clip(str(entry.get("body") or "")),
                    }
                    for entry in raw
                ],
                "total": max(result["comments"], len(raw)),
                "truncated": result["comments"] > len(raw),
            }
        if "files" in data:
            raw = [entry for entry in data["files"] or [] if isinstance(entry, dict)]
            result["files"] = {
                # The file list is the cheap view: patches are deliberately dropped
                # here (detail=full_patch is where the diff text lives).
                "items": [
                    {
                        "filename": str(entry.get("filename") or ""),
                        "status": str(entry.get("status") or ""),
                        "additions": int(entry.get("additions") or 0),
                        "deletions": int(entry.get("deletions") or 0),
                        "changes": int(entry.get("changes") or 0),
                    }
                    for entry in raw
                ],
                "total": len(raw),
                "truncated": len(raw) >= MAX_PR_FILES,
            }
        if "diff" in data:
            result["diff"] = _diff_clip(str(data["diff"]))
        if "review_comments" in data:
            raw = [entry for entry in data["review_comments"] or [] if isinstance(entry, dict)]
            result["review_comments"] = {
                "items": [
                    {
                        "path": str(entry.get("path") or ""),
                        "line": entry.get("line") if entry.get("line") is not None else entry.get("original_line"),
                        "user": _login(entry),
                        "body": _body_clip(str(entry.get("body") or "")),
                    }
                    for entry in raw
                ],
                "truncated": len(raw) >= MAX_COMMENTS,
            }
        if "reviews" in data:
            raw = [entry for entry in data["reviews"] or [] if isinstance(entry, dict)]
            result["reviews"] = {
                "items": [
                    {
                        "state": str(entry.get("state") or ""),
                        "user": _login(entry),
                        "body": _body_clip(str(entry.get("body") or "")),
                    }
                    for entry in raw
                ],
                "truncated": len(raw) >= MAX_COMMENTS,
            }
        return result

    async def get_commit(
        self,
        owner: str,
        repo: str,
        sha: str,
        *,
        detail: CommitDetail = "stats",
    ) -> dict[str, Any]:
        """Read one commit of a public repository: message, author, dates and files.

        ``detail`` picks the depth: ``stats`` (default) lists the touched files with
        their change counts, ``full_patch`` adds each file's patch as diff text,
        ``none`` keeps the metadata only.
        """
        owner, repo = _repo_names(owner, repo)
        sha = sha.strip()
        if not sha or len(sha) > 100 or any(ch.isspace() for ch in sha):
            raise GitHubError(f"sha must be a commit SHA or ref name without whitespace, got {sha!r}.")
        not_found = f"No commit `{sha[:10]}` found in {owner}/{repo}. Check the SHA, or whether it is a branch or tag name instead."
        jobs: dict[str, Coroutine[Any, Any, Any]] = {
            "commit": self._get(
                f"/repos/{owner}/{repo}/commits/{quote(sha, safe='')}",
                {},
                not_found=not_found,
            )
        }
        data = await self._gather_checked(owner, repo, jobs)
        commit = data["commit"]
        info = commit.get("commit") or {}
        author = info.get("author") or {}
        raw_files = [entry for entry in commit.get("files") or [] if isinstance(entry, dict)]
        files: list[dict[str, Any]] = []
        patch_chars = 0
        patches_stopped = False
        for entry in raw_files[:MAX_COMMIT_FILES]:
            item: dict[str, Any] = {
                "filename": str(entry.get("filename") or ""),
                "status": str(entry.get("status") or ""),
                "additions": int(entry.get("additions") or 0),
                "deletions": int(entry.get("deletions") or 0),
                "changes": int(entry.get("changes") or 0),
            }
            if detail == "full_patch" and not patches_stopped:
                patch = str(entry.get("patch") or "")
                if patch:
                    # One shared character budget for every patch of the commit:
                    # when it runs out, the remaining files stay listed without them.
                    if patch_chars + len(patch) <= MAX_DIFF_CHARS:
                        item["patch"] = patch
                        patch_chars += len(patch)
                    elif patch_chars == 0:  # the first patch alone exceeds the budget
                        item["patch"] = _diff_clip(patch)["text"]
                        item["patch_clipped"] = True
                        patch_chars = MAX_DIFF_CHARS
                    else:
                        patches_stopped = True
            files.append(item)
        stats = _file_counts(commit.get("stats") or {})
        return {
            "owner": owner,
            "repo": repo,
            "sha": str(commit.get("sha") or sha),
            "message": _body_clip(str(info.get("message") or "")),
            "author": str(author.get("name") or "") or _login(commit),
            "author_date": str(author.get("date") or ""),
            "html_url": str(commit.get("html_url") or ""),
            "stats": {"additions": stats[0], "deletions": stats[1]} if stats else None,
            "files": {
                "items": files,
                "total": len(raw_files),
                "truncated": len(raw_files) >= MAX_COMMIT_FILES,
                "patches_stopped": patches_stopped,
            }
            if detail != "none"
            else None,
        }

    async def require_public(self, owner: str, repo: str) -> dict[str, Any]:
        """Public wrapper for the visibility check: refuse non-public repositories."""
        return await self._require_public(owner, repo)

    async def _require_public(self, owner: str, repo: str) -> dict[str, Any]:
        info = await self._get(
            f"/repos/{owner}/{repo}",
            {},
            not_found=(
                f"Repository {owner}/{repo} was not found. It may not exist, or it may be private: private repositories are never served."
            ),
        )
        if info.get("private", True):  # a missing flag counts as not public
            raise GitHubError(f"{owner}/{repo} is not a public repository. Only public repositories are served.")
        return info

    async def _gather_checked(
        self,
        owner: str,
        repo: str,
        jobs: Mapping[str, Coroutine[Any, Any, Any]],
    ) -> dict[str, Any]:
        """Run the visibility check alongside every content job, concurrency-style.

        The check gates the response, not the requests: a private repository's
        content calls 404 at GitHub either way, and the check's error is the one
        surfaced. With several jobs pending, any content error still wins over
        a lost race with a late-checking-visibility request.
        """
        check = asyncio.ensure_future(self._require_public(owner, repo))
        try:
            results = await asyncio.gather(check, *jobs.values(), return_exceptions=True)
        finally:
            if not check.done():
                check.cancel()
        check_result, job_results = results[0], results[1:]
        if isinstance(check_result, BaseException):
            raise check_result  # a private or missing repository refuses before any content
        for result in job_results:
            if isinstance(result, BaseException):
                raise result  # first content error in the caller's job order
        return dict(zip(jobs.keys(), job_results, strict=True))

    async def _tree(self, owner: str, repo: str, path: str, shown_ref: str) -> dict[str, Any]:
        data = await self._get(
            f"/repos/{owner}/{repo}/git/trees/{quote(shown_ref, safe='')}",
            {"recursive": "1"},
            not_found=f"No tree at `{shown_ref}` in {owner}/{repo}. Check the ref.",
        )
        api_truncated = bool(data.get("truncated"))
        prefix = f"{path}/" if path else ""
        entries = []
        for entry in data.get("tree") or []:
            if not isinstance(entry, dict):
                continue
            entry_path = str(entry.get("path") or "")
            if entry_path == path or (prefix and not entry_path.startswith(prefix)):
                continue
            entries.append(
                {
                    "path": entry_path,
                    "type": entry.get("type"),
                    "size": int(entry.get("size") or 0),
                }
            )
        if path and not entries:
            if api_truncated:
                raise GitHubError(
                    f"`{path}` is not within the part of the tree GitHub returned for {owner}/{repo} "
                    "(the tree is truncated). List its parent directory without `recursive`."
                )
            raise GitHubError(f"No directory `{path}` in {owner}/{repo} at `{shown_ref}`.")
        return {
            "kind": "tree",
            "owner": owner,
            "repo": repo,
            "ref": shown_ref,
            "path": path,
            "entries": entries[:MAX_TREE_ENTRIES],
            "total": len(entries),
            "api_truncated": api_truncated,
        }

    @staticmethod
    def _file(
        owner: str,
        repo: str,
        shown_ref: str,
        path: str,
        data: dict[str, Any],
        start_line: int,
        end_line: int | None,
    ) -> dict[str, Any]:
        where = f"`{path}` in {owner}/{repo} at `{shown_ref}`"
        size = int(data.get("size") or 0)
        content, encoding = data.get("content"), data.get("encoding")
        if content is None or encoding != "base64":
            raise GitHubError(f"{where} is {human_size(size)}: too large to read (GitHub serves file content up to 1 MB).")
        try:
            raw = base64.b64decode("".join(content.split()), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise GitHubError(f"GitHub returned content for {where} that is not valid base64.") from exc
        try:
            text = raw.decode("utf-8").lstrip("\ufeff")
        except UnicodeDecodeError:
            text = None
        if text is None or "\x00" in text:
            raise GitHubError(f"{where} is a binary file ({human_size(size)}); only text files are shown.")

        result: dict[str, Any] = {
            "kind": "file",
            "owner": owner,
            "repo": repo,
            "ref": shown_ref,
            "path": path,
            "sha": str(data.get("sha") or ""),
            "size": size,
            "total_lines": 0,
        }
        lines = _split_lines(text)
        result["total_lines"] = len(lines)
        if not lines:
            return {
                **result,
                "start_line": 0,
                "end_line": 0,
                "stop_reason": None,
                "lines": [],
            }
        if start_line > len(lines):
            word = "line" if len(lines) == 1 else "lines"
            raise GitHubError(f"start_line is {start_line} but {where} has only {len(lines)} {word}.")
        last_allowed = min(
            end_line if end_line is not None else len(lines),
            len(lines),
            start_line + MAX_LINES - 1,
        )
        shown: list[str] = []
        used = 0
        stop_reason: str | None = None
        for number in range(start_line, last_allowed + 1):
            line = lines[number - 1]
            if used + len(line) + 1 > MAX_CHARS:
                if shown:
                    stop_reason = "chars"
                    break
                line = line[:MAX_CHARS]  # always show at least where the first line starts
                shown.append(line)
                stop_reason = "long_line"
                break
            shown.append(line)
            used += len(line) + 1
        end = start_line + len(shown) - 1
        if stop_reason is None and end < len(lines):
            stop_reason = "lines"
        return {
            **result,
            "start_line": start_line,
            "end_line": end,
            "stop_reason": stop_reason,
            "lines": shown,
        }

    async def _get(
        self,
        path: str,
        params: dict[str, Any],
        *,
        accept: str | None = None,
        not_found: str | None = None,
    ) -> Any:
        headers = {"Accept": accept} if accept else {}
        try:
            response = await self._client.get(path, params=params, headers=headers)
        except httpx.TimeoutException as exc:
            raise GitHubError(f"GitHub API timed out ({type(exc).__name__}). Try again or narrow the query.") from exc
        except httpx.HTTPError as exc:
            raise GitHubError(f"Cannot reach the GitHub API. {_describe(exc)}") from exc
        if response.status_code == 404 and not_found:
            raise GitHubError(not_found, status_code=404)
        if response.status_code != 200:
            raise GitHubError(_error_message(response, path), status_code=response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise GitHubError(f"GitHub API returned a non-JSON response (HTTP {response.status_code}).") from exc
        if not isinstance(payload, (dict, list)):  # directory listings are JSON arrays
            raise GitHubError("GitHub API returned an unexpected response shape.")
        return payload

    async def _get_text(
        self,
        path: str,
        *,
        accept: str,
        not_found: str | None = None,
    ) -> str:
        """Fetch an endpoint as raw text (diff media types), never JSON-wrapped."""
        headers = {"Accept": accept}
        try:
            response = await self._client.get(path, params={}, headers=headers)
        except httpx.TimeoutException as exc:
            raise GitHubError(f"GitHub API timed out ({type(exc).__name__}). Try again or narrow the query.") from exc
        except httpx.HTTPError as exc:
            raise GitHubError(f"Cannot reach the GitHub API. {_describe(exc)}") from exc
        if response.status_code == 404 and not_found:
            raise GitHubError(not_found, status_code=404)
        if response.status_code != 200:
            raise GitHubError(_error_message(response, path), status_code=response.status_code)
        return response.text
