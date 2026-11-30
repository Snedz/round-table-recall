"""Local citation extraction, URL checks, caching, and source reliability statistics."""

from __future__ import annotations

import csv
import hashlib
import html
import ipaddress
import json
import os
import re
import socket
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit

import requests

from .roundtable import domain

USER_AGENT = "round-table-recall-audit/0.1 (+https://github.com/Snedz/round-table-recall)"
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5
STATUSES = ("ok", "dead", "blocked", "error", "unreachable", "unchecked")
_LINK_URL = r"https?://(?:[^()<>\s]|\([^()<>\s]*\))*"
_LINK_RE = re.compile(
    rf"(?P<image>!)?\[(?P<label>[^\]]+)\]\((?:<(?P<angle>{_LINK_URL})>|(?P<plain>{_LINK_URL}))\)"
)
_AUTOLINK_RE = re.compile(r"<https?://[^>]+>")
_URL_RE = re.compile(r"https?://[^\s<>]+")
_QUOTE_RE = re.compile(r'"([^"]+)"|“([^”]+)”')
_HTML_TAG_RE = re.compile(r"<[^>]*>")
CACHE_FIELDS = ("url", "status", "http_status", "final_url", "text_sha256", "checked_at")
NON_REPO_GITHUB_PATHS = frozenset({
    "topics", "orgs", "users", "sponsors", "marketplace", "features", "collections",
    "settings", "search", "explore", "apps", "enterprise", "pricing", "about", "login",
    "trending", "notifications", "new", "organizations", "customer-stories", "security",
    "site", "readme", "codespaces", "team",
})
LEDGER_FIELDS = (
    "domain", "n", "ok", "dead", "dead_urls", "blocked", "error", "unreachable", "unchecked",
    "resolvable_rate", "ci_low", "ci_high", "quotes_checked", "quotes_found",
)


@dataclass(frozen=True)
class Citation:
    file: str
    line: int
    url: str
    domain: str
    claim: str
    quote: str | None


@dataclass(frozen=True)
class Check:
    url: str
    status: str
    http_status: int | None
    final_url: str | None
    quote_found: bool | None


Fetch = Callable[[str], tuple[int | None, str | None, str]]


def github_api_targets(url: str) -> list[str]:
    try:
        parsed = urlsplit(url)
        if parsed.hostname is None or parsed.hostname.lower() != "github.com":
            return []
    except ValueError:
        return []

    parts = [unquote(part) for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0] in NON_REPO_GITHUB_PATHS:
        return []
    owner, repository = (quote(part, safe="") for part in parts[:2])
    repo_target = f"https://api.github.com/repos/{owner}/{repository}"
    if len(parts) == 2:
        return [repo_target]

    resource = parts[2]
    if resource == "pull" and len(parts) >= 4:
        return [f"{repo_target}/pulls/{quote(parts[3], safe='')}"]
    if resource == "issues" and len(parts) == 4:
        return [f"{repo_target}/issues/{quote(parts[3], safe='')}"]
    if resource == "commit" and len(parts) == 4:
        return [f"{repo_target}/commits/{quote(parts[3], safe='')}"]
    if resource in ("blob", "tree") and len(parts) >= 4:
        ref_parts = parts[3:]
        targets = []
        for ref_length in range(1, min(3, len(ref_parts)) + 1):
            ref = "/".join(ref_parts[:ref_length])
            path = ref_parts[ref_length:]
            if path:
                contents_path = quote("/".join(path), safe="/")
                query = urlencode({"ref": ref})
                targets.append(f"{repo_target}/contents/{contents_path}?{query}")
            else:
                targets.append(f"{repo_target}/git/trees/{quote(ref, safe='')}")
        return targets
    if resource == "actions" and len(parts) == 5 and parts[3] == "runs":
        return [f"{repo_target}/actions/runs/{quote(parts[4], safe='')}"]
    if resource == "commits" and len(parts) >= 4:
        ref_parts = parts[3:]
        return [
            f"{repo_target}/commits?{urlencode({'sha': '/'.join(ref_parts[:ref_length]), 'per_page': 1})}"
            for ref_length in range(1, min(3, len(ref_parts)) + 1)
        ]
    return [repo_target]


def github_api_target(url: str) -> str | None:
    targets = github_api_targets(url)
    return targets[0] if targets else None


