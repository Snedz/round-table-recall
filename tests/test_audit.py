import csv
import hashlib
import json
import socket
import subprocess
import sys
from argparse import Namespace
from io import StringIO
from pathlib import Path

import pytest
import requests

import rtr.audit as audit_module
import rtr.cli as cli_module
from rtr.audit import (
    audit,
    audit_summary,
    check_url,
    domain_ledger,
    extract_citations,
    ledger_csv,
    render_audit_page,
)
from rtr.trust import AuditFlag, audit_distrusted
from rtr.web import render_static


class _Response:
    def __init__(self, status_code, url, headers=None, content=b""):
        self.status_code = status_code
        self.url = url
        self.headers = headers or {}
        self.content = content
        self.encoding = "utf-8"

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def iter_content(self, chunk_size):
        yield self.content


class _Session:
    def __init__(self, get):
        self._get = get
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def get(self, url, **kwargs):
        kwargs["headers"] = {**self.headers, **kwargs.get("headers", {})}
        return self._get(url, **kwargs)


def _patch_session(monkeypatch, get):
    monkeypatch.setattr(audit_module.requests, "Session", lambda: _Session(get))


class _StreamingResponse:
    def __init__(self, url, body):
        self.status_code = 200
        self.url = url
        self.headers = {"Content-Type": "text/plain; charset=utf-8"}
        self.body = body

    @property
    def content(self):
        raise AssertionError("response.content must not be accessed")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def iter_content(self, chunk_size):
        assert chunk_size == 64 * 1024
        yield self.body


def test_extracts_markdown_and_bare_urls_with_clean_claims_and_quotes():
    text = """- **A source claim** [report](https://www.example.com/report) https://bare.example/path, and [duplicate](https://www.example.com/report)
| **Table claim** | [table](https://table.example/ref) | `code` | “This quoted statement has at least twenty characters.” |
![image](https://image.example/pic.png)
```python
https://code.example/inside
```
"""
    citations = extract_citations(text, "notes.md")

    assert [(citation.line, citation.url) for citation in citations] == [
        (1, "https://www.example.com/report"),
        (1, "https://bare.example/path"),
        (2, "https://table.example/ref"),
    ]
    assert citations[0].file == "notes.md"
    assert citations[0].domain == "example.com"
    assert citations[0].claim.startswith("A source claim report")
    assert citations[2].claim.startswith("Table claim table code")
    assert citations[2].quote == "This quoted statement has at least twenty characters."


def test_extracts_autolinks_without_angle_brackets_and_deduplicates():
    citations = extract_citations(
        "<https://example.com/reference> <https://example.com/reference>\n"
        "<https://example.com/reference>",
        "autolinks.md",
    )

    assert [(citation.line, citation.url) for citation in citations] == [
        (1, "https://example.com/reference"),
        (2, "https://example.com/reference"),
    ]


def test_github_api_target_maps_rest_paths_and_ignores_queries_and_fragments():
    cases = [
        (
            "https://github.com/acme/widget",
            "https://api.github.com/repos/acme/widget",
        ),
        (
            "https://github.com/acme/widget/?tab=readme#top",
            "https://api.github.com/repos/acme/widget",
        ),
        (
            "https://github.com/acme/widget/pull/42/files?diff=split#top",
            "https://api.github.com/repos/acme/widget/pulls/42",
        ),
        (
            "https://github.com/acme/widget/issues/13",
            "https://api.github.com/repos/acme/widget/issues/13",
        ),
        (
            "https://github.com/acme/widget/commit/abcdef",
            "https://api.github.com/repos/acme/widget/commits/abcdef",
        ),
        (
            "https://github.com/acme/widget/blob/feature/docs/guide%20page.md?plain=1#top",
            "https://api.github.com/repos/acme/widget/contents/docs/guide%20page.md?ref=feature",
        ),
        (
            "https://github.com/acme/widget/tree/main",
            "https://api.github.com/repos/acme/widget/git/trees/main",
        ),
        (
            "https://github.com/acme/widget/tree/main/src/index.py",
            "https://api.github.com/repos/acme/widget/contents/src/index.py?ref=main",
        ),
        (
            "https://github.com/acme/widget/actions/runs/991",
            "https://api.github.com/repos/acme/widget/actions/runs/991",
        ),
        (
            "https://github.com/acme/widget/actions/runs/991/attempts/1",
            "https://api.github.com/repos/acme/widget",
        ),
        (
            "https://github.com/acme/widget/commits/feature?after=abc",
            "https://api.github.com/repos/acme/widget/commits?sha=feature&per_page=1",
        ),
        (
            "https://github.com/acme/widget/commits/feature/branch",
            "https://api.github.com/repos/acme/widget/commits?sha=feature&per_page=1",
        ),
        (
            "https://github.com/acme/widget/releases/tag/v1",
            "https://api.github.com/repos/acme/widget",
        ),
    ]

    for url, expected in cases:
        assert audit_module.github_api_target(url) == expected
    assert audit_module.github_api_target("https://github.com/acme") is None
    assert audit_module.github_api_target("https://gitlab.com/acme/widget") is None

    branch_url = "https://github.com/acme/widget/blob/feature/x/src/app.py"
    candidates = [
        "https://api.github.com/repos/acme/widget/contents/x/src/app.py?ref=feature",
        "https://api.github.com/repos/acme/widget/contents/src/app.py?ref=feature%2Fx",
        "https://api.github.com/repos/acme/widget/contents/app.py?ref=feature%2Fx%2Fsrc",
    ]
    assert audit_module.github_api_targets(branch_url) == candidates
    assert audit_module.github_api_target(branch_url) == candidates[0]


