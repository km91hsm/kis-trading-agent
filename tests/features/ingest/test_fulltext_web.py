import pytest

from trader.features.ingest import fulltext_web as web


def test_article_keeps_last_paragraph_and_excludes_page_furniture():
    html = """<html><head><meta property="og:type" content="article"></head>
    <body><article><h1>합성 제목</h1><p>첫 문단입니다.</p><aside>다른 기사</aside>
    <p>끝 문단에만 있는 정정입니다.</p></article><footer>사이트 정보</footer></body></html>"""
    assert web.article_text(html) == "첫 문단입니다.\n\n끝 문단에만 있는 정정입니다."


@pytest.mark.parametrize(
    ("markup", "reason"),
    [
        ('<meta name="description" content="검색 요약"><main>메뉴</main>', "body_unavailable"),
        (
            '<script type="application/ld+json">{"@type":"NewsArticle","isAccessibleForFree":false,'
            '"articleBody":"합성 유료 본문"}</script>',
            "access_denied",
        ),
        (
            "<article><p>요약입니다.</p><button>Subscribe to continue reading</button></article>",
            "access_denied",
        ),
        (
            '<article><p>발췌…</p><a rel="next" href="/p2">다음 페이지</a></article>',
            "partial_body",
        ),
    ],
)
def test_snippets_restricted_and_partial_pages_do_not_become_completed(markup, reason):
    with pytest.raises(web.BodyUnavailable) as caught:
        web.article_text(markup)
    assert caught.value.reason == reason


def test_dedicated_article_body_includes_text_after_line_break():
    assert web.article_text('<div id="dic_area">첫 줄<br>마지막 줄</div>') == "첫 줄\n마지막 줄"


def test_dns_and_redirects_only_allow_public_http_endpoints(monkeypatch):
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    for url in (
        "https://publisher.test/article",
        "file:///tmp/a",
        "https://user@news.test/",
        "http://news.test:8080/a",
    ):
        with pytest.raises(web.BodyUnavailable):
            web._public_target(url)


def test_aggregator_only_follows_an_explicit_publisher_article(monkeypatch):
    replies = {
        "https://news.google.com/rss/articles/A": (
            "text/html",
            b'<a href="https://publisher.test/story/5">Read full article</a>',
        ),
        "https://publisher.test/story/5": (
            "text/html",
            b"<article><h1>Full story</h1><p>Complete here.</p></article>",
        ),
    }
    monkeypatch.setattr(web, "_get", lambda url: replies[url])
    assert web.fetch_body("https://news.google.com/rss/articles/A").text == "Complete here."
    replies["https://news.google.com/rss/articles/A"] = ("text/html", b"<main>Google News</main>")
    with pytest.raises(web.BodyUnavailable, match="aggregator_link"):
        web.fetch_body("https://news.google.com/rss/articles/A")


def test_tables_direct_text_and_captions_stay_in_reading_order():
    html = """<article><h1>합성 제목</h1><div>도입</div><table>
    <tr><th>구분</th><th>현재</th></tr><tr><td>A</td><td>10%</td></tr>
    </table><figure><figcaption>기준은 매출이다.</figcaption></figure>
    <div>마지막 정정.</div></article>"""
    text = web.article_text(html)
    assert all(
        fragment in text for fragment in ("도입", "구분", "현재", "10%", "기준은 매출", "마지막")
    )
    assert text.index("10%") < text.index("기준은 매출") < text.index("마지막")
    assert "구분현재" not in text and "A10%" not in text


@pytest.mark.parametrize(
    ("markup", "reason"),
    [
        (
            '<article><p>요약입니다. [중략]</p></article><script type="application/ld+json">'
            '{"@type":"NewsArticle","articleBody":"metadata preview text"}</script>',
            "partial_body",
        ),
        (
            '<script type="application/ld+json">{"@type":"NewsArticle","articleBody":'
            '"Synthetic preview… [+145 chars]"}</script>',
            "partial_body",
        ),
        (
            "<article><p>이 기사는 구독자 전용입니다. "
            "로그인 후 계속 읽을 수 있습니다.</p></article>",
            "access_denied",
        ),
        ("<article><p>Register to continue reading this article.</p></article>", "access_denied"),
        (
            '<article><h2><a href="/other">Another story</a></h2><p>Card preview.</p></article>',
            "body_unavailable",
        ),
        (
            '<div class="article-body">First preview</div>'
            '<div class="article-body">Second preview</div>',
            "body_unavailable",
        ),
        (
            '<script type="application/ld+json">[{"@type":"Article","articleBody":"Other story"},'
            '{"@type":"Article","articleBody":"Another story"}]</script>',
            "body_unavailable",
        ),
    ],
)
def test_incomplete_gated_or_ambiguous_articles_are_not_published(markup, reason):
    with pytest.raises(web.BodyUnavailable) as err:
        web.article_text(markup)
    assert err.value.reason == reason