def _clean_claim(line: str) -> str:
    text = _LINK_RE.sub(lambda match: match.group(2), line)
    text = re.sub(r"\*\*|`", " ", text)
    text = re.sub(r"^\s*[-*#|]+\s*", " ", text)
    text = text.replace("|", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:300]


def _line_quote(line: str) -> str | None:
    candidates = [
        match.group(1) or match.group(2)
        for match in _QUOTE_RE.finditer(line)
        if len(match.group(1) or match.group(2)) >= 20
    ]
    return max(candidates, key=len) if candidates else None


def extract_citations(text: str, file: str) -> list[Citation]:
    citations: list[tuple[int, int, Citation]] = []
    seen: set[tuple[str, int, str]] = set()
    fenced = False

    for line_number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue

        links = list(_LINK_RE.finditer(line))
        autolinks = list(_AUTOLINK_RE.finditer(line))
        link_protected = [(match.start(), match.end()) for match in links]
        protected = list(link_protected)
        protected.extend((match.start(), match.end()) for match in autolinks)
        found: list[tuple[int, str]] = [
            (match.start(), match.group("angle") or match.group("plain"))
            for match in links
            if not match.group("image")
        ]
        found.extend(
            (match.start() + 1, match.group(0)[1:-1])
            for match in autolinks
            if not any(start <= match.start() < end for start, end in link_protected)
        )
        for match in _URL_RE.finditer(line):
            if any(start <= match.start() < end for start, end in protected):
                continue
            url = match.group(0)
            while True:
                stripped = url.rstrip(".,;:]>\"'`")
                if stripped != url:
                    url = stripped
                    continue
                if url.endswith(")") and url.count(")") > url.count("("):
                    url = url[:-1]
                    continue
                break
            if url:
                found.append((match.start(), url))

        for column, url in sorted(found, key=lambda item: item[0]):
            duplicate_key = (str(file), line_number, url)
            if duplicate_key in seen:
                continue
            seen.add(duplicate_key)
            try:
                citation_domain = domain(url)
            except ValueError:
                citation_domain = "(invalid)"
            citations.append((
                line_number,
                column,
                Citation(
                    file=str(file),
                    line=line_number,
                    url=url,
                    domain=citation_domain,
                    claim=_clean_claim(line),
                    quote=_line_quote(line),
                ),
            ))

    citations.sort(key=lambda item: (item[0], item[1]))
    return [citation for _, _, citation in citations]


def _public_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        if scheme not in ("http", "https") or not hostname:
            return False
        port = parsed.port or (443 if scheme == "https" else 80)
        addresses = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        if not addresses:
            return False
        for address_info in addresses:
            address = ipaddress.ip_address(address_info[4][0].split("%", 1)[0])
            if (
                address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_reserved
                or address.is_multicast
                or address.is_unspecified
                or not address.is_global
            ):
                return False
        return True
    except (OSError, ValueError, IndexError):
        return False


def _response_text(response) -> str:
    body = bytearray()
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        remaining = MAX_BODY_BYTES - len(body)
        body.extend(chunk[:remaining])
        if len(body) >= MAX_BODY_BYTES:
            break
    content_type = response.headers.get("Content-Type", "")
    charset_match = re.search(r"charset\s*=\s*[\"']?([^;\"'\s]+)", content_type, re.IGNORECASE)
    charset = charset_match.group(1) if charset_match else "utf-8"
    content = bytes(body)
    try:
        return content.decode(charset, errors="replace")
    except LookupError:
        return content.decode("utf-8", errors="replace")


def _fetch_default(url: str) -> tuple[int | None, str | None, str]:
    current_url = url
    try:
        with requests.Session() as session:
            session.headers.update({"User-Agent": USER_AGENT})
            for redirects_followed in range(MAX_REDIRECTS + 1):
                if not _public_http_url(current_url):
                    return None, None, ""
                with session.get(
                    current_url,
                    timeout=15,
                    allow_redirects=False,
                    stream=True,
                ) as response:
                    location = response.headers.get("Location")
                    if (
                        response.status_code in (301, 302, 303, 307, 308)
                        and location
                    ):
                        if redirects_followed < MAX_REDIRECTS:
                            current_url = urljoin(current_url, location)
                            continue
                        return response.status_code, None, ""
                    text = _response_text(response)
                    return response.status_code, response.url or current_url, text
    except (requests.RequestException, ValueError):
        return None, None, ""
    return None, None, ""


