"""What only the host knows, and the comment on the pull request.

Everything in a report can be read from git. GitHub adds what git does not record: the title a
pull request has now, who opened it, its labels, and which pull request a rebased commit came
from. All of it is optional: without a token the report is the same, with names from the commits.

The token goes to the API host in the ``Authorization`` header and nowhere else, and that host
has to be reached over HTTPS. A redirect is followed only when it stays on that host; whatever
comes back that is not what GitHub sends is a ``GitHubError``, never a traceback.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from .config import Config
from .gitrepo import Repo
from .model import PullRequest, Report, Signal

_BATCH = 40
_MOST_LOOKUPS = 400  # pull requests or commits asked about in one report
_MOST_BYTES = 20_000_000  # of one answer; a page of comments is a small fraction of this
_REDIRECTS = (301, 302, 303, 307, 308)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would follow a redirect with the token still in the request, and turn a POST into a GET."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class GitHubError(RuntimeError):
    """The API refused or could not be reached; the message says which and why."""


class GitHub:
    def __init__(self, token: str, api_url: str = "https://api.github.com", *, timeout: float = 20.0) -> None:
        api_url = api_url.rstrip("/")
        if not re.match(r"^https://[^/\s]+", api_url) and not re.match(
            r"^http://(localhost|127\.0\.0\.1)(:\d+)?(/|$)", api_url
        ):
            raise GitHubError(f"the API address must start with https://, not {api_url!r}")
        if not token or any(ch in token for ch in "\r\n"):
            raise GitHubError("no usable token: set GITHUB_TOKEN")
        self.api_url, self.token, self.timeout = api_url, token, timeout
        self._login: str | None = None  # who the token is, once asked

    @property
    def graphql_url(self) -> str:
        # GitHub Enterprise Server: REST lives under /api/v3, GraphQL under /api/graphql
        return re.sub(r"/api/v3$", "/api", self.api_url) + "/graphql"

    def request(self, method: str, url: str, body: Any = None) -> Any:
        if not url.startswith(("https://", "http://")):
            url = f"{self.api_url}/{url.lstrip('/')}"
        if _origin(url) != _origin(self.api_url):
            raise GitHubError("refusing to send the token to another host")
        data = json.dumps(body).encode() if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "whatships",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        # asking again is safe for a question; a comment sent twice is two comments
        again = method == "GET" or url == self.graphql_url
        last: Exception | None = None
        attempt = hops = 0
        while attempt < 3:
            request = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                raw = self._send(request)
            except urllib.error.HTTPError as error:
                if error.code in _REDIRECTS and error.headers.get("Location"):
                    target = urllib.parse.urljoin(url, error.headers["Location"])
                    hops += 1
                    if _origin(target) != _origin(self.api_url) or hops > 4:
                        raise GitHubError("GitHub redirected to another host; the token was not sent there") from error
                    url = target  # a renamed repository: the same request, to where it lives now
                    continue
                detail = _message(error)
                if error.code in (502, 503, 504) and again and attempt < 2:
                    last = error
                    attempt += 1
                    time.sleep(attempt)
                    continue
                if error.code in (401, 403) and "rate limit" in detail.lower():
                    raise GitHubError(f"GitHub's rate limit is used up: {detail}") from error
                if error.code == 401:
                    raise GitHubError("GitHub did not accept the token (401)") from error
                if error.code == 403:
                    raise GitHubError(
                        f"the token may not do this (403): {detail}. For a comment it needs pull-requests: write."
                    ) from error
                if error.code == 404:
                    raise GitHubError(
                        f"not found, or the token cannot see it: {method} {url.removeprefix(self.api_url)}"
                    ) from error
                raise GitHubError(f"GitHub answered {error.code}: {detail}") from error
            except _TooSlow as error:
                raise GitHubError(f"GitHub did not answer within {self.timeout:g} seconds") from error
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as error:
                last = error
                attempt += 1
                if not again:
                    break
                if attempt < 3:
                    time.sleep(attempt)
                continue
            if not raw.strip():
                return None
            try:
                return json.loads(raw)
            except (ValueError, RecursionError) as error:
                raise GitHubError("the answer is not JSON: is the API address a GitHub API?") from error
        raise GitHubError(f"GitHub could not be reached: {last}")

    def _send(self, request: urllib.request.Request) -> bytes:
        """The body of the answer, read within the timeout as a whole and not only between two bytes."""
        deadline = time.monotonic() + self.timeout
        chunks: list[bytes] = []
        size = 0
        with _OPENER.open(request, timeout=self.timeout) as response:
            while True:
                chunk = response.read1(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > _MOST_BYTES:
                    raise GitHubError("the answer is larger than anything the GitHub API sends")
                if time.monotonic() > deadline:
                    raise _TooSlow
            expected = response.headers.get("Content-Length")
            if expected and expected.isdigit() and size < int(expected):
                raise http.client.IncompleteRead(b"".join(chunks), int(expected) - size)
        return b"".join(chunks)

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        answer = self.request("POST", self.graphql_url, {"query": query, "variables": variables})
        if not isinstance(answer, dict):
            raise GitHubError("GitHub's GraphQL API answered with something that is not an object")
        data = answer.get("data")
        if not isinstance(data, dict):  # a missing pull request gives partial data plus an error: only no data is fatal
            listed = answer.get("errors")
            messages = (
                [str(e.get("message")) for e in listed if isinstance(e, dict)] if isinstance(listed, list) else []
            )
            raise GitHubError(f"GitHub's GraphQL API answered: {'; '.join(messages) or 'no data'}")
        return data

    # -- the comment -------------------------------------------------------------------------

    def _wrote(self, comment: dict[str, Any]) -> bool:
        """Whether a comment that carries the marker is this tool's to replace.

        Anybody who may comment can paste the marker. A report written into their comment is
        theirs to edit afterwards, so only a comment by the identity behind the token is
        replaced; when the token cannot say who it is (a workflow token), one written by a bot.
        """
        login, kind = _author(comment)
        if self._login is None:
            try:
                answer = self.request("GET", "user")
                self._login = str(answer.get("login") or "") if isinstance(answer, dict) else ""
            except GitHubError:
                self._login = ""
        if self._login:
            return login == self._login
        return kind == "Bot"

    def upsert_comment(self, slug: str, number: int, body: str, marker: str) -> str:
        """Write ``body`` as the one comment that carries ``marker``: edited if it exists, added if not."""
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", slug):
            raise GitHubError(f"{slug!r} is not a repository as owner/name")
        existing = None
        for page in range(1, 21):
            comments = self.request("GET", f"repos/{slug}/issues/{number}/comments?per_page=100&page={page}") or []
            if not isinstance(comments, list):
                raise GitHubError("GitHub did not answer with the list of comments")
            marked = [c for c in comments if isinstance(c, dict) and marker in str(c.get("body") or "") and c.get("id")]
            existing = next((c for c in marked if self._wrote(c)), None)
            if existing is not None or len(comments) < 100:
                break
        if existing is not None:
            answer = self.request("PATCH", f"repos/{slug}/issues/comments/{existing['id']}", {"body": body})
        else:
            answer = self.request("POST", f"repos/{slug}/issues/{number}/comments", {"body": body})
        if not isinstance(answer, dict) or not answer.get("id"):
            raise GitHubError("GitHub did not confirm that the comment was written")
        return str(answer.get("html_url") or "")


class _TooSlow(Exception):
    """The answer kept coming, a little at a time, past the time allowed for all of it."""


def _author(comment: dict[str, Any]) -> tuple[str, str]:
    user = comment.get("user")
    if not isinstance(user, dict):
        return "", ""
    return str(user.get("login") or ""), str(user.get("type") or "")


def _origin(url: str) -> tuple[str, str]:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme, parts.netloc.lower()


def _message(error: urllib.error.HTTPError) -> str:
    try:
        return str(json.loads(error.read(100_000)).get("message", error.reason))[:300]
    except (ValueError, OSError, AttributeError, RecursionError, http.client.HTTPException):
        return str(error.reason)


def enricher(client: GitHub, slug: str, long_lived: Callable[[str | None], bool] | None = None) -> Any:
    """A function for ``Options.enrich``: fills in what GitHub knows about the pull requests of a report.

    ``long_lived`` says whether a branch is one that lives for ever (``Config.is_long_lived``).
    """
    is_long_lived = long_lived or Config().is_long_lived

    def enrich(report: Report, _repo: Repo) -> None:
        try:
            _enrich(client, slug, report, is_long_lived)
        except GitHubError as error:
            # the report stands without it; say why the names may look different from GitHub's
            report.notes.append(Signal("info", "not-enriched", f"Titles and authors are from the commits: {error}"))
        except (TypeError, AttributeError, KeyError, ValueError):
            message = "Titles and authors are from the commits: GitHub's answer did not have the shape expected."
            report.notes.append(Signal("info", "not-enriched", message))

    return enrich


def _enrich(client: GitHub, slug: str, report: Report, is_long_lived: Callable[[str | None], bool]) -> None:
    owner, _, name = slug.partition("/")
    known = {p.number: p for p in [*report.pull_requests, *report.promotions]}
    promoted = {p.number for p in report.promotions}
    numbers = list(known)[:_MOST_LOOKUPS]
    fields = "number title url author { login } labels(first: 10) { nodes { name } } headRefName mergeCommit { oid }"
    for start in range(0, len(numbers), _BATCH):
        batch = numbers[start : start + _BATCH]
        body = " ".join(f"p{n}: pullRequest(number: {n}) {{ {fields} }}" for n in batch)
        query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {body} }} }}"
        repository = client.graphql(query, {"owner": owner, "name": name}).get("repository") or {}
        for number in batch:
            found = repository.get(f"p{number}")
            # a number in a commit message may be another repository's (a fork, an import): what GitHub
            # says is used only when it is about the very commit that was read
            merged_as = (found.get("mergeCommit") or {}).get("oid") if isinstance(found, dict) else None
            if isinstance(found, dict) and merged_as == known[number].merge_sha:
                _apply(known[number], found)

    # a rebase merge leaves commits that name no pull request; GitHub remembers where they came from
    loose_commits = [c for c in report.direct_commits if re.fullmatch(r"[0-9a-f]{40}", c.sha)][:_MOST_LOOKUPS]
    grouped: dict[int, list[Any]] = defaultdict(list)
    details: dict[int, dict[str, Any]] = {}
    for start in range(0, len(loose_commits), _BATCH):
        commits_batch = loose_commits[start : start + _BATCH]
        body = " ".join(
            f'c{i}: object(oid: "{c.sha}") {{ ... on Commit {{ associatedPullRequests(first: 1) {{ nodes {{ {fields} merged }} }} }} }}'
            for i, c in enumerate(commits_batch)
        )
        query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {body} }} }}"
        repository = client.graphql(query, {"owner": owner, "name": name}).get("repository") or {}
        for i, commit in enumerate(commits_batch):
            nodes = ((repository.get(f"c{i}") or {}).get("associatedPullRequests") or {}).get("nodes") or []
            first = nodes[0] if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict) else {}
            # the promotion that carried a commit is not its review: develop into stage reviews nothing
            head = first.get("headRefName")
            carried = first.get("number") in promoted or is_long_lived(head if isinstance(head, str) else None)
            if first.get("merged") and isinstance(first.get("number"), int) and not carried:
                grouped[first["number"]].append(commit)
                details[first["number"]] = first
    for number, commits in grouped.items():
        for commit in commits:
            commit.pull_request = number
        if number in known:
            continue
        areas = list(dict.fromkeys(a for c in commits for a in c.areas))[:4]
        touches = list(dict.fromkeys(t for c in commits for t in c.touches))
        pull_request = PullRequest(
            number,
            commits[0].subject,
            "rebase",
            commits[0].sha,
            commits=len(commits),
            files=sum(c.files for c in commits),
            areas=areas,
            touches=touches,
        )
        pull_request.authors = list(dict.fromkeys(c.author for c in commits))
        _apply(pull_request, details[number])
        report.pull_requests.append(pull_request)
    if grouped:
        report.direct_commits = [c for c in report.direct_commits if c.pull_request is None]
        report.notes = [n for n in report.notes if n.code != "direct-commits"]
        if report.direct_commits:
            count = len(report.direct_commits)
            report.notes.append(
                Signal(
                    "check",
                    "direct-commits",
                    f"{count} commit{'s' if count != 1 else ''} reached `{report.head}` without a pull request.",
                )
            )


def _apply(pull_request: PullRequest, found: dict[str, Any]) -> None:
    def said(value: Any) -> str | None:
        return value if isinstance(value, str) and value else None

    pull_request.title = said(found.get("title")) or pull_request.title
    url = said(found.get("url"))
    if url is not None and url.startswith("https://"):
        pull_request.url = url
    author = found.get("author")
    login = said(author.get("login")) if isinstance(author, dict) else None
    if login:
        pull_request.author = login
    labels = found.get("labels")
    nodes = labels.get("nodes") if isinstance(labels, dict) else None
    named = [node.get("name") for node in nodes if isinstance(node, dict)] if isinstance(nodes, list) else []
    pull_request.labels = [name for name in named if isinstance(name, str) and name]
    pull_request.branch = pull_request.branch or said(found.get("headRefName"))
