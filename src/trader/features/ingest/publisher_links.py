"""발행처가 공개 목록에 직접 표시한 기사 링크를 제목·도메인으로 대조한다."""

from __future__ import annotations

import html
import ipaddress
import math
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from trader.features.ingest import fulltext_web as web
from trader.kernel.session.input_receipts import safe_url

_HTML = {"text/html", "application/xhtml+xml"}
_FEEDS = {"application/rss+xml", "application/atom+xml", "application/xml", "text/xml"}
_TTL = 15 * 60
_MAX_LOOKUPS = 3  # 15분 동안 한 호스트에 홈페이지·리다이렉트·공식 피드 조회를 모두 합한 상한
_LOCK = threading.Lock()


@dataclass
class _Index:
    entries: list[tuple[str, str, str]] = field(default_factory=list)
    feeds: tuple[str, ...] = ()
    brand: str = ""


@dataclass
class _Window:
    expires: float
    responses: dict = field(default_factory=dict)
    calls: int = 0
    blocked_until: float = 0
    busy: set[str] = field(default_factory=set)


_windows: dict[str, _Window] = {}


def _normalize(value):
    return " ".join(unicodedata.normalize("NFKC", html.unescape(value)).casefold().split())


def _title(value, publisher):
    text = _normalize(value)
    brand = re.escape(_normalize(publisher))
    return re.sub(rf"\s+[-–—|·]\s*{brand}$", "", text).strip()


def _url(value, *, home=None):
    if not safe_url(value) or "\\" in value or any(ord(c) < 32 for c in value):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (
            parts.port not in {None, 443 if parts.scheme == "https" else 80}
            or parts.username is not None
            or parts.password is not None
            or host == "localhost"
            or host.endswith((".local", ".localhost"))
            or host in {"google.com", "google.co.kr"}
            or host.endswith((".google.com", ".google.co.kr"))
        ):
            return None
        if home is not None:
            origin = urlsplit(home)
            if host != origin.hostname or (origin.scheme == "https" and parts.scheme != "https"):
                return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if "." not in host:
                return None
        else:
            if not address.is_global or address.is_multicast:
                return None
        return parts._replace(fragment="").geturl()
    except ValueError:
        return None


def _anchors(soup, home, *, relative=True):
    entries = []
    for link in soup.find_all("a", href=True, limit=1500):
        raw = link["href"].strip()
        if not raw or raw.startswith("#"):
            continue
        target = _url(urljoin(home, raw) if relative else raw, home=home)
        if target and target.rstrip("/") != home.rstrip("/"):
            label = link.get_text(" ", strip=True) or link.get("aria-label") or link.get("title")
            if isinstance(label, str) and 0 < len(label) <= 1000:
                entries.append((label, target, ""))
    return entries


def _matches(index, title, publisher):
    if index.brand and _normalize(index.brand) != _normalize(publisher):
        return set()
    wanted = _title(title, publisher)
    return {
        url
        for headline, url, source in index.entries
        if (not source or _normalize(source) == _normalize(publisher))
        and _title(headline, publisher) == wanted
    }


def publisher_metadata(source_url, title, publisher, description):
    """Google RSS가 명시한 발행처와 원문 링크만 보존한다. 래퍼 상대 경로를 합성하지 않는다."""
    home = _url(source_url)
    if not home or not publisher.strip():
        return {}
    metadata = {"publisher_url": home}
    markup = description or ""
    if "<" not in markup:
        markup = html.unescape(markup)
    anchors = _anchors(BeautifulSoup(markup, "html.parser"), home, relative=False)
    candidates = _matches(_Index(entries=anchors), title, publisher)
    if len(candidates) == 1:
        metadata["alternate_url"] = candidates.pop()
    return metadata


