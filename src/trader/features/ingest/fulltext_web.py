"""공개 기사 링크를 열어 본문만 읽고, 수집 불가 응답은 구분한다."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
from urllib.parse import parse_qsl, quote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup
from bs4.dammit import EncodingDetector

_AGENT = "TraderNewsReader"
_PACING_LOCK = threading.Lock()
_NEXT_REQUEST: dict[str, float] = {}
_MAX_BYTES = 4_000_000
_ACCESS_GATE = re.compile(
    r"subscribe to (?:continue|read (?:the|this|more))|sign in to continue reading|"
    r"(?:register|log in|sign up) to (?:continue|keep) reading|you(?:'ve| have) (?:reached|hit) "
    r"your (?:free )?article limit|구독 (?:후|회원만).*?(?:전문|읽)|"
    r"(?:구독자|유료\s*(?:회원|구독자))\s*전용|(?:로그인|구독)\s*후\s*(?:전문|계속\s*읽)",
    re.I,
)


class BodyUnavailable(ValueError):
    def __init__(self, reason: str, *, retry_s: int | None = None, host: str | None = None):
        self.reason = reason
        self.retry_s = retry_s
        self.host = host
        super().__init__(reason)


@dataclass(frozen=True)
class PublicBody:
    text: str
    url: str


def _public_target(url):
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.port not in {None, 80, 443}
            or len(url) > 8192
            or any(ord(c) < 32 or c == "\\" for c in url)
        ):
            raise BodyUnavailable("unsafe_url")
        host = parts.hostname.encode("idna").decode("ascii")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = [a[4][0] for a in answers]
        if not ips or any(
            not ipaddress.ip_address(ip).is_global or ipaddress.ip_address(ip).is_multicast
            for ip in ips
        ):
            raise BodyUnavailable("unsafe_url")
        return parts, host, port, ips[0]
    except BodyUnavailable:
        raise
    except (ValueError, UnicodeError):
        raise BodyUnavailable("unsafe_url") from None
    except OSError:
        raise BodyUnavailable("network_error") from None


@lru_cache(maxsize=1)
def _verified_context():
    """OS 신뢰 저장소에 앱이 배포하는 공개 인증기관 목록을 더한다."""
    from requests.certs import where

    context = ssl.create_default_context()
    context.load_verify_locations(cafile=where())
    return context


def _read(url, limit):
    parts, host, port, ip = _public_target(url)
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(host, port=port, timeout=6, context=_verified_context())
    else:
        conn = http.client.HTTPConnection(host, port=port, timeout=6)
    # 검증한 주소로 소켓을 열되 TLS 인증서와 Host 헤더는 원래 도메인으로 검증한다.
    conn._create_connection = lambda addr, *a, **kw: socket.create_connection((ip, port), *a, **kw)
    target = quote(parts.path or "/", safe="/%:!$&'()*+,;=@-._~")
    if parts.query:
        target += "?" + quote(parts.query, safe="/%:!$&'()*+,;=@-._~?")
    try:
        conn.request("GET", target, headers={"User-Agent": _AGENT, "Accept-Encoding": "identity"})
        response = conn.getresponse()
        headers = response.headers
        data = response.read(limit + 1) if response.status == 200 else b""
        if len(data) > limit:
            raise BodyUnavailable("body_too_large")
        length = headers.get("Content-Length", "")
        if response.status == 200 and length.isdigit() and len(data) != int(length):
            raise BodyUnavailable("partial_body")
        return response.status, headers, data
    except TimeoutError:
        raise BodyUnavailable("timeout") from None
    except (OSError, http.client.HTTPException):
        raise BodyUnavailable("network_error") from None
    finally:
        conn.close()


def _http_error(status, headers, url):
    if status == 429 or (status == 503 and headers.get("Retry-After")):
        delay = headers.get("Retry-After", "")
        try:
            seconds = (
                int(delay)
                if delay.isdigit()
                else int((parsedate_to_datetime(delay) - datetime.now(UTC)).total_seconds())
            )
        except (ValueError, TypeError, OverflowError):
            seconds = 1800
        raise BodyUnavailable("rate_limited", retry_s=max(60, seconds), host=urlsplit(url).hostname)
    if status in {401, 402, 403, 451}:
        raise BodyUnavailable("access_denied")
    if status in {404, 410}:
        raise BodyUnavailable("not_found")
    raise BodyUnavailable("http_error")


@lru_cache(maxsize=512)
def _robots_response(url, hour):
    status, headers, data = _read(url, 512_000)
    if status in {301, 302, 303, 307, 308} and headers.get("Location"):
        return urljoin(url, headers["Location"])
    if status in {404, 410}:
        return None
    if status != 200:
        _http_error(status, headers, url)
    rules = RobotFileParser()
    rules.parse(data.decode("utf-8-sig", "replace").splitlines())
    return rules


def _check_host(url, check_host):
    if check_host:
        hostname = urlsplit(url).hostname
        try:
            check_host(hostname)
        except BodyUnavailable as exc:
            exc.host = exc.host or hostname
            raise


def _reserve_origin(host, rules):
    """공개 사이트가 명시한 수집 간격을 동일 프로세스의 여러 기사 요청에 함께 적용한다."""
    rate = rules.request_rate(_AGENT)
    spacing = max(
        rules.crawl_delay(_AGENT) or 0,
        rate.seconds / rate.requests if rate and rate.requests else 0,
    )
    if spacing <= 0:
        return
    with _PACING_LOCK:
        now = time.monotonic()
        wait = _NEXT_REQUEST.get(host, 0) - now
        if wait > 0:
            raise BodyUnavailable("rate_limited", host=host, retry_s=math.ceil(wait))
        if len(_NEXT_REQUEST) > 512:
            for key in [k for k, end in _NEXT_REQUEST.items() if end <= now]:
                del _NEXT_REQUEST[key]
        _NEXT_REQUEST[host] = now + spacing


def _get(url, *, check_host=None, accepted_types=("text/html", "application/xhtml+xml")):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise BodyUnavailable("unsafe_url")
    rules_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    for _ in range(5):
        _check_host(rules_url, check_host)
        rules = _robots_response(rules_url, int(time.monotonic() // 3600))
        if not isinstance(rules, str):
            break
        rules_url = rules
    else:
        raise BodyUnavailable("redirect_error")
    if rules is not None and not rules.can_fetch(_AGENT, url):
        raise BodyUnavailable("robots_denied")
    _check_host(url, check_host)
    if rules is not None:
        _reserve_origin(parts.hostname, rules)
    status, headers, data = _read(url, _MAX_BYTES)
    if status in {301, 302, 303, 307, 308} and headers.get("Location"):
        return "redirect", urljoin(url, headers["Location"])
    if status != 200:
        _http_error(status, headers, url)
    mime = headers.get_content_type()
    if mime not in accepted_types:
        raise BodyUnavailable("unsupported_type")
    charset = headers.get_content_charset()
    if charset:
        try:
            return mime, data.decode(charset)
        except (UnicodeError, LookupError):
            pass  # 헤더가 잘못된 경우 HTML 자체의 문자셋 선언에 맡긴다.
    return mime, data


def _article_nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from _article_nodes(item)
    elif isinstance(value, dict):
        yield value
        for field in ("@graph", "mainEntity"):
            yield from _article_nodes(value.get(field))


_PARTIAL = re.compile(
    r"\[\s*(?:중략|본문 생략|continued|\+\s*\d+\s*(?:chars|characters))\s*\]|"
    r"(?:\[\s*(?:…|\.{3})\s*\]|\(계속\)|read (?:the )?full (?:story|article)|"
    r"(?:기사|본문)\s*전문\s*(?:보기|읽기))\s*$",
    re.I,
)
_BODY = (
    "[itemprop=articleBody],#dic_area,#articeBody,#articleBody,#articleBodyContents,"
    "#article-view-content-div,.article-body,.article_body,.article__body,.story-body,"
    ".newsdetail .newsbody,.td_sub_read_contents #textinput,"
    ".article_view_sec .view_con .view_con_wrap,[data-testid=article-body]"
)
_REDIRECT = re.compile(r"""\s*(?:0(?:\.0+)?|1)\s*;\s*url\s*=\s*["']?([^"']+?)["']?\s*""", re.I)


def _html_soup(content):
    if isinstance(content, bytes):
        # 일부 외부 광고에 잘못된 바이트가 있어도 문서 전체 문자셋을 추측으로 덮지 않는다.
        content, bom = EncodingDetector.strip_byte_order_mark(content)
        encoding = bom or EncodingDetector.find_declared_encoding(content, is_html=True)
        if encoding:
            try:
                content = content.decode(encoding, errors="replace")
            except (LookupError, UnicodeError):
                pass
    return BeautifulSoup(content, "html.parser")


def _page_gate(soup):
    if any(
        _AI_USE.search(node.get_text(" ", strip=True))
        for node in soup.select("footer, .article-copy, .news_read_copyright")
    ):
        raise BodyUnavailable("access_denied")
    for heading in soup.select("title,h1"):
        label = heading.get_text(" ", strip=True).casefold()
        if re.match(
            r"^(?:404(?: error)?(?:$|\s*[|–-]\s*|\s+(?:page |article )?not found)|"
            r"(?:page |article )?not found"
            r"(?:$|\s*[|–-])|페이지를 찾을 수 없|요청하신 페이지가 없)",
            label,
        ):
            raise BodyUnavailable("not_found")
        if re.fullmatch(r"(?:로그인|sign in|log in|login|subscribe)(?:\s*[|–-]\s*.+)?", label):
            raise BodyUnavailable("access_denied")
        if label.rstrip(".…") in {
            "just a moment",
            "security verification",
            "접근 확인",
        } and re.search(
            r"checking your browser|verify (?:that )?you are human|보안 확인",
            soup.get_text(" "),
            re.I,
        ):
            raise BodyUnavailable("access_denied")
    if _ACCESS_GATE.search(soup.get_text(" ", strip=True)):
        raise BodyUnavailable("access_denied")


def _identity(url):
    parts = urlsplit(url)
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.casefold().startswith("utm_") and k not in {"fbclid", "gclid"}
    )
    return parts.hostname, parts.path.rstrip("/"), query


def _story_node(node):
    names = node.get("@type")
    names = names if isinstance(names, list) else [names]
    return any(
        isinstance(t, str)
        and (t.rsplit("/", 1)[-1] in {"Article", "BlogPosting"} or t.endswith("NewsArticle"))
        for t in names
    )


def _subject(nodes, url):
    articles = [node for node in nodes if _story_node(node)]
    if not url:
        return articles[0] if len(articles) == 1 else None
    matches, anonymous = [], []
    for node in articles:
        links = [node.get(key) for key in ("url", "mainEntityOfPage")]
        if not any(links):
            links = [node.get("@id")]
        links = [v.get("@id") if isinstance(v, dict) else v for v in links]
        links = [v for v in links if isinstance(v, str) and v.strip()]
        if not links:
            anonymous.append(node)
        elif any(_identity(urljoin(url, v)) == _identity(url) for v in links):
            matches.append(node)
    if len(matches) == 1:
        return matches[0]
    return anonymous[0] if len(articles) == len(anonymous) == 1 else None


def _restricted(node):
    if isinstance(node, list):
        return any(_restricted(child) for child in node)
    return isinstance(node, dict) and (
        str(node.get("isAccessibleForFree", "")).casefold() == "false"
        or _restricted(node.get("hasPart"))
    )


def _body_text(target):
    for tag in target.select("h1,header"):
        tag.decompose()
    for br in target.select("br"):
        br.replace_with("\n")
    for block in target.select("p,div,section,h2,h3,h4,li,tr,figcaption,blockquote"):
        block.insert_before("\n\n")
        block.insert_after("\n\n")
    for cell in target.select("th,td"):
        cell.insert_after(" ")
    text = re.sub(r"[^\S\n]+", " ", target.get_text())
    text = re.sub(r" *\n *", "\n", text.strip())
    return re.sub(r"\n{3,}", "\n\n", text)


_AI_USE = re.compile(r"(?:AI|인공지능)\s*(?:학습\s*(?:및|·|/)\s*)?(?:활용|이용|분석)\s*금지", re.I)
_MENU_LINES = {
    "공지사항",
    "회사소개",
    "오시는길",
    "업무문의",
    "이용약관",
    "개인정보처리방침",
    "저작권보호",
}
_CREDIT = re.compile(
    r"(?:온라인 커뮤니티|유튜브 채널(?:\s+.{1,60})?|"
    r"(?:사진|자료)\s*(?:제공|출처)\s*[:=].{1,80})",
    re.I,
)
_NOTICE = re.compile(
    r"(?:<?(?:저작권자\s*[:：©ⓒ(]|copyright\b|©).{0,200}|[가-힣]{2,5} 기자|"
    r"(?:출처(?: 링크)?\s*[:：]\s*)?https?://\S+|"
    r"참고\s*[:：].{0,100}(?:정확성을 보증하지 않(?:는다|습니다)|검증하지 않았습니다)\.?)",
    re.I,
)


def body_issue(title: str, body: str) -> str | None:
    """본문인지 확정할 수 없는 기수집 텍스트와 새 본문에 같은 기준을 적용한다."""
    lines = [line.strip().removeprefix("-- ").strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return "body_unavailable"
    if _ACCESS_GATE.search(body):
        return "access_denied"
    if _PARTIAL.search(body):
        return "partial_body"
    if any(_AI_USE.search(line) and re.search(r"저작권|©|무단.?전재", line) for line in lines):
        return "access_denied"
    if "\ufffd" in body:
        return "unreadable_body"
    # UTF-8 한글이 PTCP154로 잘못 판독된 기존 판본인지 실제 역변환으로 검사한다.
    if re.search(r"[\u0400-\u052f]{2}", body):
        recovered = body[:2400].encode("ptcp154", errors="ignore").decode("utf-8", errors="ignore")
        if len(re.findall("[가-힣]", recovered)) >= 5:
            return "unreadable_body"
    if len(lines) == 1 and " ".join(lines[0].split()) == " ".join(title.split()):
        return "headline_only"
    if (
        all(line.replace(" ", "") in _MENU_LINES for line in lines)
        or all(_NOTICE.fullmatch(line) for line in lines)
        or len(set(lines)) == 1
        and _CREDIT.fullmatch(lines[0])
    ):
        return "body_unavailable"
    return None


def _whole(text, title):
    if issue := body_issue(title, text):
        raise BodyUnavailable(issue)
    return text


def article_text(html, *, url=None):
    soup = html if isinstance(html, BeautifulSoup) else _html_soup(html)
    _page_gate(soup)
    nodes = []
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            nodes.extend(_article_nodes(json.loads(script.get_text())))
        except (ValueError, RecursionError):
            continue
    primary = _subject(nodes, url)
    headline_meta = soup.select_one('meta[property="og:title"]')
    title = str(headline_meta.get("content") or "") if headline_meta else ""
    explicitly_free = primary and str(primary.get("isAccessibleForFree", "")).casefold() == "true"
    for node in nodes:
        if _restricted(node):
            # 발행자가 현재 기사를 무료라고 명시한 경우에만 URL이 다른 별도 추천 기사를 제외한다.
            if (
                explicitly_free
                and url
                and node is not primary
                and _story_node(node)
                and isinstance(node.get("url"), str)
                and _subject([node], url) is None
            ):
                continue
            raise BodyUnavailable("access_denied")
    if soup.select_one("link[rel~=next], article a[rel~=next]"):
        raise BodyUnavailable("partial_body")
    for element in soup.select(
        "script,style,nav,aside,footer,form,button,noscript,template,iframe,"
        "[hidden],[aria-hidden=true],.advertisement,.related-articles,.related_news,.related-news"
    ):
        element.decompose()
    # 같은 기사에 이미지 자리만 있는 빈 편집 영역과 본문 영역이 함께 올 수 있다.
    candidates = [
        tag for tag in soup.select(_BODY)
        if "view_con_wrap" not in tag.get("class", ()) or tag.get_text(strip=True)
    ]
    # 같은 본문 안의 이중 래퍼는 한 번만 읽는다. 여러 카드 중 임의의 하나를 고르지 않는다.
    parents = {id(tag) for tag in candidates}
    distinct = [tag for tag in candidates if not any(id(p) in parents for p in tag.parents)]
    target = distinct[0] if len(distinct) == 1 else None
    if not distinct:
        articles = soup.find_all("article")
        og = soup.select_one('meta[property="og:type"]')
        if len(articles) == 1 and (
            articles[0].find("h1") is not None
            or (og and og.get("content", "").lower() == "article")
            or primary is not None
        ):
            target = articles[0]
    if target is not None and "article-body" in target.get("class", ()):
        inner = target.select("article#article-view-content-div")
        if len(inner) == 1:
            target = inner[0]
    if target is not None and url:
        owner = target if target.name == "article" else target.find_parent("article")
        headline = owner.find(["h1", "h2", "h3"]) if owner else None
        link = headline.find("a", href=True) if headline else None
        if link and _identity(urljoin(url, link["href"])) != _identity(url):
            target = None
    if target is not None:
        body = _body_text(target)
        if body:
            return _whole(body, title)
    if primary and isinstance(primary.get("articleBody"), str):
        body = primary["articleBody"].strip()
        if re.search(r"</?(?:p|br|div|table|li)\b", body, re.I):
            body = _body_text(BeautifulSoup(body, "html.parser"))
        if body:
            return _whole(body, title)
    raise BodyUnavailable("body_unavailable")


def fetch_body(url, *, check_host=None):
    visited = set()
    for _ in range(6):
        if url in visited:
            raise BodyUnavailable("redirect_error")
        visited.add(url)
        host = urlsplit(url).hostname
        if re.search(r"/(?:log-?in|sign-?in|paywall)(?:/|$)", urlsplit(url).path, re.I):
            raise BodyUnavailable("access_denied", host=host)
        try:
            mime, content = _get(url, check_host=check_host) if check_host else _get(url)
        except BodyUnavailable as exc:
            exc.host = exc.host or host
            raise
        if mime == "redirect":
            url = content
            continue
        soup = _html_soup(content)
        refreshes = [
            tag
            for tag in soup.select("meta[http-equiv][content]")
            if tag["http-equiv"].casefold() == "refresh"
        ]
        if refreshes:
            _page_gate(soup)
            match = _REDIRECT.fullmatch(refreshes[0]["content"]) if len(refreshes) == 1 else None
            if not match:
                raise BodyUnavailable("redirect_error")
            url = urljoin(url, match[1].strip())
            continue
        if host == "news.google.com":
            _page_gate(soup)
            links = {
                urljoin(url, link["href"])
                for link in soup.select("a[href]")
                if link.get_text(" ", strip=True).casefold()
                in {"read full article", "view original article", "원문 보기", "기사 원문"}
            }
            targets = [v for v in links if urlsplit(v).hostname != host]
            if len(targets) != 1:
                raise BodyUnavailable("aggregator_link")
            url = targets[0]
            continue
        return PublicBody(article_text(soup, url=url), url)
    raise BodyUnavailable("redirect_error")