def test_github_api_fetch_tries_slash_ref_candidates_until_not_404(tmp_path, monkeypatch):
    url = "https://github.com/acme/widget/blob/feature/x/src/app.py"
    source = tmp_path / "branch.md"
    source.write_text(f"[file]({url})", encoding="utf-8")
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(audit_module, "_public_http_url", lambda _target: True)
    statuses = iter([404, 200])
    requested = []

    def get(target, **_kwargs):
        requested.append(target)
        return _Response(next(statuses), target)

    monkeypatch.setattr(audit_module.requests, "get", get)

    rows = audit([source])

    assert rows[0]["status"] == "ok"
    assert rows[0]["quote_found"] is None
    assert requested == [
        "https://api.github.com/repos/acme/widget/contents/x/src/app.py?ref=feature",
        "https://api.github.com/repos/acme/widget/contents/src/app.py?ref=feature%2Fx",
    ]


def test_github_file_api_fetch_requests_raw_content_and_closes_response(monkeypatch):
    response_state = {"closed": False}
    request_headers = []

    class Response:
        status_code = 200
        url = "https://api.github.com/repos/acme/widget/contents/src/large.bin?ref=main"

        @property
        def content(self):
            raise AssertionError("file contents must not be read")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            response_state["closed"] = True

    def get(_target, **kwargs):
        request_headers.append(kwargs["headers"])
        return Response()

    monkeypatch.setattr(audit_module, "_public_http_url", lambda _target: True)
    monkeypatch.setattr(audit_module.requests, "get", get)

    result = audit_module._fetch_github(
        "https://github.com/acme/widget/blob/main/src/large.bin",
        "test-token",
    )

    assert result == (
        200,
        "https://github.com/acme/widget/blob/main/src/large.bin",
        "",
    )
    assert request_headers[0]["Accept"] == "application/vnd.github.raw+json"
    assert response_state["closed"]


