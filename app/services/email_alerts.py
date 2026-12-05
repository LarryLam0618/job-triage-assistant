"""Turn job-alert emails (JobsDB, LinkedIn, Indeed) into job leads.

The portals already run your saved searches and email new matches; this module
reads those emails instead of scraping the sites. Alert emails only carry a
title, company and short snippet, so leads are evaluated as snippets and can be
upgraded later by capturing the full posting with the Chrome extension.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import html
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urlsplit

from app.services.dedup import canonicalize_url

JOB_SOURCES = frozenset({"linkedin", "jobsdb", "indeed"})
DEFAULT_SENDER_DOMAINS = ("jobsdb.com", "linkedin.com", "indeed.com", "seek.com")
MAX_SNIPPET_CHARS = 600
MAX_UNWRAP_DEPTH = 3
MAX_CONTEXT_ITEMS = 6

# Anchor or text fragments that are buttons and boilerplate, not job titles or companies.
_GENERIC_TEXT_RE = re.compile(
    r"^(view( (job|details|all( jobs)?|more( jobs)?))?|apply( now)?|easy apply|"
    r"see (more|all)( jobs)?|"
    r"save( job)?|more jobs?|unsubscribe|manage (alerts?|settings)|job alert|"
    r"立即申請|查看(職位|詳情|更多)?|申請|取消訂閱|new|promoted|actively recruiting|"
    r"\d+ (applicants?|days? ago|hours? ago)|be an early applicant|.{0,2})$",
    re.IGNORECASE,
)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class AlertJob:
    """One job found in an alert email."""

    source: str
    platform_job_id: str
    url: str
    title: str | None
    company: str | None
    snippet: str

    def capture_text(self) -> str:
        """Text sent to dedup and evaluation for a snippet-only lead."""
        lines = [
            f"Title: {self.title}" if self.title else "",
            f"Company: {self.company}" if self.company else "",
            self.snippet,
        ]
        return "\n".join(line for line in lines if line).strip()


@dataclass(slots=True)
class ParsedAlert:
    """Jobs and diagnostics from one email."""

    message_id: str
    sender: str
    subject: str
    received_at: str | None
    jobs: list[AlertJob] = field(default_factory=list)
    unresolved_links: int = 0


def _clean(text: str) -> str:
    return _WS_RE.sub(" ", html.unescape(text)).strip()


def _is_generic(text: str) -> bool:
    return not text or _GENERIC_TEXT_RE.match(text.strip()) is not None


def resolve_job_url(href: str, depth: int = 0) -> tuple[str, str, str] | None:
    """Return (source, platform_job_id, canonical_url) for a job link, unwrapping redirects.

    Many alert emails wrap links in click-tracking redirects that carry the real
    URL in a query parameter; those are decoded locally without fetching anything.
    """
    href = html.unescape(href.strip())
    if not href.lower().startswith(("http://", "https://")):
        return None
    result = canonicalize_url(href)
    if result.source in JOB_SOURCES and result.platform_job_id:
        return result.source, result.platform_job_id, result.canonical_url
    if depth >= MAX_UNWRAP_DEPTH:
        return None
    for _key, value in parse_qsl(urlsplit(href).query, keep_blank_values=False):
        candidate = unquote(value)
        if candidate.lower().startswith(("http://", "https://")):
            resolved = resolve_job_url(candidate, depth + 1)
            if resolved is not None:
                return resolved
    return None


class _LinkTextStream(HTMLParser):
    """Flatten HTML into an ordered stream of ("text", str) and ("link", href, str) items."""

    _BLOCK_TAGS = frozenset({"p", "div", "td", "tr", "li", "br", "h1", "h2", "h3", "h4", "table"})
    _SKIP_TAGS = frozenset({"style", "script", "head", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, ...]] = []
        self._href: str | None = None
        self._link_text: list[str] = []
        self._text: list[str] = []
        self._skip = 0

    def _flush_text(self) -> None:
        text = _clean("".join(self._text))
        self._text = []
        if text:
            self.items.append(("text", text))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP_TAGS:
            self._skip += 1
            return
        if tag == "a":
            self._flush_text()
            self._href = dict(attrs).get("href") or ""
            self._link_text = []
        elif tag in self._BLOCK_TAGS:
            if self._href is not None:
                self._link_text.append(" ")
            else:
                self._flush_text()

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
            return
        if tag == "a" and self._href is not None:
            self.items.append(("link", self._href, _clean("".join(self._link_text))))
            self._href = None
            self._link_text = []
        elif tag in self._BLOCK_TAGS and self._href is None:
            self._flush_text()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._href is not None:
            self._link_text.append(data)
        else:
            self._text.append(data)

    def close(self) -> None:
        super().close()
        self._flush_text()


def _stream_from_text(body: str) -> list[tuple[str, ...]]:
    """Plain-text emails list each job's lines first and its URL after them.

    The first line of each block becomes the link label (the title) and the
    remaining lines follow the link as context, matching the HTML stream shape.
    """
    items: list[tuple[str, ...]] = []
    block: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        urls = _URL_IN_TEXT_RE.findall(line)
        label = _clean(_URL_IN_TEXT_RE.sub("", line)).strip(":-– ")
        if not urls:
            block.append(_clean(line))
            continue
        if label:
            block.append(label)
        title = block[0] if block else ""
        for url in urls:
            items.append(("link", url, title))
        items.extend(("text", text) for text in block[1:])
        block = []
    items.extend(("text", text) for text in block)
    return items


def extract_jobs(items: list[tuple[str, ...]]) -> tuple[list[AlertJob], int]:
    """Group the stream into jobs: each job spans from its first link to the next job's."""
    first_seen: dict[str, int] = {}
    resolved_at: list[tuple[int, tuple[str, str, str], str]] = []
    unresolved = 0
    boundaries: list[int] = []
    for index, item in enumerate(items):
        if item[0] != "link":
            continue
        resolved = resolve_job_url(item[1])
        if resolved is None:
            # A title-like anchor we could not map to a job ID (e.g. an opaque tracking link).
            if not _is_generic(item[2]) and len(item[2]) >= 8:
                unresolved += 1
                boundaries.append(index)  # an unreadable job still ends the previous one
            continue
        resolved_at.append((index, resolved, item[2]))
        first_seen.setdefault(resolved[2], index)

    order = sorted(first_seen.items(), key=lambda kv: kv[1])
    all_starts = sorted({*boundaries, *first_seen.values()})
    jobs: list[AlertJob] = []
    for canonical_url, start in order:
        end = next((b for b in all_starts if b > start), len(items))
        anchors = [r for r in resolved_at if r[1][2] == canonical_url and start <= r[0] < end]
        source, platform_job_id, _ = anchors[0][1]
        title_candidates = [text for _, _, text in anchors if not _is_generic(text)]
        title = max(title_candidates, key=len) if title_candidates else None

        context: list[str] = []
        for item in items[start:end]:
            text = item[1] if item[0] == "text" else item[2]
            if _is_generic(text) or text == title or text in context:
                continue
            context.append(text)
            if len(context) >= MAX_CONTEXT_ITEMS:
                break
        if title is None and context:
            title = context.pop(0)
        company = next((t for t in context if len(t) <= 80), None)
        snippet_parts = [t for t in context if t != company]
        snippet = " · ".join(snippet_parts)[:MAX_SNIPPET_CHARS].strip()
        jobs.append(
            AlertJob(
                source=source,
                platform_job_id=platform_job_id,
                url=canonical_url,
                title=title[:256] if title else None,
                company=company[:256] if company else None,
                snippet=snippet,
            )
        )
    return jobs, unresolved