def _feed_index(content, url):
    try:
        root = ET.fromstring(content)
    except (ValueError, ET.ParseError):
        return _Index()
    if root.tag.rsplit("}", 1)[-1].lower() not in {"rss", "rdf", "feed"}:
        return _Index()
    entries = []
    for item in root.iter():
        if item.tag.rsplit("}", 1)[-1] not in {"item", "entry"}:
            continue
        headline = item.findtext("{*}title") or ""
        source = item.findtext("{*}source") or ""
        for link in item.findall("{*}link"):
            if link.get("rel", "alternate") != "alternate":
                continue
            raw = (link.get("href") or link.text or "").strip()
            target = _url(urljoin(url, raw), home=url) if raw else None
            if target and headline and target != url:
                entries.append((headline, target, source))
        if len(entries) >= 1500:
            break
    return _Index(entries=entries)


def _parse(mime, content, url):
    if mime in _FEEDS:
        return _feed_index(content, url)
    soup = BeautifulSoup(content, "html.parser")
    web._page_gate(soup)
    brand = soup.select_one('meta[property="og:site_name"]')
    feeds = []
    for link in soup.select('link[rel~="alternate"][type][href]'):
        if link["type"].casefold() in {"application/rss+xml", "application/atom+xml"}:
            target = _url(urljoin(url, link["href"]), home=url)
            if target and target != url and target not in feeds:
                feeds.append(target)
        if len(feeds) == 2:
            break
    return _Index(_anchors(soup, url), tuple(feeds), brand.get("content", "") if brand else "")


def _load(url, check_host):
    host = urlsplit(url).hostname
    now = time.monotonic()
    # 콜백은 프로세스 밖에서 저장된 수집 주기·제한을 검사한다. 캐시 적중도 이 경계를 지킨다.
    web._check_host(url, check_host)
    with _LOCK:
        window = _windows.get(host)
        if window is None or window.expires <= now:
            for old in [k for k, v in _windows.items() if v.expires <= now and not v.busy]:
                del _windows[old]
            if len(_windows) >= 1024:
                return _Index()
            window = _windows[host] = _Window(now + _TTL)
        if window.blocked_until > now:
            raise web.BodyUnavailable(
                "rate_limited", retry_s=math.ceil(window.blocked_until - now), host=host
            )
        cached = window.responses.get(url)
        if isinstance(
            cached, tuple
        ):  # URL별 오류를 캐시해 다른 기사에서 동일 요청을 반복하지 않는다.
            reason, until, failed_host, had_delay = cached
            remaining = math.ceil(until - now)
            if remaining > 0:
                raise web.BodyUnavailable(
                    reason, retry_s=remaining if had_delay else None, host=failed_host
                )
        elif cached is not None:
            return cached
        if window.calls >= _MAX_LOOKUPS or url in window.busy:
            return _Index()
        window.calls += 1
        window.busy.add(url)
    try:
        mime, content = web._get(url, check_host=check_host, accepted_types=_HTML | _FEEDS)
        if mime == "redirect":
            result = _url(content, home=url) or _Index()
        else:
            result = _parse(mime, content, url)
    except web.BodyUnavailable as exc:
        exc.host = exc.host or host
        with _LOCK:
            until = time.monotonic() + (exc.retry_s or _TTL)
            window.responses[url] = (exc.reason, until, exc.host, exc.retry_s is not None)
            if exc.reason == "rate_limited" and exc.host == host:
                window.blocked_until = max(window.blocked_until, until)
                window.expires = max(window.expires, until)
        raise
    else:
        with _LOCK:
            window.responses[url] = result
        return result
    finally:
        with _LOCK:
            window.busy.discard(url)


def _index(url, check_host):
    visited = set()
    while url not in visited and len(visited) < _MAX_LOOKUPS:
        visited.add(url)
        result = _load(url, check_host)
        if isinstance(result, _Index):
            return result
        url = result
    return _Index()


def publisher_article(publisher_url, title, publisher, *, check_host) -> str | None:
    """정확히 한 건의 공식 원문 링크만 반환한다. 유료·제한 응답은 호출자에게 전달한다."""
    home = _url(publisher_url)
    if not home or not title or not publisher or not _title(title, publisher):
        return None
    listing = _index(home, check_host)
    if listing.brand and _normalize(listing.brand) != _normalize(publisher):
        return None
    candidates = _matches(listing, title, publisher)
    if not candidates:
        for feed in listing.feeds:
            candidates.update(_matches(_index(feed, check_host), title, publisher))
    return next(iter(candidates)) if len(candidates) == 1 else None