def test_non_repo_github_pages_use_web_fetch_with_token(tmp_path, monkeypatch):
    reserved_paths = [
        "topics", "orgs", "users", "sponsors", "marketplace", "features", "collections",
        "settings", "search", "explore", "apps", "enterprise", "pricing", "about", "login",
        "trending", "notifications", "new", "organizations", "customer-stories", "security",
        "site", "readme", "codespaces", "team",
    ]
    for path in reserved_paths:
        url = f"https://github.com/{path}/example"
        assert audit_module.github_api_targets(url) == []
        assert audit_module.github_api_target(url) is None

    urls = [
        "https://github.com/topics/python",
        "https://github.com/orgs/x/repositories",
    ]
    source = tmp_path / "github-pages.md"
    source.write_text(
        "\n".join(f"[page]({url})" for url in urls),
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    web_requests = []

    def fetch_default(url):
        web_requests.append(url)
        return 200, url, "web response"

    def fetch_github(*_args):
        raise AssertionError("non-repository GitHub pages must use the web fetcher")

    monkeypatch.setattr(audit_module, "_fetch_default", fetch_default)
    monkeypatch.setattr(audit_module, "_fetch_github", fetch_github)

    rows = audit([source])

    assert [row["status"] for row in rows] == ["ok", "ok"]
    assert web_requests == urls


def test_angle_bracket_markdown_images_are_not_citations():
    citations = extract_citations(
        "![Logo](<https://example.org/logo.png>)\n"
        "[text](<https://example.org/text>)",
        "angle-links.md",
    )

    assert [citation.url for citation in citations] == ["https://example.org/text"]


def test_link_and_bare_urls_preserve_balanced_parentheses():
    citations = extract_citations(
        "[Handicap](https://en.wikipedia.org/wiki/Handicap_(golf))\n"
        "See https://example.test/path_(golf). and https://example.test/unbalanced).",
        "parentheses.md",
    )

    assert [(citation.line, citation.url) for citation in citations] == [
        (1, "https://en.wikipedia.org/wiki/Handicap_(golf)"),
        (2, "https://example.test/path_(golf)"),
        (2, "https://example.test/unbalanced"),
    ]


def test_bare_url_repeats_punctuation_and_unmatched_parenthesis_stripping():
    citations = extract_citations(
        "(https://example.org/article.)\n"
        "https://example.org/path_(golf).",
        "trailing-punctuation.md",
    )

    assert [citation.url for citation in citations] == [
        "https://example.org/article",
        "https://example.org/path_(golf)",
    ]


def test_bare_url_strips_trailing_backtick():
    citations = extract_citations(
        "`https://snedz.github.io/bondgate/demo/`",
        "inline-code.md",
    )

    assert [citation.url for citation in citations] == [
        "https://snedz.github.io/bondgate/demo/",
    ]


def test_readme_documents_private_github_links_as_an_upper_bound():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")

    assert "Without `GITHUB_TOKEN`, GitHub returns 404—not 401/403—for private repositories," in readme
    assert "the `github.com` dead rate is an upper bound." in readme
    assert "When `GITHUB_TOKEN` is set," in readme
    assert "GitHub links use the REST API." in readme


def test_maps_http_statuses_and_network_failures():
    cases = [
        (200, "ok"),
        (301, "ok"),
        (404, "dead"),
        (410, "dead"),
        (401, "blocked"),
        (403, "blocked"),
        (429, "blocked"),
        (451, "blocked"),
        (500, "error"),
        (None, "unreachable"),
    ]
    for code, expected in cases:
        check = check_url("https://status.example", lambda _url, code=code: (
            code, "https://redirected.example/final", "body",
        ))
        assert check.status == expected
        assert check.http_status == code
        assert check.final_url == "https://redirected.example/final"
        assert check.quote_found is None

    unreachable = check_url(
        "https://timeout.example",
        lambda _url: (_ for _ in ()).throw(requests.Timeout()),
    )
    assert unreachable.status == "unreachable"
    assert unreachable.http_status is None
    assert unreachable.final_url is None


def test_github_api_dispatch_requires_a_token_and_github_repository_target(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls = []
    source = tmp_path / "dispatch.md"
    source.write_text(
        "[repo](https://github.com/acme/widget)\n[other](https://example.test/page)",
        encoding="utf-8",
    )

    def fetch_default(url):
        calls.append(url)
        return 200, url, "web response"

    github_calls = []

    def fetch_github(url, token):
        github_calls.append(url)
        if not token:
            raise AssertionError("GitHub API must receive the configured token")
        return 200, url, ""

    monkeypatch.setattr(audit_module, "_fetch_default", fetch_default)
    monkeypatch.setattr(audit_module, "_fetch_github", fetch_github)
    rows = audit([source])
    assert [row["status"] for row in rows] == ["ok", "ok"]
    assert calls == [
        "https://github.com/acme/widget",
        "https://example.test/page",
    ]

    monkeypatch.setenv("GITHUB_TOKEN", "test-token-not-for-output")
    calls.clear()
    github_calls.clear()
    rows = audit([source])
    assert [row["status"] for row in rows] == ["ok", "ok"]
    assert calls == ["https://example.test/page"]
    assert github_calls == ["https://github.com/acme/widget"]


def test_github_api_fetch_checks_public_address_before_request(monkeypatch):
    checked = []

    def reject_request(_target, **_kwargs):
        raise AssertionError("request must not be made to a rejected API host")

    monkeypatch.setattr(
        audit_module,
        "_public_http_url",
        lambda target: checked.append(target) or False,
    )
    monkeypatch.setattr(audit_module.requests, "get", reject_request)

    result = audit_module._fetch_github("https://github.com/acme/widget", "test-token")

    assert result == (None, None, "")
    assert checked == ["https://api.github.com/repos/acme/widget"]


def test_github_api_dispatch_uses_token_without_persisting_it(tmp_path, monkeypatch):
    token = "test-token-not-for-output"
    url = "https://github.com/acme/private/issues/7"
    source = tmp_path / "private.md"
    source.write_text(
        f'[quote]({url}) says “This quoted statement should not be checked through the API.”',
        encoding="utf-8",
    )
    output = tmp_path / "audit.jsonl"
    cache = tmp_path / "cache.jsonl"
    requests_made = []
    guarded_urls = []
    write_text = Path.write_text

    def reject_token_file_write(path, text, *args, **kwargs):
        if token in str(text):
            raise AssertionError("token would be written to a file")
        return write_text(path, text, *args, **kwargs)

    def get(target, **kwargs):
        requests_made.append((target, kwargs))
        return _Response(200, target)

    monkeypatch.setenv("GITHUB_TOKEN", token)
    monkeypatch.setattr(Path, "write_text", reject_token_file_write)
    monkeypatch.setattr(
        audit_module,
        "_public_http_url",
        lambda target: guarded_urls.append(target) or True,
    )
    monkeypatch.setattr(audit_module.requests, "get", get)

    cli_module.cmd_audit(Namespace(
        files=[str(source)], out=str(output), cache=str(cache), offline=False,
    ))

    row = json.loads(output.read_text(encoding="utf-8").splitlines()[0])
    target, request = requests_made[0]
    headers = request["headers"]
    if headers.get("Authorization") != f"Bearer {token}":
        raise AssertionError("GitHub API Authorization header missing or incorrect")
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert request["timeout"] == 15
    assert target == "https://api.github.com/repos/acme/private/issues/7"
    assert guarded_urls == [target]
    assert row["status"] == "ok"
    assert row["quote_found"] is None
    cached = json.loads(cache.read_text(encoding="utf-8").splitlines()[0])
    assert cached["via"] == "github-api"
    if token in output.read_text(encoding="utf-8") or token in cache.read_text(encoding="utf-8"):
        raise AssertionError("token leaked into audit JSONL or cache")


def test_cached_github_web_404_is_rechecked_online_but_reused_offline(tmp_path, monkeypatch):
    url = "https://github.com/acme/private"
    source = tmp_path / "private.md"
    source.write_text(f"[private repository]({url})", encoding="utf-8")
    cache = tmp_path / "cache.jsonl"
    web_404 = audit(
        [source],
        fetch=lambda requested: (404, requested, ""),
        cache=cache,
        checked_at="2026-01-02T03:04:05Z",
    )
    assert web_404[0]["status"] == "dead"
    assert "via" not in json.loads(cache.read_text(encoding="utf-8").splitlines()[0])

    token = "test-token-not-for-output"
    requests_made = []
    monkeypatch.setenv("GITHUB_TOKEN", token)
    monkeypatch.setattr(audit_module, "_public_http_url", lambda _target: True)

    def get(target, **kwargs):
        requests_made.append((target, kwargs))
        return _Response(200, target)

    monkeypatch.setattr(audit_module.requests, "get", get)
    offline = audit([source], cache=cache, offline=True)
    assert offline[0]["status"] == "dead"
    assert requests_made == []

    online = audit([source], cache=cache)
    assert online[0]["status"] == "ok"
    assert len(requests_made) == 1
    cached = json.loads(cache.read_text(encoding="utf-8").splitlines()[0])
    assert cached["via"] == "github-api"


@pytest.mark.parametrize(
    ("initial_status", "expected_status"),
    [(401, "blocked"), (403, "blocked"), (404, "dead")],
)
def test_cached_github_api_failure_is_rechecked_after_token_change(
    tmp_path, monkeypatch, initial_status, expected_status,
):
    url = "https://github.com/acme/private/issues/7"
    source = tmp_path / "private-issue.md"
    source.write_text(f"[private issue]({url})", encoding="utf-8")
    cache = tmp_path / "cache.jsonl"
    statuses = iter([initial_status, 200])
    requests_made = []
    monkeypatch.setattr(audit_module, "_public_http_url", lambda _target: True)

    def get(target, **kwargs):
        requests_made.append((target, kwargs["headers"]["Authorization"]))
        return _Response(next(statuses), target)

    monkeypatch.setattr(audit_module.requests, "get", get)
    monkeypatch.setenv("GITHUB_TOKEN", "first-test-token")
    first = audit([source], cache=cache)
    cached = json.loads(cache.read_text(encoding="utf-8").splitlines()[0])
    assert first[0]["status"] == expected_status
    assert cached["via"] == "github-api"
    assert cached["http_status"] == initial_status

    monkeypatch.setenv("GITHUB_TOKEN", "second-test-token")
    second = audit([source], cache=cache)

    assert second[0]["status"] == "ok"
    assert requests_made == [
        ("https://api.github.com/repos/acme/private/issues/7", "Bearer first-test-token"),
        ("https://api.github.com/repos/acme/private/issues/7", "Bearer second-test-token"),
    ]


def test_cached_github_api_success_is_reused_after_token_change(tmp_path, monkeypatch):
    url = "https://github.com/acme/private/issues/7"
    source = tmp_path / "private-issue.md"
    source.write_text(f"[private issue]({url})", encoding="utf-8")
    cache = tmp_path / "cache.jsonl"
    requests_made = []
    monkeypatch.setattr(audit_module, "_public_http_url", lambda _target: True)

    def get(target, **_kwargs):
        requests_made.append(target)
        return _Response(200, target)

    monkeypatch.setattr(audit_module.requests, "get", get)
    monkeypatch.setenv("GITHUB_TOKEN", "first-test-token")
    first = audit([source], cache=cache)
    assert first[0]["status"] == "ok"

    monkeypatch.setenv("GITHUB_TOKEN", "second-test-token")
    second = audit([source], cache=cache)

    assert second[0]["status"] == "ok"
    assert len(requests_made) == 1


def test_malformed_url_is_kept_and_not_fetched(tmp_path):
    url = "http://[::1"
    source = tmp_path / "malformed.md"
    source.write_text(f"Malformed source: {url}", encoding="utf-8")
    calls = []

    def fetch(requested_url):
        calls.append(requested_url)
        return 200, requested_url, "body"

    citations = extract_citations(source.read_text(encoding="utf-8"), str(source))
    check = check_url(url, fetch=fetch)
    rows = audit([source], fetch=fetch)

    assert len(citations) == 1
    assert citations[0].domain == "(invalid)"
    assert check.status == "error"
    assert rows[0]["domain"] == "(invalid)"
    assert rows[0]["status"] == "error"
    assert calls == []


def test_default_fetch_rejects_private_addresses_and_redirect_targets(monkeypatch):
    def address_info(address, port):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))]

    requests_made = []

    def getaddrinfo(host, port, type):
        if host == "private.example":
            return address_info("127.0.0.1", port)
        return address_info("93.184.216.34", port)

    def get(url, **kwargs):
        requests_made.append((url, kwargs))
        return _Response(302, url, {"Location": "http://private.example/secret"})

    monkeypatch.setattr(audit_module.socket, "getaddrinfo", getaddrinfo)
    _patch_session(monkeypatch, get)

    assert audit_module._fetch_default("http://private.example/") == (None, None, "")
    assert requests_made == []

    assert audit_module._fetch_default("https://public.example/start") == (None, None, "")
    assert [url for url, _kwargs in requests_made] == ["https://public.example/start"]
    assert requests_made[0][1]["allow_redirects"] is False

    requests_made.clear()
    monkeypatch.setattr(
        audit_module.socket,
        "getaddrinfo",
        lambda _host, port, type: address_info("93.184.216.34", port),
    )
    _patch_session(
        monkeypatch,
        lambda url, **_kwargs: (
            requests_made.append(url)
            or _Response(302, url, {"Location": f"/hop{len(requests_made)}"})
        ),
    )
    assert audit_module._fetch_default("https://public.example/start")[0] == 302
    assert len(requests_made) == audit_module.MAX_REDIRECTS + 1