def _body_parts(message: EmailMessage) -> tuple[str | None, str | None]:
    html_body = text_body = None
    for part in message.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except (LookupError, UnicodeDecodeError):
            payload = part.get_payload(decode=True) or b""
            content = payload.decode("utf-8", errors="replace")
        if ctype == "text/html" and html_body is None:
            html_body = content
        elif ctype == "text/plain" and text_body is None:
            text_body = content
    return html_body, text_body


def sender_domain(message: EmailMessage) -> str:
    """Lower-cased domain of the From address."""
    _, address = parseaddr(str(message.get("From", "")))
    return address.rpartition("@")[2].lower()


def is_alert_sender(message: EmailMessage, allowed_domains: tuple[str, ...]) -> bool:
    """True when the sender domain is (a subdomain of) an allowed job-portal domain."""
    domain = sender_domain(message)
    return any(domain == d or domain.endswith(f".{d}") for d in allowed_domains)


def parse_alert_email(raw: bytes) -> ParsedAlert:
    """Parse a raw RFC 822 email into job leads."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(message, EmailMessage)
    received_at = None
    if message.get("Date"):
        try:
            received_at = parsedate_to_datetime(str(message["Date"])).isoformat()
        except (TypeError, ValueError):
            received_at = None
    message_id = str(message.get("Message-ID", "")).strip()
    if not message_id:
        message_id = "sha256:" + hashlib.sha256(raw).hexdigest()

    html_body, text_body = _body_parts(message)
    if html_body:
        stream = _LinkTextStream()
        stream.feed(html_body)
        stream.close()
        items = stream.items
    else:
        items = _stream_from_text(text_body or "")
    jobs, unresolved = extract_jobs(items)
    return ParsedAlert(
        message_id=message_id,
        sender=sender_domain(message),
        subject=_clean(str(message.get("Subject", "")))[:300],
        received_at=received_at,
        jobs=jobs,
        unresolved_links=unresolved,
    )