def test_schema_article_matches_current_page_and_rejects_other_story(monkeypatch):
    schema = (
        b'<script type="application/ld+json">[{"@type":"NewsArticle","url":"/different",'
        b'"articleBody":"Unrelated."},{"@type":"NewsArticle","mainEntityOfPage":{"@id":"/right"},'
        b'"articleBody":"Correct body."}]</script>'
    )
    monkeypatch.setattr(web, "_get", lambda url: ("text/html", schema))
    assert web.fetch_body("https://publisher.test/right").text == "Correct body."
    with pytest.raises(web.BodyUnavailable):
        web.fetch_body("https://publisher.test/absent")


def test_explicit_html_redirect_checks_destination_without_using_scripts(monkeypatch):
    pages = {
        "https://news.google.com/rss/articles/key": (
            "text/html",
            b'<meta http-equiv="refresh" content="0; URL=https://publisher.test/correct">',
        ),
        "https://publisher.test/correct": (
            "text/html",
            b"<article><h1>Story</h1>Direct text.</article>",
        ),
    }
    monkeypatch.setattr(web, "_get", lambda url: pages[url])
    response = web.fetch_body("https://news.google.com/rss/articles/key")
    assert response.url == "https://publisher.test/correct" and response.text == "Direct text."


def test_429_from_redirected_publisher_exposes_actual_host_and_respects_its_cooldown(monkeypatch):
    from email.message import Message

    original = "https://news.google.com/rss/articles/key"
    target = "https://publisher.test/item"
    fetched = []

    def raw(url, limit):
        msg = Message()
        fetched.append(url)
        if url.endswith("robots.txt"):
            return 404, msg, b""
        if url == original:
            msg["Location"] = target
            return 302, msg, b""
        msg["Retry-After"] = "800"
        return 429, msg, b""

    monkeypatch.setattr(web, "_read", raw)
    with pytest.raises(web.BodyUnavailable) as err:
        web.fetch_body(original)
    assert err.value.host == "publisher.test" and err.value.retry_s == 800
    fetched.clear()

    def cooling(host):
        if host == "publisher.test":
            raise web.BodyUnavailable("rate_limited", retry_s=700)

    with pytest.raises(web.BodyUnavailable) as paused:
        web.fetch_body(original, check_host=cooling)
    assert paused.value.host == "publisher.test" and paused.value.retry_s == 700
    assert target not in fetched


def test_http_declared_korean_charset_is_used(monkeypatch):
    from email.message import Message

    msg = Message()
    msg["Content-Type"] = "text/html; charset=euc-kr"
    monkeypatch.setattr(
        web,
        "_read",
        lambda url, limit: (
            (404, msg, b"")
            if url.endswith("robots.txt")
            else (
                200,
                msg,
                "<article><h1>제목</h1><p>합성 기사 전문</p></article>".encode("euc-kr"),
            )
        ),
    )
    assert web.fetch_body("https://charset.test/a").text == "합성 기사 전문"


@pytest.mark.parametrize(
    ("html", "reason"),
    [
        (
            "<main><article><h2>Market story</h2><p>Short card.</p></article></main>",
            "body_unavailable",
        ),
        (
            "<title>Page not found</title><article><h1>Other news</h1>"
            "<p>Another article</p></article>",
            "not_found",
        ),
        (
            "<title>로그인</title><div class='article-body'>뉴스 서비스를 이용하세요.</div>",
            "access_denied",
        ),
    ],
)
def test_list_card_and_soft_error_responses_are_not_public_articles(html, reason):
    with pytest.raises(web.BodyUnavailable) as err:
        web.article_text(html)
    assert err.value.reason == reason