def test_default_fetch_redirect_limit_is_an_error(monkeypatch):
    requests_made = []
    monkeypatch.setattr(
        audit_module.socket,
        "getaddrinfo",
        lambda _host, port, type: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))
        ],
    )
    _patch_session(
        monkeypatch,
        lambda url, **_kwargs: (
            requests_made.append(url)
            or _Response(302, url, {"Location": f"/hop{len(requests_made)}"})
        ),
    )

    check = check_url("https://public.example/start")

    assert check.status == "error"
    assert check.http_status == 302
    assert check.final_url is None
    assert len(requests_made) == audit_module.MAX_REDIRECTS + 1


def test_default_fetch_reuses_a_session_and_its_cookies_across_redirects(monkeypatch):
    url = "https://cookies.example/start"
    sessions_created = []
    calls = []

    class StubSession:
        def __init__(self):
            self.headers = {}
            self.cookies = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, requested_url, **kwargs):
            calls.append((self, requested_url, kwargs))
            assert self.headers["User-Agent"] == audit_module.USER_AGENT
            assert kwargs["allow_redirects"] is False
            if len(calls) == 1:
                response = _Response(
                    302,
                    requested_url,
                    {"Location": "/final", "Set-Cookie": "session=abc; Path=/"},
                )
                self.cookies["session"] = response.headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
                return response
            assert self.cookies["session"] == "abc"
            return _Response(200, requested_url, {}, b"ok")

    monkeypatch.setattr(
        audit_module.requests,
        "Session",
        lambda: sessions_created.append(StubSession()) or sessions_created[-1],
    )
    monkeypatch.setattr(
        audit_module.socket,
        "getaddrinfo",
        lambda _host, port, type: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))
        ],
    )

    result = audit_module._fetch_default(url)

    assert result == (200, "https://cookies.example/final", "ok")
    assert sessions_created == [calls[0][0]]
    assert len(calls) == 2
    assert calls[0][0] is calls[1][0]