def _fetch_github(url: str, token: str) -> tuple[int | None, str | None, str]:
    targets = github_api_targets(url)
    if not targets:
        return None, None, ""
    path_parts = [part for part in urlsplit(url).path.split("/") if part]
    is_file_path = len(path_parts) >= 5 and path_parts[2] == "blob"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": (
            "application/vnd.github.raw+json"
            if is_file_path
            else "application/vnd.github+json"
        ),
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        for target in targets:
            if not _public_http_url(target):
                return None, None, ""
            with requests.get(target, headers=headers, timeout=15, stream=True) as response:
                if response.status_code != 404:
                    return response.status_code, url, ""
        return 404, url, ""
    except (requests.RequestException, ValueError):
        return None, None, ""


def _status(http_status: int | None, *, redirect_exhausted: bool = False) -> str:
    if http_status is None:
        return "unreachable"
    if 200 <= http_status <= 399 and not redirect_exhausted:
        return "ok"
    if http_status in (404, 410):
        return "dead"
    if http_status in (401, 403, 429, 451):
        return "blocked"
    return "error"


def _check_with_text(url: str, fetch: Fetch) -> tuple[Check, str]:
    try:
        domain(url)
    except ValueError:
        return Check(url, "error", None, None, None), ""
    try:
        http_status, final_url, text = fetch(url)
    except requests.RequestException:
        http_status, final_url, text = None, None, ""
    redirect_exhausted = (
        http_status is not None
        and 300 <= http_status <= 399
        and final_url is None
    )
    return Check(
        url,
        _status(http_status, redirect_exhausted=redirect_exhausted),
        http_status,
        final_url,
        None,
    ), text or ""


def check_url(url: str, fetch: Fetch = _fetch_default) -> Check:
    check, _ = _check_with_text(url, fetch)
    return check


def _normalise_text(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_HTML_TAG_RE.sub(" ", text))).strip().casefold()


def _quote_match(quote: str | None, text: str) -> bool | None:
    if quote is None:
        return None
    return _normalise_text(quote) in text


def _cache_path(cache: str | Path) -> Path:
    return Path(f"{cache}.texts")


def _load_cache(cache: Path) -> dict[str, dict]:
    if not cache.exists():
        return {}
    records: dict[str, dict] = {}
    for line in cache.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            records[record["url"]] = record
    return records


def _checked_at(value: str | datetime | Callable[[], str | datetime] | None) -> str:
    timestamp = value() if callable(value) else value
    if timestamp is None:
        timestamp = datetime.now(timezone.utc)
    if isinstance(timestamp, datetime):
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return timestamp.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return str(timestamp)


def _read_cached(cache: Path, record: dict) -> tuple[Check, str] | None:
    text = ""
    digest = record.get("text_sha256")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        return None
    try:
        text = (_cache_path(cache) / f"{digest}.txt").read_text(encoding="utf-8")
    except FileNotFoundError:
        pass
    return Check(
        url=record["url"],
        status=record["status"],
        http_status=record.get("http_status"),
        final_url=record.get("final_url"),
        quote_found=None,
    ), text


def _write_cache(cache: Path, records: dict[str, dict]) -> None:
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        "".join(json.dumps(records[url], ensure_ascii=False, sort_keys=True) + "\n" for url in sorted(records)),
        encoding="utf-8",
    )