@pytest.mark.parametrize("directive", ["Crawl-delay: 12", "Request-rate: 1/12"])
def test_declared_robot_request_pacing_defers_the_next_article(monkeypatch, directive):
    from email.message import Message

    msg = Message()
    msg["Content-Type"] = "text/html"
    host = "crawl.test" if directive.startswith("Crawl") else "frequency.test"
    requested = []

    def raw(url, limit):
        if url.endswith("/robots.txt"):
            return 200, msg, ("User-agent: *\n" + directive).encode()
        requested.append(url)
        return 200, msg, b"<article><h1>Test</h1><p>News body.</p></article>"

    monkeypatch.setattr(web, "_read", raw)
    assert web.fetch_body(f"https://{host}/a").text == "News body."
    with pytest.raises(web.BodyUnavailable) as err:
        web.fetch_body(f"https://{host}/b")
    assert err.value.host == host and 0 < err.value.retry_s <= 12
    assert requested == [f"https://{host}/a"]


def test_schema_does_not_use_local_fragment_to_override_a_different_article_url():
    html = """<script type="application/ld+json">{"@type":"NewsArticle","@id":"#sidebar",
    "url":"/different","articleBody":"Wrong body."}</script>"""
    with pytest.raises(web.BodyUnavailable):
        web.article_text(html, url="https://publisher.test/target")


def test_service_unavailable_with_retry_after_defers_the_origin(monkeypatch):
    from email.message import Message

    msg = Message()
    msg["Retry-After"] = "7200"
    monkeypatch.setattr(
        web, "_read", lambda url, limit: (404 if url.endswith("/robots.txt") else 503, msg, b"")
    )
    with pytest.raises(web.BodyUnavailable) as err:
        web.fetch_body("https://busy.test/item")
    assert err.value.host == "busy.test" and err.value.retry_s == 7200


def test_explicitly_free_primary_is_independent_of_a_different_paid_story():
    html = """<script type="application/ld+json">[{"@type":"NewsArticle","url":"/public",
    "isAccessibleForFree":true,"articleBody":"Free publisher text."},
    {"@type":"NewsArticle","url":"/paid","isAccessibleForFree":false,
    "articleBody":"Other body."}]</script>"""
    assert web.article_text(html, url="https://publisher.test/public") == "Free publisher text."
    with pytest.raises(web.BodyUnavailable, match="access_denied"):
        web.article_text(html, url="https://publisher.test/paid")


def test_access_challenge_with_unrelated_schema_is_not_an_article():
    html = """<title>Just a moment...</title><main>Checking your browser before proceeding.</main>
    <script type="application/ld+json">
    {"@type":"Article","articleBody":"An unrelated item."}</script>"""
    with pytest.raises(web.BodyUnavailable, match="access_denied"):
        web.article_text(html)


def test_real_financial_headline_starting_with_404_is_not_a_soft_http_error():
    html = "<article><h1>404 firms report earnings</h1><p>The final group reported.</p></article>"
    assert web.article_text(html) == "The final group reported."


def test_even_a_body_class_on_another_articles_linked_card_is_not_the_requested_body():
    html = """<article><h2><a href="/news/elsewhere">Another story</a></h2>
    <div class="article-body">Its one-line teaser.</div></article>"""
    with pytest.raises(web.BodyUnavailable, match="body_unavailable"):
        web.article_text(html, url="https://publisher.test/front-page")


def test_https_reader_verifies_the_publisher_with_bundled_root_certificates(monkeypatch):
    import ssl

    from trader.features.ingest import fulltext_web as web
    blank = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    assert not blank.get_ca_certs()
    monkeypatch.setattr(ssl, "create_default_context", lambda: blank)
    web._verified_context.cache_clear()
    try:
        actual = web._verified_context()
        assert actual.verify_mode == ssl.CERT_REQUIRED and actual.check_hostname
        assert len(actual.get_ca_certs()) > 1
    finally:
        web._verified_context.cache_clear()


def test_publisher_body_keeps_last_paragraph_and_excludes_related_news_widget():
    html = """<meta property="og:type" content="article"><div class="article_view_sec">
    <div class="view_con"><div class="view_con_wrap"><img src="drawing.png"></div></div>
    <div class="view_con"><div class="view_con_wrap"><p>합성 첫 문단.</p>
    <p>합성 본문의 마지막 문단.</p></div></div>
    <article class="related_news cf"><p>다른 기사 목록</p></article></div>"""
    assert web.article_text(html) == "합성 첫 문단.\n\n합성 본문의 마지막 문단."