def test_default_fetch_decodes_unknown_charset_and_utf8_quotes(monkeypatch, tmp_path):
    def public_addresses(_host, port, type):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]

    monkeypatch.setattr(audit_module.socket, "getaddrinfo", public_addresses)
    responses = {
        "https://charset.example/unknown": _Response(
            200,
            "https://charset.example/unknown",
            {"Content-Type": "text/html; charset=not-a-real-codec"},
            "<p>André’s source is available for review.</p>".encode("utf-8"),
        ),
        "https://charset.example/no-header": _Response(
            200,
            "https://charset.example/no-header",
            {"Content-Type": "text/html"},
            "<p>L’été confirme la validité complète du dossier pour demain.</p>".encode("utf-8"),
        ),
        "https://charset.example/large": _Response(
            200,
            "https://charset.example/large",
            {},
            b"a" * (audit_module.MAX_BODY_BYTES + 1),
        ),
    }
    _patch_session(monkeypatch, lambda url, **_kwargs: responses[url])

    unknown_charset = audit_module._fetch_default("https://charset.example/unknown")
    assert "André’s source" in unknown_charset[2]

    source = tmp_path / "unicode.md"
    source.write_text(
        '[quote](https://charset.example/no-header) “L’été confirme la validité complète du dossier pour demain.”',
        encoding="utf-8",
    )
    rows = audit([source])
    assert rows[0]["quote_found"] is True

    large_response = audit_module._fetch_default("https://charset.example/large")
    assert len(large_response[2].encode("utf-8")) == audit_module.MAX_BODY_BYTES


