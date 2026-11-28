"""Local citation extraction, URL checks, caching, and source reliability statistics."""

from __future__ import annotations

import csv
import hashlib
import html
import ipaddress
import json
import re
import socket
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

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
LEDGER_FIELDS = (
    "domain", "n", "ok", "dead", "blocked", "error", "unreachable", "unchecked",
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
    fetcher = fetch or _fetch_default
    checks: dict[str, tuple[Check, str]] = {}
    citations: list[Citation] = []

    for path in input_paths:
        source = Path(path)
        citations.extend(extract_citations(source.read_text(encoding="utf-8"), str(path)))

    rows: list[dict] = []
    for citation in citations:
        if citation.url not in checks:
            cached = cache_records.get(citation.url)
            if cache_file and cached is not None:
                cached_result = _read_cached(cache_file, cached)
                if cached_result is not None:
                    checks[citation.url] = cached_result
            if citation.url not in checks and offline:
                checks[citation.url] = (
                    Check(citation.url, "unchecked", None, None, None),
                    "",
                )
            elif citation.url not in checks:
                check, fetched_text = _check_with_text(citation.url, fetcher)
                normalized = _normalise_text(fetched_text)
                checks[citation.url] = (check, normalized)
                if cache_file:
                    text_sha256 = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
                    sidecar = _cache_path(cache_file)
                    sidecar.mkdir(parents=True, exist_ok=True)
                    (sidecar / f"{text_sha256}.txt").write_text(normalized, encoding="utf-8")
                    cache_records[citation.url] = {
                        "url": citation.url,
                        "status": check.status,
                        "http_status": check.http_status,
                        "final_url": check.final_url,
                        "text_sha256": text_sha256,
                        "checked_at": _checked_at(checked_at),
                    }
        check, normalized_text = checks[citation.url]
        row = asdict(citation)
        row.update({
            "status": check.status,
            "http_status": check.http_status,
            "final_url": check.final_url,
            "quote_found": _quote_match(citation.quote, normalized_text) if check.status == "ok" else None,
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
        "quotes_checked": 0,
        "quotes_found": 0,
    })
    for row in rows:
        counts = grouped[row["domain"]]
        counts["total"] += 1
        status = row.get("status")
        if status in STATUSES:
            counts[status] += 1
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


__all__ = [
    "Check",
    "Citation",
    "audit",
    "audit_summary",
    "check_url",
    "domain_ledger",
    "extract_citations",
    "ledger_csv",
]