def test_related_news_widget_alone_is_not_a_story_even_with_article_metadata():
    html = """<meta property="og:type" content="article">
    <article class="related_news"><p>다른 기사 목록</p></article>"""
    with pytest.raises(web.BodyUnavailable, match="body_unavailable"):
        web.article_text(html)


def test_declared_html_encoding_survives_broken_bytes_outside_the_article(monkeypatch):
    import bs4.dammit

    # 배포판의 문자셋 탐지기가 불완전한 바이트를 키릴 문자로 추측하는 경우.
    monkeypatch.setattr(bs4.dammit, "_chardet_dammit", lambda *args: "ptcp154")
    raw = (
        b'<html lang="ko"><head><meta charset="utf-8"></head><body><!--\xff-->'
        + '<div class="article-body"><p>합성 시장 기사의 원문입니다.</p></div>'.encode()
        + b"</body></html>"
    )
    monkeypatch.setattr(web, "_get", lambda url: ("text/html", raw))
    assert web.fetch_body("https://press.test/news").text == "합성 시장 기사의 원문입니다."


@pytest.mark.parametrize(
    "markup",
    [
        '<div class="newsdetail"><div class="newsbody">첫 문단<br>끝 문단</div></div>'
        '<article class="black_bar"><p>회사소개</p></article>',
        '<table><tr><td class="td_sub_read_contents"><div class="read_option_top">공유</div>'
        '<div id="textinput">첫 문단<br>끝 문단</div></td></tr></table>',
        '<div class="article-body">이 기사 공유<article id="article-view-content-div">'
        "첫 문단<br>끝 문단</article><div>관련 목록</div></div>",
    ],
)
def test_publisher_primary_body_excludes_sibling_controls(markup):
    assert (
        web.article_text('<meta property="og:type" content="article">' + markup)
        == "첫 문단\n끝 문단"
    )


@pytest.mark.parametrize(
    ("title", "body", "reason"),
    [
        ("시장 단신", "회사소개\n공지사항\n이용약관\n개인정보 처리방침", "body_unavailable"),
        ("시장 단신", "유튜브 채널 '합성'\n\n유튜브 채널 '합성'", "body_unavailable"),
        (
            "시장 단신",
            "-- 출처 링크: https://example.org/a\n-- 참고: 원문의 정확성을 보증하지 않는다",
            "body_unavailable",
        ),
        ("시장 단신", "© 합성신문 무단 전재 금지\n홍길동 기자", "body_unavailable"),
        ("시장 단신", "시장 단신", "headline_only"),
        (
            "시장 단신",
            "합성 발행처가 보낸 기사 본문입니다.".encode().decode("ptcp154"),
            "unreadable_body",
        ),
        ("짧은 뉴스", "금리는 동결됐다.", None),
        ("러시아 소식", "Рынок открылся без изменений.", None),
        ("검증", "출처 링크 제공을 의무화하기로 했다.", None),
        ("검증", "기사는 가격을 확인했다.\n© 합성신문 무단 전재 금지", None),
    ],
)
def test_classify_only_non_article_body(title, body, reason):
    assert web.body_issue(title, body) == reason


def test_copyright_notice_explicitly_forbidding_ai_use_is_respected():
    doc = (
        '<div class="article-body">합성 시장 소식.</div>'
        "<footer>© 합성신문 · AI 학습 및 활용 금지</footer>"
    )
    with pytest.raises(web.BodyUnavailable, match="access_denied"):
        web.article_text(doc)


def test_only_credit_is_not_returned_as_a_completed_article():
    markup = '<div itemprop="articleBody"><p>온라인 커뮤니티</p><p>온라인 커뮤니티</p></div>'
    with pytest.raises(web.BodyUnavailable, match="body_unavailable"):
        web.article_text(markup)


def test_unicode_bom_precedes_conflicting_meta_charset():
    html = '<meta charset="iso-8859-1"><div itemprop="articleBody">합성 한글 문장</div>'
    assert web.article_text(html.encode("utf-8-sig")) == "합성 한글 문장"