def test_default_fetch_streams_only_the_body_limit(monkeypatch):
    url = "https://streaming.example/"
    response = _StreamingResponse(url, b"a" * (3 * 1024 * 1024))

    monkeypatch.setattr(
        audit_module.socket,
        "getaddrinfo",
        lambda _host, port, type: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))
        ],
    )
    _patch_session(monkeypatch, lambda _url, **_kwargs: response)

    status, final_url, text = audit_module._fetch_default(url)

    assert status == 200
    assert final_url == url
    assert len(text.encode("utf-8")) == audit_module.MAX_BODY_BYTES


def test_quote_check_strips_html_unescapes_entities_and_handles_missing_text(tmp_path):
    source = tmp_path / "quotes.md"
    source.write_text(
        '[present](https://quotes.example) says “The archive & record clearly documents the final result.”\n'
        '[missing](https://quotes.example) says "A different statement is absent from the page."',
        encoding="utf-8",
    )

    rows = audit(
        [source],
        fetch=lambda _url: (
            200,
            "https://quotes.example",
            "<p>The archive &amp; record clearly documents the final result.</p>",
        ),
    )

    assert [row["quote_found"] for row in rows] == [True, False]
    assert [row["status"] for row in rows] == ["ok", "ok"]


def test_cache_reuses_one_fetch_and_offline_marks_uncached_urls_unchecked(tmp_path):
    source = tmp_path / "cached.md"
    source.write_text(
        "[first](https://cache.example/page)\n[second](https://cache.example/page)",
        encoding="utf-8",
    )
    cache = tmp_path / "checks.jsonl"
    calls = []

    def fetch(url):
        calls.append(url)
        return 200, url, "<p>The source says &amp; provides useful evidence.</p>"

    first = audit([source], fetch=fetch, cache=cache, checked_at="2026-01-02T03:04:05Z")
    second = audit(
        [source],
        fetch=lambda _url: (_ for _ in ()).throw(AssertionError("cache miss")),
        cache=cache,
    )
    assert calls == ["https://cache.example/page"]
    assert first == second

    cached = json.loads(cache.read_text(encoding="utf-8").splitlines()[0])
    assert set(cached) == {
        "url", "status", "http_status", "final_url", "text_sha256", "checked_at",
    }
    assert cached["checked_at"] == "2026-01-02T03:04:05Z"
    normalized = "the source says & provides useful evidence."
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    sidecar = Path(f"{cache}.texts") / f"{digest}.txt"
    assert sidecar.read_text(encoding="utf-8") == normalized

    uncached = tmp_path / "uncached.md"
    uncached.write_text("[offline](https://offline.example)", encoding="utf-8")
    offline = audit(
        [uncached],
        fetch=lambda _url: (_ for _ in ()).throw(AssertionError("offline fetch")),
        cache=cache,
        offline=True,
    )
    assert offline[0]["status"] == "unchecked"
    assert offline[0]["http_status"] is None


def test_invalid_cache_digest_is_treated_as_uncached(tmp_path):
    source = tmp_path / "source.md"
    source.write_text("[cached](https://cache-invalid.example)", encoding="utf-8")
    cache = tmp_path / "checks.jsonl"
    url = "https://cache-invalid.example"
    cache.write_text(
        json.dumps({
            "url": url,
            "status": "ok",
            "http_status": 200,
            "final_url": url,
            "text_sha256": "../outside",
            "checked_at": "2026-01-02T03:04:05Z",
        }) + "\n",
        encoding="utf-8",
    )
    calls = []

    def fetch(requested_url):
        calls.append(requested_url)
        return 404, requested_url, ""

    rows = audit([source], fetch=fetch, cache=cache)

    assert calls == [url]
    assert rows[0]["status"] == "dead"


def test_audit_commands_reject_output_paths_that_overwrite_inputs(tmp_path):
    source = tmp_path / "source.md"
    original_source = "[claim](https://example.test)"
    source.write_text(original_source, encoding="utf-8")

    with pytest.raises(ValueError, match="^--out must not overwrite an input file$"):
        cli_module.cmd_audit(Namespace(
            files=[str(source)], out=str(source), cache=None, offline=True,
        ))
    assert source.read_text(encoding="utf-8") == original_source

    cache = tmp_path / "cache.jsonl"
    cache.write_text("cache sentinel", encoding="utf-8")
    with pytest.raises(ValueError, match="^--out must not overwrite an input file$"):
        cli_module.cmd_audit(Namespace(
            files=[str(source)], out=str(cache), cache=str(cache), offline=True,
        ))
    assert cache.read_text(encoding="utf-8") == "cache sentinel"

    cache_texts = Path(f"{cache}.texts")
    cache_texts.mkdir()
    (cache_texts / "sentinel").write_text("sidecar sentinel", encoding="utf-8")
    with pytest.raises(ValueError, match="^--out must not overwrite an input file$"):
        cli_module.cmd_audit(Namespace(
            files=[str(source)], out=str(cache_texts), cache=str(cache), offline=True,
        ))
    assert (cache_texts / "sentinel").read_text(encoding="utf-8") == "sidecar sentinel"

    ledger_input = tmp_path / "ledger.json"
    original_ledger = json.dumps({
        "domain": "example.test", "status": "ok", "quote_found": None,
    }) + "\n"
    ledger_input.write_text(original_ledger, encoding="utf-8")
    with pytest.raises(ValueError, match="^--out must not overwrite an input file$"):
        cli_module.cmd_audit_ledger(Namespace(
            file=str(ledger_input), out=str(ledger_input), min_n=1,
        ))
    assert ledger_input.read_text(encoding="utf-8") == original_ledger


