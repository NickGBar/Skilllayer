"""Upsert one review comment using the CI host's REST API."""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit

MARKER = "<!-- skilllayer:review-comment -->"
SHA = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
_PAGE_SIZE = 100
_MAX_PAGES = 20


class CommentError(Exception):
    """Messages are suitable for CI logs. Never include a URL, body or headers."""


@dataclass(repr=False, frozen=True)
class Tokens:
    github: str
    gitlab: str

    @classmethod
    def take(cls):
        return cls(os.environ.pop("GITHUB_TOKEN", ""), os.environ.pop("SKILLLAYER_COMMENT_TOKEN", ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(request):
    # Through a proxy only over https: it then sees a host name (CONNECT) and never the token.
    proxies = {k: v for k, v in urllib.request.getproxies().items() if k == "https"}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoRedirect())
    try:
        with opener.open(request, timeout=15) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code, b"", {}


@dataclass
class _API:
    address: str
    platform: str
    token: str = field(repr=False)
    transport: Callable = field(repr=False)

    def call(self, method, path, body=None):
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        data = None if body is None else json.dumps({"body": body}).encode()
        for attempt in range(2):
            # Discard transport exceptions entirely. Their reasons can contain request headers.
            try:
                request = urllib.request.Request(self.address + path, data, headers, method=method)
                if self.platform == "github":
                    request.add_unredirected_header("Authorization", "Bearer " + self.token)
                else:
                    request.add_unredirected_header("PRIVATE-TOKEN", self.token)
                status, raw, response_headers = self.transport(request)
                if 200 <= status < 300:
                    return json.loads(raw), response_headers
                error = f"HTTP {int(status)}"
            except (ValueError, UnicodeError, RecursionError):
                error = "invalid API request or JSON response"
                break
            except Exception:
                error = "request failed or timed out"
                break
            if status == 403:
                permission = ("pull-requests: write" if self.platform == "github"
                              else "a project access token with API write access")
                error += f": requires {permission}. Forks and Dependabot get a read-only token on GitHub."
            if method != "GET" or attempt or not (status == 429 or 500 <= status < 600):
                break
        raise CommentError(error)


def _address(platform):
    if platform == "github":
        address = os.getenv("GITHUB_API_URL", "https://api.github.com")
    else:
        address = os.getenv("CI_API_V4_URL", "")
    try:
        url = urlsplit(address)
        if (url.scheme in ("https", "http") and url.hostname and url.username is None
                and not url.query and not url.fragment and not re.search(r"[\s\\\x00-\x1f]", address)):
            return address.rstrip("/")
    except ValueError:
        pass
    raise CommentError("invalid CI API address")


def _number(value):
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise CommentError("missing or invalid project or request number")
    return str(value)


def _normalized(text, platform):
    if platform == "github":
        return text
    return "\n".join(line.rstrip(" \t") for line in text.replace("\r", "").split("\n")).rstrip("\n")


def _another_page(headers, count):
    # Never follow a server-supplied URL with a credential. Advance the page number on our own API.
    if "X-Next-Page" in headers:
        return bool(headers["X-Next-Page"].strip())
    if "Link" in headers:
        return re.search(r'\brel\s*=\s*"?next\b', headers["Link"], re.I) is not None
    return count >= _PAGE_SIZE


def _older(row, oldest):
    if not (row.get("created_at") and oldest.get("created_at")):
        return row["id"] < oldest["id"]
    try:
        def creation_key(comment):
            timestamp = datetime.fromisoformat(comment["created_at"].replace("Z", "+00:00"))
            return timestamp, comment["id"]
        return creation_key(row) < creation_key(oldest)
    except (AttributeError, ValueError, TypeError):
        pass
    raise CommentError("invalid API comment timestamp")


def post(platform, body, interesting, *, token, number=None, author="github-actions[bot]",
         pr_head=None, transport=None):
    if not token:
        raise CommentError("missing comment token")
    if pr_head is not None and not SHA.fullmatch(pr_head):
        raise CommentError("invalid pull request head SHA")
    api = _API(_address(platform), platform, token, transport if transport is not None else _http)
    if platform == "github":
        repo = os.getenv("GITHUB_REPOSITORY", "")
        if (not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII)
                or any(part in (".", "..") for part in repo.split("/")) or not author):
            raise CommentError("missing or invalid repository or comment author")
        root = f"/repos/{repo}"
        request_path = f"{root}/pulls/{_number(number)}"
        collection = f"{root}/issues/{number}/comments"
        edits = f"{root}/issues/comments"
        order = ""
    else:
        project = _number(os.getenv("CI_PROJECT_ID"))
        iid = _number(os.getenv("CI_MERGE_REQUEST_IID"))
        request_path = f"/projects/{project}/merge_requests/{iid}"
        collection = edits = request_path + "/notes"
        order = "&order_by=created_at&sort=asc"
        user, _ = api.call("GET", "/user")
        if not isinstance(user, dict) or type(user.get("id")) is not int:
            raise CommentError("invalid API user")
        author = user["id"]

    oldest = None
    for page in range(1, _MAX_PAGES + 1):
        rows, headers = api.call("GET", f"{collection}?per_page={_PAGE_SIZE}&page={page}{order}")
        if not isinstance(rows, list):
            raise CommentError("invalid API comment list")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("body"), str):
                raise CommentError("invalid API comment")
            owner = row.get("user" if platform == "github" else "author")
            if not isinstance(owner, dict):
                continue  # e.g. a deleted account
            if owner.get("login" if platform == "github" else "id") != author:
                continue
            current = _normalized(row["body"], platform)
            if current.partition("\n")[0].removesuffix("\r") != MARKER:
                continue
            if type(row.get("id")) is not int or row["id"] <= 0:
                raise CommentError("invalid API comment id")
            if oldest is None or _older(row, oldest):
                oldest = row
        if not _another_page(headers, len(rows)):
            break
    else:
        if oldest is None:
            raise CommentError("comment search limit reached before ownership could be established")

    if oldest is None and not interesting:
        return "skipped quiet change"
    if oldest and _normalized(oldest["body"], platform) == _normalized(body, platform):
        return "unchanged"
    if pr_head:
        pr, _ = api.call("GET", request_path)
        head = pr.get("head") if isinstance(pr, dict) and platform == "github" else pr
        sha = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise CommentError("invalid current head in API response")
        if sha.lower() != pr_head.lower():
            return "skipped newer push"
    if oldest:
        api.call("PATCH" if platform == "github" else "PUT", f"{edits}/{oldest['id']}", body)
        return "updated"
    api.call("POST", collection, body)
    return "created"
