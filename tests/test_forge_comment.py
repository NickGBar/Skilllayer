import errno
import json
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from skilllayer import _forge_comment as forge

TOKEN = "synthetic-comment-credential"
HEAD = "f" * 40
BODY = forge.MARKER + "\nReview\n"


@pytest.fixture(params=["github", "gitlab"])
def host(monkeypatch, request):
    for key, value in {"GITHUB_API_URL": "https://gh.invalid/api/v3", "GITHUB_REPOSITORY": "team/repo",
                       "CI_API_V4_URL": "https://gl.invalid/api/v4", "CI_PROJECT_ID": "11",
                       "CI_MERGE_REQUEST_IID": "7"}.items():
        monkeypatch.setenv(key, value)
    return Host(request.param)


class Host:
    def __init__(self, platform):
        self.github = platform == "github"
        self.platform = platform
        self.pages = [[]]
        self.calls = []
        self.sha = HEAD
        self.api = "https://gh.invalid/api/v3" if self.github else "https://gl.invalid/api/v4"
        self.collection = "/repos/team/repo/issues/7/comments" if self.github else "/projects/11/merge_requests/7/notes"
        self.pr = "/repos/team/repo/pulls/7" if self.github else "/projects/11/merge_requests/7"
        self.edit = "/repos/team/repo/issues/comments" if self.github else self.collection

    def row(self, id=1, body=BODY, ours=True):
        row = {"id": id, "body": body}
        if self.github:
            row["user"] = {"login": "github-actions[bot]" if ours else "stranger"}
        else:
            row["author"] = {"id": 15 if ours else 90}
        return row

    def transport(self, req):
        assert req.full_url.startswith(self.api + "/")
        path = req.full_url[len(self.api):]
        self.calls.append((req.method, path))
        assert TOKEN not in req.full_url
        headers = {k.lower(): v for k, v in req.header_items()}
        assert headers["authorization" if self.github else "private-token"] == (
            "Bearer " + TOKEN if self.github else TOKEN)
        if req.method != "GET":
            assert json.loads(req.data) == {"body": BODY}
            obj = self.row()
        elif path == "/user":
            assert not self.github
            obj = {"id": 15}
        elif path == self.pr:
            obj = {"head": {"sha": self.sha}} if self.github else {"sha": self.sha}
        else:
            assert path.startswith(self.collection + "?per_page=100&page=")
            page = int(path.split("page=")[-1].partition("&")[0])
            obj = self.pages[page - 1]
        return 200, json.dumps(obj).encode(), {}

    def post(self, interesting=True, **kwargs):
        return forge.post(self.platform, BODY, interesting, token=TOKEN, number=7,
                          transport=kwargs.pop("transport", self.transport), **kwargs)

    @property
    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]


def test_create_and_recheck_immediately_before_write(host):
    assert host.post(pr_head=HEAD) == "created"
    assert host.calls[-2:] == [("GET", host.pr), ("POST", host.collection)]


def test_marker_and_owner_and_exact_first_line_required(host):
    host.pages = [[host.row(1, ours=False), host.row(2, "intro\n" + BODY),
                   host.row(3, forge.MARKER + " copied\n"), host.row(4, "regular note")]]
    assert host.post(False) == "skipped quiet change"
    assert host.writes == []
    assert host.post() == "created"
    assert host.writes == [("POST", host.collection)]


def test_find_on_page_three_and_update_only_oldest_even_when_quiet(host):
    host.pages = [[host.row(ours=False)] * 100, [host.row(ours=False)] * 100,
                  [host.row(12, BODY + "newer"), host.row(9, BODY + "oldest")]]
    assert host.post(False) == "updated"
    assert host.writes == [("PATCH" if host.github else "PUT", host.edit + "/9")]


def test_same_body_is_quiet(host):
    host.pages = [[host.row()]]
    assert host.post(False) == "unchanged"
    assert host.writes == []


def test_normalization_is_gitlab_only(host):
    host.pages = [[host.row(body=BODY.replace("Review\n", "Review  \r\n"))]]
    assert host.post() == ("updated" if host.github else "unchanged")
    assert bool(host.writes) == host.github


@pytest.mark.parametrize("existing", [True, False])
def test_stale_run_skips_create_and_edit(host, existing):
    host.sha = "e" * 40
    if existing:
        host.pages = [[host.row(body=BODY + "old")]]
    assert host.post(pr_head=HEAD) == "skipped newer push"
    assert host.writes == []


def test_cannot_create_at_pagination_limit(host):
    host.pages = [[host.row(ours=False)] * 100] * 20
    with pytest.raises(forge.CommentError, match="search limit"):
        host.post()
    assert not host.writes
    assert host.calls[-1][1].endswith("page=20" if host.github else "page=20&order_by=created_at&sort=asc")


@pytest.mark.parametrize("status,attempts", [(401, 1), (403, 1), (404, 1), (422, 1), (429, 2), (500, 2)])
def test_errors_report_status_without_echoing_host_or_credential(host, status, attempts):
    calls = []

    def error(req):
        calls.append(req.method)
        return status, TOKEN.encode(), {}

    with pytest.raises(forge.CommentError, match=str(status)) as caught:
        host.post(transport=error)
    assert calls == ["GET"] * attempts
    assert TOKEN not in repr(caught.value)
    if status == 403:
        message = str(caught.value)
        assert ("pull-requests: write" if host.github else "API write access") in message
        assert "Forks and Dependabot" in message