def test_domain_ledger_counts_all_rows_and_uses_resolved_wilson_denominator():
    rows = (
        [{"domain": "example.com", "status": "ok", "quote_found": True} for _ in range(8)]
        + [{"domain": "example.com", "status": "dead", "quote_found": None} for _ in range(2)]
        + [{"domain": "blocked.example", "status": "blocked", "quote_found": None} for _ in range(3)]
        + [{"domain": "tiny.example", "status": "ok", "quote_found": None}]
    )

    all_rows = domain_ledger(rows, min_n=0)
    example = next(row for row in all_rows if row["domain"] == "example.com")
    blocked = next(row for row in all_rows if row["domain"] == "blocked.example")
    assert example["n"] == 10
    assert example["resolvable_rate"] == 0.8
    assert (example["ci_low"], example["ci_high"]) == (0.4902, 0.9433)
    assert example["quotes_checked"] == 8
    assert example["quotes_found"] == 8
    assert blocked["n"] == 3
    assert blocked["resolvable_rate"] is None
    assert blocked["ci_low"] is None and blocked["ci_high"] is None

    filtered = domain_ledger(rows, min_n=2)
    assert [row["domain"] for row in filtered] == ["blocked.example", "example.com"]


def test_domain_ledger_and_trust_use_distinct_dead_urls():
    repeated_url = "https://one.example/dead"
    one_url = domain_ledger([
        {"domain": "one.example", "url": repeated_url, "status": "dead"}
        for _ in range(4)
    ])[0]
    assert (one_url["dead"], one_url["dead_urls"]) == (4, 1)
    assert audit_distrusted([one_url]) == []

    two_urls = domain_ledger([
        {"domain": "two.example", "url": url, "status": "dead"}
        for url in ("https://two.example/a", "https://two.example/a",
                    "https://two.example/b", "https://two.example/b")
    ])[0]
    assert (two_urls["dead"], two_urls["dead_urls"]) == (4, 2)
    assert audit_distrusted([two_urls]) == [
        AuditFlag("two.example", 0, 4, 2, two_urls["ci_high"])
    ]

    fragmented = domain_ledger([
        {"domain": "fragment.example", "url": url, "status": "dead"}
        for url in (
            "https://fragment.example/page#a",
            "https://fragment.example/page#b",
        )
    ])[0]
    assert fragmented["dead_urls"] == 1
    assert audit_distrusted([fragmented]) == []

    legacy = {"domain": "legacy.example", "ok": 0, "dead": 2, "ci_high": 0.1}
    assert audit_distrusted([legacy]) == [
        AuditFlag("legacy.example", 0, 2, 2, 0.1)
    ]


def test_ledger_csv_escapes_formula_prefixes_in_string_cells():
    values = ["=1+1", "+1", "-1", "@SUM(A1:A2)", "\t=1", "\r=1"]
    rows = [{"domain": value, "n": -1} for value in values]
    parsed = list(csv.DictReader(StringIO(ledger_csv(rows), newline="")))

    assert [row["domain"] for row in parsed] == ["'" + value for value in values]
    assert [row["n"] for row in parsed] == ["-1"] * len(values)


