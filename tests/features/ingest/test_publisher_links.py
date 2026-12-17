"""공식 발행처가 명시한 원문 링크만 선택하고 사이트별 조회 상한을 준수한다."""

from datetime import UTC, datetime

import httpx
import pytest

from trader.features.ingest import fulltext_web as web


def test_google_metadata_keeps_only_explicit_direct_publisher_links(respx_mock):
    from trader.features.ingest.news import GOOGLE_RSS, GoogleNewsRss

    xml = """<rss><channel><item><title>합성 공시 - 가상신문</title>
    <source url="https://kor.test/">가상신문</source><link>https://news.google.com/rss/articles/A</link>
    <description><![CDATA[<a href="https://other.test/a">합성 공시</a>
    <a href="https://kor.test/bad">다른 뉴스</a><a href="https://kor.test/a">합성 공시</a>]]>
    </description></item></channel></rss>"""
    respx_mock.get(url__startswith=GOOGLE_RSS).mock(return_value=httpx.Response(200, text=xml))
    with httpx.Client() as client:
        (row,) = GoogleNewsRss(client, now=lambda: datetime(2026, 1, 1, tzinfo=UTC)).search("합성")
    assert (
        row["publisher_url"] == "https://kor.test/" and row["alternate_url"] == "https://kor.test/a"
    )
    assert row["url"] == "https://news.google.com/rss/articles/A"


def _lookup(monkeypatch, replies):
    from trader.features.ingest import publisher_links as links

    calls = []

    def get(url, *, check_host, accepted_types):
        from urllib.parse import urlsplit

        check_host(urlsplit(url).hostname)
        calls.append(url)
        item = replies[url]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(web, "_get", get)
    return links, calls


def test_official_home_index_is_exact_scoped_and_reused_across_titles(monkeypatch):
    home = "https://home-links.test/"
    html = """<meta property="og:site_name" content="공개뉴스"><article>
    <a href="/a">금리 +0.5% 변화</a><a href="/b">합성 반도체 실적</a>
    <a href="/c">금리 +0.5% 변화 후속</a><a href="https://foreign.test/a">외부 뉴스</a></article>"""
    links, calls = _lookup(monkeypatch, {home: ("text/html", html)})

    def run(title):
        return links.publisher_article(home, title, "공개뉴스", check_host=lambda h: None)

    assert run("금리 +0.5% 변화 – 공개뉴스") == home + "a"
    assert run("합성 반도체 실적 | 공개뉴스") == home + "b"
    assert run("금리 -0.5% 변화") is None and run("외부 뉴스") is None
    assert calls == [home]


def test_official_feed_only_follows_same_origin_advertised_entry(monkeypatch):
    home = "https://official-feed.test/"
    html = """<link rel="alternate" type="application/rss+xml" href="/markets.xml">
    <a href="https://foreign.test/foo">Other aggregator</a>"""
    rss = """<rss><channel><title>Market Desk</title><item><title>Rates rise</title>
    <link>https://official-feed.test/rates</link></item><item><title>Foreign one</title>
    <link>https://external.test/rates</link></item></channel></rss>"""
    links, calls = _lookup(
        monkeypatch, {home: ("text/html", html), home + "markets.xml": ("application/rss+xml", rss)}
    )

    def run(title):
        return links.publisher_article(home, title, "Market Desk", check_host=lambda h: None)

    assert run("Rates rise - Market Desk") == home + "rates"
    assert run("Foreign one") is None
    assert run("Rates rise - Wrong Desk") is None
    assert calls == [home, home + "markets.xml"]


def test_ambiguous_or_other_publisher_is_not_a_match(monkeypatch):
    home = "https://ambiguous-links.test/"
    html = """<meta property="og:site_name" content="Market Desk">
    <a href="/a">Same name</a><a href="/b">Same name</a><a href="/c">Different item</a>"""
    links, _ = _lookup(monkeypatch, {home: ("text/html", html)})
    assert (
        links.publisher_article(home, "Same name", "Market Desk", check_host=lambda h: None) is None
    )
    assert (
        links.publisher_article(home, "Different item", "Other Desk", check_host=lambda h: None)
        is None
    )


def test_rate_limit_never_switches_feed_or_attempts_google(monkeypatch):
    home = "https://limited-links.test/"
    links, calls = _lookup(monkeypatch, {home: web.BodyUnavailable("rate_limited", retry_s=90)})
    for _ in range(2):
        with pytest.raises(web.BodyUnavailable) as error:
            links.publisher_article(home, "Article", "News", check_host=lambda h: None)
        assert error.value.reason == "rate_limited" and error.value.host == "limited-links.test"
    assert calls == [home]


def test_requests_per_publisher_are_bounded_even_for_different_paths(monkeypatch):
    base = "https://budget-links.test/"
    links, calls = _lookup(
        monkeypatch, {base + str(i): ("text/html", "<main>No articles</main>") for i in range(10)}
    )
    for i in range(10):
        assert (
            links.publisher_article(base + str(i), "Other", "News", check_host=lambda h: None)
            is None
        )
    assert 1 <= len(calls) <= 3


def test_long_retry_after_is_shared_across_publisher_paths_without_reopening(monkeypatch):
    first = "https://long-cooldown.test/"
    links, calls = _lookup(
        monkeypatch,
        {
            first: web.BodyUnavailable("rate_limited", retry_s=3600),
            first + "en": ("text/html", "<main></main>"),
        },
    )
    tick = [1000]
    monkeypatch.setattr(links.time, "monotonic", lambda: tick[0])
    with pytest.raises(web.BodyUnavailable):
        links.publisher_article(first, "Story", "Outlet", check_host=lambda host: None)
    tick[0] += 1000
    with pytest.raises(web.BodyUnavailable) as paused:
        links.publisher_article(first + "en", "Story", "Outlet", check_host=lambda host: None)
    assert paused.value.reason == "rate_limited" and paused.value.retry_s == 2600
    assert calls == [first]


def test_advertised_atom_feed_uses_public_transport_and_robots(monkeypatch):
    from email.message import Message

    from trader.features.ingest.publisher_links import publisher_article

    home = "https://atom-official.test/"
    responses = {
        home + "robots.txt": ("text/plain", b"User-agent: *\nAllow: /"),
        home: ("text/html", b'<link rel="alternate" type="application/atom+xml" href="/feed">'),
        home + "feed": (
            "application/atom+xml",
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b'<entry><title>Market report</title><link rel="alternate" '
            b'href="/news/story" /></entry></feed>',
        ),
    }
    calls = []

    def raw(url, limit):
        calls.append(url)
        mime, body = responses[url]
        headers = Message()
        headers["Content-Type"] = mime
        return 200, headers, body

    monkeypatch.setattr(web, "_read", raw)
    result = publisher_article(home, "Market report - Outlet", "Outlet", check_host=lambda h: None)
    assert result == home + "news/story"
    assert calls == [home + "robots.txt", home, home + "feed"]