@pytest.mark.parametrize("status", [429, 503])
def test_transient_read_retried_once_then_succeeds(host, status):
    count = 0

    def retry(req):
        nonlocal count
        count += 1
        return (status, b"", {}) if count == 1 else host.transport(req)

    assert host.post(transport=retry) == "created"


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("status", [429, 500])
def test_write_is_never_retried(host, existing, status):
    if existing:
        host.pages = [[host.row(body=BODY + "old")]]

    def error(req):
        response = host.transport(req)
        return response if req.method == "GET" else (status, TOKEN.encode(), {})

    with pytest.raises(forge.CommentError):
        host.post(transport=error)
    assert len(host.writes) == 1


@pytest.mark.parametrize("failure", ["timeout", "json", "shape", "redirect"])
def test_transport_errors_do_not_escape_in_repr_tracebacks_or_context(host, failure):
    def broken(req):
        if failure == "timeout":
            raise TimeoutError(TOKEN)
        if failure == "shape":
            return 200, json.dumps(TOKEN), {}
        return (200 if failure == "json" else 302), TOKEN.encode(), {}

    with pytest.raises(forge.CommentError) as caught:
        host.post(transport=broken)
    assert TOKEN not in "".join(traceback.format_exception(caught.value))
    assert TOKEN not in repr(caught.value)
    assert caught.value.__context__ is None
    assert TOKEN not in repr(forge._API(host.api, host.platform, TOKEN, broken))


def test_custom_github_login(host):
    if host.github:
        host.pages = [[host.row(ours=False)]]
        assert host.post(author="stranger") == "unchanged"
    else:
        host.pages = [[host.row()]]
        assert host.post(author="ignored") == "unchanged"
        assert host.calls[0] == ("GET", "/user")


@pytest.mark.parametrize("address", ["file:///tmp/notes", "https://user@host", "https://host?q=x",
                                      "https://host#bad", "https://host\n.invalid"])
def test_reject_bad_api_address_before_transport(host, monkeypatch, address):
    monkeypatch.setenv("GITHUB_API_URL" if host.github else "CI_API_V4_URL", address)
    with pytest.raises(forge.CommentError):
        host.post()
    assert host.calls == []


def test_local_http_redirect_never_reaches_second_origin(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/redirected")
            self.end_headers()

        def log_message(self, *args):
            pass

    try:
        server = HTTPServer(("127.0.0.1", 0), Handler)
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            pytest.skip("sandbox does not allow a loopback listener")
        raise
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("GITHUB_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("GITHUB_REPOSITORY", "team/repo")
    try:
        with pytest.raises(forge.CommentError, match="302"):
            forge.post("github", BODY, True, token=TOKEN, number=2)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert requests == [("/repos/team/repo/issues/2/comments?per_page=100&page=1", "Bearer " + TOKEN)]


def test_oldest_by_creation_time_including_imported_notes(host):
    oldest = dict(host.row(50, BODY + "old"), created_at="2026-10-03T12:30:00Z")
    later = dict(host.row(10, BODY + "later"), created_at="2026-10-03T14:00:00+01:00")
    host.pages = [[later, oldest]]
    assert host.post() == "updated"
    assert host.writes[0][1] == host.edit + "/50"


@pytest.mark.parametrize("sha", ["", "f00", "not-a-sha", forge.MARKER])
def test_invalid_expected_head_never_contacts_api(host, sha):
    with pytest.raises(forge.CommentError, match="head SHA"):
        host.post(pr_head=sha)
    assert not host.calls


def test_missing_current_head_fails_closed(host):
    host.sha = None
    with pytest.raises(forge.CommentError, match="current head"):
        host.post(pr_head=HEAD)
    assert host.writes == []


def test_follow_short_pages_without_trusting_link_destination(host):
    host.pages = [[host.row(ours=False)], [], [host.row(3, BODY + "old")]]
    def paged(req):
        status, raw, headers = host.transport(req)
        if "page=" in req.full_url and "page=3" not in req.full_url:
            headers = ({"Link": '<https://elsewhere.invalid/never>; rel="next"'} if host.github
                       else {"X-Next-Page": "2"})
        return status, raw, headers

    assert host.post(transport=paged) == "updated"
    assert host.writes[0][1] == host.edit + "/3"


def test_crlf_marker_identifies_owned_note_on_both_hosts(host):
    host.pages = [[host.row(body=BODY.replace("\n", "\r\n"))]]
    assert host.post() == ("updated" if host.github else "unchanged")
    assert host.writes == ([("PATCH", host.edit + "/1")] if host.github else [])


def test_default_http_uses_timeout_and_refuses_redirects_without_opening_a_socket(monkeypatch):
    from io import BytesIO
    from urllib.request import Request

    class Response(BytesIO):
        status = 200
        headers = {}

    class Opener:
        def open(self, request, *, timeout):
            assert timeout == 15
            return Response(b"[]")

    def build(*handlers):
        redirect = next(h for h in handlers if isinstance(h, forge._NoRedirect))
        assert redirect.redirect_request(None, None, 307, "", {}, "https://other.invalid") is None
        return Opener()

    monkeypatch.setattr(forge.urllib.request, "build_opener", build)
    assert forge._http(Request("https://ci.invalid/notes")) == (200, b"[]", {})


def test_https_proxy_sees_the_host_and_not_the_token(monkeypatch):
    seen = []

    class Proxy(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            seen.append((self.path, str(self.headers)))
            self.send_error(502)

        def log_message(self, *args):
            pass

    try:
        server = HTTPServer(("127.0.0.1", 0), Proxy)
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            pytest.skip("sandbox does not allow a loopback listener")
        raise
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for name in ("no_proxy", "NO_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("https_proxy", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.forge.invalid")
    monkeypatch.setenv("GITHUB_REPOSITORY", "team/repo")
    try:
        with pytest.raises(forge.CommentError):
            forge.post("github", BODY, True, token=TOKEN, number=2)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert seen and seen[0][0] == "api.forge.invalid:443"
    assert TOKEN not in str(seen) and "Authorization" not in str(seen)
