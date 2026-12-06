"""PR detail levels, comments, reviews and get_commit against a fake GitHub. No network."""

from __future__ import annotations

import httpx
import pytest
from fake_github import (
    FakeGitHub,
    comment,
    commit_detail,
    issue_item,
    pull_file,
    pull_or_diff,
    review,
    review_comment,
    routes,
)
from mcp.server.mcpserver.exceptions import ToolError

from gh_mcp.github import (
    MAX_COMMENTS,
    MAX_COMMIT_FILES,
    MAX_DIFF_CHARS,
    MAX_PR_FILES,
    GitHubError,
)
from gh_mcp.render import commit as render_commit
from gh_mcp.render import issue as render_issue
from gh_mcp.server import AppContext, get_commit, get_issue, get_pull_request

REPO = "/repos/o/r"
ISSUE = REPO + "/issues/7"
ISSUE8 = REPO + "/issues/8"
PULL = REPO + "/pulls/8"
COMMIT = REPO + "/commits/" + "a" * 40
PUBLIC = {"private": False, "default_branch": "main"}

DIFF = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"


def params_of(request: httpx.Request) -> dict[str, str]:
    return dict(request.url.params.multi_items())


def public(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=PUBLIC)


def static(payload: object):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    return handler


def empty_list(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=[])


# ---------- get_issue: conversation comments ----------


@pytest.mark.anyio
async def test_get_issue_with_comments_reads_the_issue_comments_endpoint():
    table = {
        REPO: public,
        ISSUE: static(issue_item(7, title="Crash on start", comments=2)),
        ISSUE + "/comments": static([comment(), comment(user="bob", body="Also on 3.10.")]),
    }
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        result = await client.get_issue("o", "r", 7, comments=True)

    paths = [request.url.path for request in fake.requests]
    assert ISSUE in paths and ISSUE + "/comments" in paths
    (comments_request,) = [request for request in fake.requests if request.url.path == ISSUE + "/comments"]
    assert params_of(comments_request) == {"per_page": str(MAX_COMMENTS)}
    assert len(result["issue_comments"]["items"]) == 2
    assert result["issue_comments"]["items"][1]["user"] == "bob"
    assert result["issue_comments"]["truncated"] is False


@pytest.mark.anyio
async def test_get_issue_without_comments_sends_one_request_less():
    table = {REPO: public, ISSUE: static(issue_item(7))}
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        await client.get_issue("o", "r", 7)
    assert [request.url.path for request in fake.requests] == [REPO, ISSUE]


@pytest.mark.anyio
async def test_pr_conversation_comments_use_the_issues_endpoint_and_review_comments_do_not():
    item = issue_item(8, title="Fix leak", pull_request=True, comments=1)
    table = {
        REPO: public,
        ISSUE8: static(item),
        ISSUE8 + "/comments": static([comment()]),
        PULL + "/comments": static([review_comment()]),
        PULL + "/reviews": static([review()]),
    }
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        result = await client.get_issue("o", "r", 8, comments=True)  # a PR number, conversation comments

    paths = [request.url.path for request in fake.requests]
    assert "/repos/o/r/issues/8" in paths
    assert "/repos/o/r/issues/8/comments" in paths
    assert "/repos/o/r/pulls/8/comments" not in paths  # review comments are a separate endpoint
    assert result["issue_comments"]["items"][0]["user"] == "alice"
    assert result["is_pull_request"] is True


@pytest.mark.anyio
async def test_comment_endpoint_404_keeps_the_generic_error_with_its_path():
    # The comments request has no dedicated not-found wording: a 404 there keeps the
    # generic message (it cannot normally happen while the item itself resolves).
    table = {
        REPO: public,
        ISSUE: static(issue_item(7, comments=1)),
        ISSUE + "/comments": lambda request: httpx.Response(404, json={}),
    }
    async with FakeGitHub(routes(table)).client() as client:
        with pytest.raises(GitHubError, match=r"HTTP 404 for /repos/o/r/issues/7/comments"):
            await client.get_issue("o", "r", 7, comments=True)