def audit(
    paths: list[str | Path] | str | Path,
    fetch: Fetch | None = None,
    cache: str | Path | None = None,
    *,
    offline: bool = False,
    checked_at: str | datetime | Callable[[], str | datetime] | None = None,
) -> list[dict]:
    input_paths = [paths] if isinstance(paths, (str, Path)) else paths
    cache_file = Path(cache) if cache is not None else None
    cache_records = _load_cache(cache_file) if cache_file else {}
    github_token = os.environ.get("GITHUB_TOKEN")

    def dispatch(url: str) -> tuple[int | None, str | None, str]:
        if github_token and github_api_target(url) is not None:
            return _fetch_github(url, github_token)
        return _fetch_default(url)

    fetcher = fetch if fetch is not None else dispatch
    checks: dict[str, tuple[Check, str, bool]] = {}
    citations: list[Citation] = []

    for path in input_paths:
        source = Path(path)
        citations.extend(extract_citations(source.read_text(encoding="utf-8"), str(path)))

    rows: list[dict] = []
    for citation in citations:
        if citation.url not in checks:
            cached = cache_records.get(citation.url)
            api_target = github_api_target(citation.url) if github_token else None
            using_github_api = fetch is None and bool(github_token) and api_target is not None
            recheck_github_failure = (
                not offline
                and bool(github_token)
                and api_target is not None
                and cached is not None
                and cached.get("http_status") in (401, 403, 404)
            )
            if cache_file and cached is not None and not recheck_github_failure:
                cached_result = _read_cached(cache_file, cached)
                if cached_result is not None:
                    checks[citation.url] = (
                        cached_result[0],
                        cached_result[1],
                        cached.get("via") == "github-api",
                    )
            if citation.url not in checks and offline:
                checks[citation.url] = (
                    Check(citation.url, "unchecked", None, None, None),
                    "",
                    False,
                )
            elif citation.url not in checks:
                check, fetched_text = _check_with_text(citation.url, fetcher)
                normalized = _normalise_text(fetched_text)
                checks[citation.url] = (check, normalized, using_github_api)
                if cache_file:
                    text_sha256 = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
                    sidecar = _cache_path(cache_file)
                    sidecar.mkdir(parents=True, exist_ok=True)
                    (sidecar / f"{text_sha256}.txt").write_text(normalized, encoding="utf-8")
                    cache_record = {
                        "url": citation.url,
                        "status": check.status,
                        "http_status": check.http_status,
                        "final_url": check.final_url,
                        "text_sha256": text_sha256,
                        "checked_at": _checked_at(checked_at),
                    }
                    if using_github_api:
                        cache_record["via"] = "github-api"
                    cache_records[citation.url] = cache_record
        check, normalized_text, via_github_api = checks[citation.url]
        row = asdict(citation)
        row.update({
            "status": check.status,
            "http_status": check.http_status,
            "final_url": check.final_url,
            "quote_found": (
                _quote_match(citation.quote, normalized_text)
                if check.status == "ok" and not via_github_api
                else None
            ),
        })
        rows.append(row)

    if cache_file and not offline:
        _write_cache(cache_file, cache_records)
    return sorted(rows, key=lambda row: (row["file"], row["line"], row["url"]))


def audit_summary(rows: list[dict]) -> str:
    counts = {status: 0 for status in STATUSES}
    for row in rows:
        if row.get("status") in counts:
            counts[row["status"]] += 1
    quotes = [row["quote_found"] for row in rows if row.get("quote_found") is not None]
    domains = {row["domain"] for row in rows}
    status_text = " ".join(f"{status}={counts[status]}" for status in STATUSES)
    return (
        f"{len(rows)} citations, {len(domains)} domains: {status_text}; "
        f"quotes found={sum(quotes)}/{len(quotes)}"
    )


def _wilson_interval(ok: int, n: int) -> tuple[float | None, float | None]:
    if n == 0:
        return None, None
    z = 1.959964
    p = ok / n
    denominator = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denominator
    margin = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denominator
    return round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4)


def domain_ledger(rows: list[dict], min_n: int = 1) -> list[dict]:
    grouped: dict[str, dict] = defaultdict(lambda: {
        **{status: 0 for status in STATUSES},
        "total": 0,
        "dead_urls_seen": set(),
        "quotes_checked": 0,
        "quotes_found": 0,
    })
    for row in rows:
        counts = grouped[row["domain"]]
        counts["total"] += 1
        status = row.get("status")
        if status in STATUSES:
            counts[status] += 1
        url = row.get("url")
        if status == "dead" and isinstance(url, str) and url:
            counts["dead_urls_seen"].add(url.split("#", 1)[0])
        quote_found = row.get("quote_found")
        if quote_found is not None:
            counts["quotes_checked"] += 1
            counts["quotes_found"] += int(quote_found)

    ledger: list[dict] = []
    for host in sorted(grouped):
        counts = grouped[host]
        n = counts["total"]
        if n < min_n:
            continue
        resolvable_n = counts["ok"] + counts["dead"]
        rate = counts["ok"] / resolvable_n if resolvable_n else None
        ci_low, ci_high = _wilson_interval(counts["ok"], resolvable_n)
        ledger.append({
            "domain": host,
            "n": n,
            "ok": counts["ok"],
            "dead": counts["dead"],
            "dead_urls": len(counts["dead_urls_seen"]),
            "blocked": counts["blocked"],
            "error": counts["error"],
            "unreachable": counts["unreachable"],
            "unchecked": counts["unchecked"],
            "resolvable_rate": rate,
            "ci_low": ci_low,
            "ci_high": ci_high,
            "quotes_checked": counts["quotes_checked"],
            "quotes_found": counts["quotes_found"],
        })
    return ledger