def test_cli_audit_offline_then_writes_csv_and_json_ledgers(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    source = tmp_path / "plan.md"
    source.write_text(
        '[claim](https://smoke.example) cites "A sufficiently long quoted claim for this smoke test."',
        encoding="utf-8",
    )
    audit_file = tmp_path / "audit.jsonl"
    audit_run = subprocess.run(
        [
            sys.executable, "-m", "rtr", "audit", "--offline", str(source),
            "--out", str(audit_file),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert audit_run.returncode == 0, audit_run.stderr
    assert audit_run.stdout.strip() == (
        "1 citations, 1 domains: ok=0 dead=0 blocked=0 error=0 unreachable=0 unchecked=1; "
        "quotes found=0/0"
    )
    assert audit_summary([
        {"domain": "a.example", "status": "ok", "quote_found": True},
        {"domain": "a.example", "status": "dead", "quote_found": None},
        {"domain": "b.example", "status": "unchecked", "quote_found": None},
    ]) == (
        "3 citations, 2 domains: ok=1 dead=1 blocked=0 error=0 unreachable=0 unchecked=1; "
        "quotes found=1/1"
    )
    audit_rows = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines()]
    assert audit_rows[0]["status"] == "unchecked"

    csv_file = tmp_path / "ledger.csv"
    csv_run = subprocess.run(
        [
            sys.executable, "-m", "rtr", "audit-ledger", str(audit_file),
            "--out", str(csv_file), "--min-n", "0",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert csv_run.returncode == 0, csv_run.stderr
    with csv_file.open(newline="", encoding="utf-8") as handle:
        header = next(csv.reader(handle))
    assert header == [
        "domain", "n", "ok", "dead", "dead_urls", "blocked", "error", "unreachable", "unchecked",
        "resolvable_rate", "ci_low", "ci_high", "quotes_checked", "quotes_found",
    ]

    json_file = tmp_path / "ledger.json"
    json_run = subprocess.run(
        [
            sys.executable, "-m", "rtr", "audit-ledger", str(audit_file),
            "--out", str(json_file), "--min-n", "0",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert json_run.returncode == 0, json_run.stderr
    assert json.loads(json_file.read_text(encoding="utf-8"))[0]["domain"] == "smoke.example"


def test_audit_page_cli_escapes_filters_sorts_and_is_deterministic(tmp_path):
    ledger = [
        {
            "domain": "z.example",
            "n": 10,
            "ok": 2,
            "dead": 2,
            "blocked": 6,
            "resolvable_rate": 0.5,
            "ci_low": 0.2,
            "ci_high": 0.8,
            "quotes_found": 2,
            "quotes_checked": 4,
        },
        {
            "domain": "alpha.example",
            "n": 8,
            "ok": 2,
            "dead": 2,
            "blocked": 4,
            "resolvable_rate": 0.5,
            "ci_low": 0.2,
            "ci_high": 0.8,
            "quotes_found": 1,
            "quotes_checked": 2,
        },
        {
            "domain": "<script>alert(1)</script>",
            "n": 8,
            "ok": 1,
            "dead": 1,
            "blocked": 6,
            "resolvable_rate": 0.5,
            "ci_low": 0.1,
            "ci_high": 0.9,
            "quotes_found": 0,
            "quotes_checked": 1,
        },
        {
            "domain": "hidden.example",
            "n": 4,
            "ok": 0,
            "dead": 0,
            "blocked": 4,
            "resolvable_rate": None,
            "ci_low": None,
            "ci_high": None,
            "quotes_found": 0,
            "quotes_checked": 0,
        },
        {
            "domain": "blocked-only.example",
            "n": 5,
            "ok": 0,
            "dead": 0,
            "blocked": 5,
            "resolvable_rate": None,
            "ci_low": None,
            "ci_high": None,
            "quotes_found": 0,
            "quotes_checked": 0,
        },
    ]
    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text(json.dumps(ledger), encoding="utf-8")
    output = tmp_path / "sources.html"
    args = [
        "audit-page",
        str(ledger_file),
        "--out",
        str(output),
        "--title",
        'Source <script title="x">',
        "--min-n",
        "5",
        "--generated",
        "<time>",
    ]

    assert cli_module.main(args) == 0
    first_bytes = output.read_bytes()
    assert cli_module.main(args) == 0
    assert output.read_bytes() == first_bytes
    page = first_bytes.decode("utf-8")

    assert (
        "Resolvable rate = ok / (ok + dead). It measures whether cited links resolve, "
        "not whether the source supports the claim. Blocked, error, unreachable and "
        "unchecked links are excluded from the rate."
    ) in page
    assert "Generated by round-table-recall audit from 35 citations across 5 domains." in page
    assert "Generated at &lt;time&gt;" in page
    assert "&lt;script title=&quot;x&quot;&gt;" in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script>" not in page
    assert "hidden.example" not in page
    assert "blocked-only.example" in page
    assert "50.0%" in page
    assert "20.0%–80.0%" in page
    assert "2 / 4" in page
    ordered_domains = [
        page.index("<td>z.example</td>"),
        page.index("<td>&lt;script&gt;alert(1)&lt;/script&gt;</td>"),
        page.index("<td>alpha.example</td>"),
        page.index("<td>blocked-only.example</td>"),
    ]
    assert ordered_domains == sorted(ordered_domains)
    assert "Generated at " not in render_audit_page(ledger, min_n=5)

    original_ledger = ledger_file.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="^--out must not overwrite an input file$"):
        cli_module.main(["audit-page", str(ledger_file), "--out", str(ledger_file)])
    assert ledger_file.read_text(encoding="utf-8") == original_ledger


def test_static_snapshot_does_not_link_to_uncommitted_source_page():
    rendered = render_static([], "last run", "proof", "mainnet", "note")
    index = (Path(__file__).resolve().parents[1] / "docs/index.html").read_text(encoding="utf-8")

    assert "sources.html" not in rendered
    assert "sources.html" not in index