@pytest.mark.anyio
async def test_more_comments_than_one_page_are_truncated_with_a_footer():
    table = {
        REPO: public,
        ISSUE: static(issue_item(7, comments=MAX_COMMENTS + 9)),
        ISSUE + "/comments": static([comment() for _ in range(MAX_COMMENTS)]),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_issue("o", "r", 7, comments=True)
    assert result["issue_comments"]["truncated"] is True
    assert result["issue_comments"]["total"] == MAX_COMMENTS + 9
    text = render_issue(result, "issue")
    assert f"Showing the first {MAX_COMMENTS} of {MAX_COMMENTS + 9} comments" in text
    assert "the rest are at the URL above" in text


@pytest.mark.anyio
async def test_issue_comment_counter_above_the_shown_items_marks_truncation():
    # The counter in the item is authoritative: 150 comments with one 100-item page shown.
    table = {
        REPO: public,
        ISSUE: static(issue_item(7, comments=150)),
        ISSUE + "/comments": static([comment() for _ in range(MAX_COMMENTS)]),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_issue("o", "r", 7, comments=True)
    assert result["issue_comments"]["total"] == 150
    assert result["issue_comments"]["truncated"] is True


@pytest.mark.anyio
async def test_comments_flag_off_but_counter_set_hints_how_to_read_them():
    table = {REPO: public, ISSUE: static(issue_item(7, comments=3))}
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        result = await client.get_issue("o", "r", 7)
    assert "issue_comments" not in result
    assert ISSUE + "/comments" not in [request.url.path for request in fake.requests]
    text = render_issue(result, "issue")
    assert "3 comments" in text
    assert "Call again with comments=true to read the 3 comments." in text


# ---------- get_pull_request: detail levels ----------


@pytest.mark.anyio
async def test_detail_none_asks_for_the_pr_only():
    table = {REPO: public, PULL: static(issue_item(8, pull_request=True))}
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        result = await client.get_pull_request("o", "r", 8)
    assert [request.url.path for request in fake.requests] == [REPO, PULL]
    assert "files" not in result and "diff" not in result


@pytest.mark.anyio
async def test_detail_stats_lists_files_without_any_patch_text():
    table = {
        REPO: public,
        PULL: static(issue_item(8, pull_request=True)),
        PULL + "/files": static([pull_file(patch="@@ super secret hunk @@")]),
    }
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        result = await client.get_pull_request("o", "r", 8, detail="stats")

    (files_request,) = [request for request in fake.requests if request.url.path == PULL + "/files"]
    assert params_of(files_request) == {"per_page": str(MAX_PR_FILES)}
    assert "diff" not in result
    (file,) = result["files"]["items"]
    assert file["filename"] == "src/a.py" and file["status"] == "modified"
    assert file["additions"] == 10 and file["deletions"] == 2 and file["changes"] == 12
    assert "patch" not in file  # the stats level never carries patch text
    assert result["files"]["truncated"] is False


@pytest.mark.anyio
async def test_detail_full_patch_fetches_the_raw_diff_with_the_diff_media_type():
    table = {
        REPO: public,
        PULL: pull_or_diff(issue_item(8, pull_request=True), DIFF),
        PULL + "/files": static([pull_file(patch=None)]),
    }
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        result = await client.get_pull_request("o", "r", 8, detail="full_patch")

    diff_requests = [request for request in fake.requests if request.url.path == PULL]
    assert diff_requests  # the PR endpoint is fetched twice: JSON record, then raw diff
    assert any(request.headers.get("Accept") == "application/vnd.github.diff" for request in diff_requests)
    assert result["diff"]["text"] == DIFF.rstrip("\n") or result["diff"]["text"] == DIFF
    assert "files" in result  # full_patch keeps the stats file list too


@pytest.mark.anyio
async def test_full_patch_diff_is_the_raw_text_not_json():
    table = {
        REPO: public,
        PULL: pull_or_diff(issue_item(8, pull_request=True), DIFF),
        PULL + "/files": empty_list,
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_pull_request("o", "r", 8, detail="full_patch")
    text = render_issue(result, "pull_request")
    assert "```diff" in text
    assert "-x = 1" in text and "+x = 2" in text
    assert "\\n" not in text and '\\"' not in text  # a JSON round-trip would leave escapes behind


@pytest.mark.anyio
async def test_file_list_over_one_page_is_truncated_with_a_note():
    table = {
        REPO: public,
        PULL: static(issue_item(8, pull_request=True)),
        PULL + "/files": static([pull_file(filename=f"f{n}.py", patch=None) for n in range(MAX_PR_FILES)]),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_pull_request("o", "r", 8, detail="stats")
    assert result["files"]["truncated"] is True
    assert len(result["files"]["items"]) == MAX_PR_FILES
    text = render_issue(result, "pull_request")
    assert "Showing the first 100 files" in text
    assert "more may exist" in text


@pytest.mark.anyio
async def test_giant_diff_is_clipped_to_the_character_budget():
    giant = "+a\n" * 12_000
    table = {
        REPO: public,
        PULL: pull_or_diff(issue_item(8, pull_request=True), giant),
        PULL + "/files": empty_list,
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_pull_request("o", "r", 8, detail="full_patch")
    assert result["diff"]["truncated"] is True
    assert len(result["diff"]["text"]) <= MAX_DIFF_CHARS
    assert result["diff"]["text"].endswith("+a")  # the cut lands on a line boundary
    text = render_issue(result, "pull_request")
    assert "clipped to the first" in text and "characters" in text
    assert "the file list at detail=stats is unaffected" in text


@pytest.mark.anyio
async def test_review_comments_and_reviews_flags_hit_their_own_endpoints():
    table = {
        REPO: public,
        PULL: static(issue_item(8, pull_request=True)),
        PULL + "/comments": static([review_comment()]),
        PULL + "/reviews": static([review()]),
    }
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        result = await client.get_pull_request("o", "r", 8, review_comments=True, reviews=True)

    paths = [request.url.path for request in fake.requests]
    assert PULL + "/comments" in paths and PULL + "/reviews" in paths
    (review_comment_item,) = result["review_comments"]["items"]
    assert review_comment_item == {
        "path": "src/a.py",
        "line": 42,
        "user": "carol",
        "body": {
            "total_lines": 1,
            "lines": ["This needs a lock around the reuse."],
            "truncated": False,
        },
    }
    (review_item,) = result["reviews"]["items"]
    assert review_item["state"] == "CHANGES_REQUESTED" and review_item["user"] == "carol"


@pytest.mark.anyio
async def test_comment_and_review_bodies_are_clipped_to_the_line_budget():
    long_body = "\n".join(f"line {n}" for n in range(1, 150))
    table = {
        REPO: public,
        ISSUE: static(issue_item(7, comments=1)),
        ISSUE + "/comments": static([comment(body=long_body)]),
        PULL: static(issue_item(8, pull_request=True)),
        PULL + "/comments": static([review_comment(body=long_body)]),
        PULL + "/reviews": static([review(body=long_body)]),
    }
    async with FakeGitHub(routes(table)).client() as client:
        issue_result = await client.get_issue("o", "r", 7, comments=True)
        pull_result = await client.get_pull_request("o", "r", 8, review_comments=True, reviews=True)
    _ = issue_result

    for item in (
        issue_result["issue_comments"]["items"][0],
        pull_result["review_comments"]["items"][0],
        pull_result["reviews"]["items"][0],
    ):
        assert len(item["body"]["lines"]) == 100
        assert item["body"]["total_lines"] == 149
        assert item["body"]["truncated"] is True
    text = render_issue(issue_result, "issue")
    assert "clipped to the first 100 of 149 lines" in text


@pytest.mark.anyio
async def test_review_comments_hint_when_only_conversation_comments_were_read():
    table = {
        REPO: public,
        ISSUE8: static(issue_item(8, title="Fix", pull_request=True, comments=2)),
        ISSUE8 + "/comments": static([comment()]),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_issue("o", "r", 8, comments=True)
    text = render_issue(result, "pull_request")
    assert "Comments on diff lines are review comments" in text
    assert "get_pull_request with review_comments=true" in text


@pytest.mark.anyio
async def test_comment_review_and_diff_requests_inherit_the_pull_not_found_error():
    table = {
        REPO: public,
        PULL: static(issue_item(8, pull_request=True)),
        PULL + "/files": lambda request: httpx.Response(404, json={}),
    }
    async with FakeGitHub(routes(table)).client() as client:
        with pytest.raises(GitHubError, match="No pull request #8 found"):
            await client.get_pull_request("o", "r", 8, detail="stats")


@pytest.mark.anyio
async def test_private_repository_is_refused_before_any_detail_is_returned():
    table = {
        REPO: static({"private": True, "default_branch": "main"}),
        PULL: static(issue_item(8, pull_request=True)),
        PULL + "/files": static([pull_file()]),
    }
    async with FakeGitHub(routes(table)).client() as client:
        with pytest.raises(GitHubError, match="not a public repository"):
            await client.get_pull_request("o", "r", 8, detail="full_patch", review_comments=True, reviews=True)


# ---------- get_commit ----------


@pytest.mark.anyio
async def test_get_commit_stats_lists_files_without_patches():
    table = {
        REPO: public,
        COMMIT: static(commit_detail()),
    }
    fake = FakeGitHub(routes(table))
    async with fake.client() as client:
        result = await client.get_commit("o", "r", "a" * 40)

    assert [request.url.path for request in fake.requests] == [REPO, COMMIT]
    assert result["sha"] == "a" * 40
    assert result["stats"] == {"additions": 12, "deletions": 3}
    (file,) = result["files"]["items"]
    assert file["filename"] == "src/a.py" and file["additions"] == 10
    assert "patch" not in file
    text = render_commit(result)
    assert "commit aaaaaaaaaa: fix: close race in connection pool" in text
    assert "The pool reused a closed" in text
    assert "+12 -3 across 1 file" in text
    assert "1. `src/a.py` — modified · +10 -2" in text
    assert "```diff" not in text


@pytest.mark.anyio
async def test_get_commit_full_patch_embeds_each_files_patch_as_diff_blocks():
    table = {
        REPO: public,
        COMMIT: static(commit_detail()),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_commit("o", "r", "a" * 40, detail="full_patch")
    text = render_commit(result)
    assert "```diff" in text
    assert "-x = 1" in text and "+x = 2" in text


@pytest.mark.anyio
async def test_get_commit_none_keeps_metadata_only():
    table = {REPO: public, COMMIT: static(commit_detail())}
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_commit("o", "r", "a" * 40, detail="none")
    text = render_commit(result)
    assert "Changed files" not in text
    assert "commit aaaaaaaaaa: fix: close race in connection pool" in text


@pytest.mark.anyio
async def test_get_commit_patch_budget_stops_after_the_first_files():
    files = [pull_file(filename=f"f{n}.py", patch="+x\n" * 9000, additions=9000, deletions=0, changes=9000) for n in range(4)]
    table = {
        REPO: public,
        COMMIT: static(commit_detail(files=files, additions=36_000, deletions=0)),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_commit("o", "r", "a" * 40, detail="full_patch")

    with_patch = [item for item in result["files"]["items"] if item.get("patch")]
    assert 0 < len(with_patch) < 4  # the shared budget ran out mid-list
    assert result["files"]["patches_stopped"] is True
    text = render_commit(result)
    assert "character budget" in text
    assert "listed without theirs" in text


@pytest.mark.anyio
async def test_first_patch_alone_over_the_budget_is_clipped_not_dropped():
    monster = "+y\n" * 15_000
    table = {
        REPO: public,
        COMMIT: static(commit_detail(files=[pull_file(patch=monster)], additions=15_000, deletions=0)),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_commit("o", "r", "a" * 40, detail="full_patch")
    (file,) = result["files"]["items"]
    assert len(file["patch"]) <= MAX_DIFF_CHARS
    assert file["patch_clipped"] is True
    text = render_commit(result)
    assert "patch clipped to" in text


@pytest.mark.anyio
async def test_file_count_over_the_api_cap_is_truncated_with_a_note():
    files = [pull_file(filename=f"f{n}.py", patch=None) for n in range(MAX_COMMIT_FILES + 2)]
    table = {
        REPO: public,
        COMMIT: static(commit_detail(files=files, additions=0, deletions=0)),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_commit("o", "r", "a" * 40)
    assert result["files"]["total"] == MAX_COMMIT_FILES + 2
    assert len(result["files"]["items"]) == MAX_COMMIT_FILES
    assert result["files"]["truncated"] is True
    text = render_commit(result)
    assert "GitHub caps a commit's file list at 300 entries" in text


@pytest.mark.anyio
async def test_file_count_exactly_at_the_api_cap_is_flagged():
    """GitHub returns at most 300 files — hitting the cap exactly means there may be more."""
    files = [pull_file(filename=f"f{n}.py", patch=None) for n in range(MAX_COMMIT_FILES)]
    table = {
        REPO: public,
        COMMIT: static(commit_detail(files=files, additions=0, deletions=0)),
    }
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_commit("o", "r", "a" * 40)
    assert result["files"]["total"] == MAX_COMMIT_FILES
    assert result["files"]["truncated"] is True  # >= semantics: the cap itself signals "may be more"


@pytest.mark.anyio
async def test_get_commit_not_found_and_bad_sha():
    table = {
        REPO: public,
        COMMIT: lambda request: httpx.Response(404, json={}),
    }
    async with FakeGitHub(routes(table)).client() as client:
        with pytest.raises(GitHubError, match="No commit `aaaaaaaaaa` found in o/r"):
            await client.get_commit("o", "r", "a" * 40)

    fake = FakeGitHub(routes({REPO: public}))
    async with fake.client() as client:
        with pytest.raises(GitHubError, match="sha must be a commit SHA"):
            await client.get_commit("o", "r", "")
    assert fake.requests == []


@pytest.mark.anyio
async def test_commit_stats_missing_still_renders():
    detail = commit_detail()
    del detail["stats"]
    table = {REPO: public, COMMIT: static(detail)}
    async with FakeGitHub(routes(table)).client() as client:
        result = await client.get_commit("o", "r", "a" * 40)
    assert result["stats"] is None
    text = render_commit(result)
    assert "+0 -0" not in text.split("\n")[1]


@pytest.mark.anyio
async def test_get_commit_refuses_private_repositories():
    table = {
        REPO: static({"private": True, "default_branch": "main"}),
        COMMIT: static(commit_detail()),
    }
    async with FakeGitHub(routes(table)).client() as client:
        with pytest.raises(GitHubError, match="not a public repository"):
            await client.get_commit("o", "r", "a" * 40)


# ---------- tool logic ----------


@pytest.mark.anyio
async def test_tool_logic_get_issue_with_comments_renders_the_thread():
    table = {
        REPO: public,
        ISSUE: static(issue_item(7, title="Crash", comments=1)),
        ISSUE + "/comments": static([comment()]),
    }
    async with FakeGitHub(routes(table)).client() as client:
        app = AppContext(client=client, has_token=True)
        text = await get_issue(app, "o", "r", 7, comments=True)
    assert "Conversation comments (1 comment):" in text
    assert "1. alice · 2026-01-05" in text
    assert "Reproduced on 3.11" in text


@pytest.mark.anyio
async def test_tool_logic_get_pull_request_full_detail_renders_files_and_diff():
    table = {
        REPO: public,
        PULL: pull_or_diff(issue_item(8, title="Fix leak", pull_request=True), DIFF),
        PULL + "/files": static([pull_file()]),
    }
    async with FakeGitHub(routes(table)).client() as client:
        app = AppContext(client=client, has_token=True)
        text = await get_pull_request(app, "o", "r", 8, detail="full_patch")
    assert "`o/r` — pull request #8: Fix leak" in text
    assert "Changed files (1):" in text
    assert "1. `src/a.py` — modified · +10 -2" in text
    assert "```diff" in text and "+x = 2" in text


@pytest.mark.anyio
async def test_tool_logic_get_commit_maps_github_errors_to_tool_errors():
    table = {
        REPO: public,
        COMMIT: lambda request: httpx.Response(500, json={"message": "boom"}),
    }
    with pytest.raises(ToolError, match="HTTP 500"):
        async with FakeGitHub(routes(table)).client() as client:
            await get_commit(AppContext(client=client, has_token=True), "o", "r", "a" * 40)