def ledger_csv(ledger: list[dict]) -> str:
    from io import StringIO

    output = StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=LEDGER_FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(
        {
            key: "'" + value
            if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r"))
            else value
            for key, value in row.items()
        }
        for row in ledger
    )
    return output.getvalue()


def render_audit_page(
    ledger: list[dict],
    *,
    title: str = "Round Table Recall source reliability",
    min_n: int = 5,
    generated: str | None = None,
) -> str:
    total_citations = sum(int(row["n"]) for row in ledger)
    visible_rows = sorted(
        (row for row in ledger if int(row["n"]) >= min_n),
        key=lambda row: (-int(row["n"]), str(row["domain"])),
    )

    def escaped(value: object) -> str:
        return html.escape(str(value), quote=True)

    def percent(value: float | int | None) -> str:
        return "—" if value is None else f"{float(value) * 100:.1f}%"

    rows_html = []
    for row in visible_rows:
        if row.get("ci_low") is None or row.get("ci_high") is None:
            interval = "—"
        else:
            interval = f"{percent(row['ci_low'])}–{percent(row['ci_high'])}"
        rows_html.append(
            "<tr>"
            f"<td>{escaped(row['domain'])}</td>"
            f"<td>{escaped(row['n'])}</td>"
            f"<td>{escaped(row.get('ok', 0))}</td>"
            f"<td>{escaped(row.get('dead', 0))}</td>"
            f"<td>{escaped(row.get('blocked', 0))}</td>"
            f"<td>{escaped(percent(row.get('resolvable_rate')))}</td>"
            f"<td>{escaped(interval)}</td>"
            f"<td>{escaped(row.get('quotes_found', 0))} / "
            f"{escaped(row.get('quotes_checked', 0))}</td>"
            "</tr>"
        )

    lines = [
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>{escaped(title)}</title>",
        (
            "<style>body{background:#101218;color:#e6e6e6;font:14px ui-monospace,monospace;"
            "max-width:1100px;margin:24px auto;padding:0 16px}h1,h2{color:#78c8ff}"
            "p{line-height:1.5}table{border-collapse:collapse;width:100%;margin-top:20px}"
            "th,td{padding:9px;border-bottom:1px solid #333;text-align:left}"
            "th{color:#78c8ff}td:nth-child(n+2){white-space:nowrap}</style>"
        ),
        "</head>",
        "<body>",
        f"<h1>{escaped(title)}</h1>",
        (
            "<p>Resolvable rate = ok / (ok + dead). It measures whether cited links resolve, "
            "not whether the source supports the claim. Blocked, error, unreachable and "
            "unchecked links are excluded from the rate.</p>"
        ),
        (
            f"<p>Generated by round-table-recall audit from {escaped(total_citations)} "
            f"citations across {escaped(len(ledger))} domains.</p>"
        ),
    ]
    if generated is not None:
        lines.append(f"<p>Generated at {escaped(generated)}</p>")
    lines.extend([
        "<table>",
        "<thead><tr><th>Domain</th><th>Citations (n)</th><th>OK</th><th>Dead</th>"
        "<th>Blocked</th><th>Resolvable rate</th><th>95% Wilson interval</th>"
        "<th>Quotes found / checked</th></tr></thead>",
        f"<tbody>{''.join(rows_html)}</tbody>",
        "</table>",
        "</body>",
        "</html>",
    ])
    return "\n".join(lines) + "\n"


__all__ = [
    "Check",
    "Citation",
    "audit",
    "audit_summary",
    "check_url",
    "domain_ledger",
    "extract_citations",
    "github_api_target",
    "github_api_targets",
    "ledger_csv",
    "render_audit_page",
]
