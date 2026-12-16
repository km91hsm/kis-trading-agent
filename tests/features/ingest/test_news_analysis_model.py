"""합성 기사 전문 전송, 기사별 근거 귀속, 수치와 유료 호출 경계를 검증한다."""

import json
import subprocess
from contextlib import contextmanager
from pathlib import Path

import pytest


def _item(key, body):
    return {
        "id": key,
        "sha256": "a" * 64,
        "title": "합성 기사",
        "body": body,
        "publisher": "합성 매체",
        "tickers": ["META"],
    }


def _fake(monkeypatch, modify=None):
    from trader.kernel.session import codex, runner

    requests = []
    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    monkeypatch.setattr(codex, "find_codex", lambda *a: Path("/fake/codex"))
    monkeypatch.setenv("OPENAI_API_KEY", "private-test-key")

    def run(cmd, **kw):
        assert 'forced_login_method="chatgpt"' in cmd and 'web_search="disabled"' in cmd
        assert "features.shell_tool=false" in cmd and "mcp_servers={}" in cmd
        assert "OPENAI_API_KEY" not in kw["env"] and not kw["shell"]
        prompt, raw = kw["input"].rsplit("\n", 1)
        assert "마지막 문단" in prompt
        parts = json.loads(raw)["articles"]
        assert not any("private-url" in str(x) for x in parts)
        requests.append(parts)
        answers = []
        for part in parts:
            quote = part["body"].strip().splitlines()[-1][-120:]
            answers.append(
                {
                    "key": part["key"],
                    "status": "analyzed",
                    "findings": [
                        {
                            "kind": "summary",
                            "text": quote,
                            "evidence": [quote],
                            "tickers": ["NVDA", "IT"],
                        }
                    ],
                }
            )
        if modify:
            modify(answers, parts)
        Path(cmd[cmd.index("--output-last-message") + 1]).write_text(
            json.dumps({"articles": answers}), encoding="utf-8"
        )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(runner, "run_claude", run)
    return requests


def test_news_batches_full_text_without_urls_and_uses_one_budget_slot(tmp_path, monkeypatch):
    from trader.features.ingest import news_analysis_model as news

    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    requests = _fake(monkeypatch)
    charges = []

    class Receipt:
        def read_usage(self, stdout):
            pass

    @contextmanager
    def budget(**meta):
        r = Receipt()
        yield r
        assert len(r.result_hash) == 64
        charges.append(meta)

    rows = [
        _item("https://private-url/a", "첫 문단\n중간 문단\nNVDA 공급이 늘었다."),
        _item("B", "제목과 별개의 사실\n마지막 문단. 기준 금리 100bp 인하."),
    ]
    result = news.analyze_news_batch(rows, call_budget=budget)
    assert [p["body"] for p in requests[0]] == [r["body"] for r in rows]
    assert len(charges) == len(requests) == 1
    assert result[rows[0]["id"]]["tickers"] == ["NVDA"]
    assert result["B"]["findings"][0]["evidence"] == ["마지막 문단. 기준 금리 100bp 인하."]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", ["swapped", "missing", "duplicate", "bad_shape", "bad_number"])
def test_cross_article_and_incomplete_outputs_do_not_erase_valid_sibling(monkeypatch, failure):
    from trader.features.ingest import news_analysis_model as news

    def change(a, p):
        if failure == "swapped":
            a[0]["findings"][0]["evidence"] = [p[1]["body"]]
        elif failure == "missing":
            a.pop(0)
        elif failure == "duplicate":
            a.append(a[0])
        elif failure == "bad_shape":
            a[0]["findings"] = {}
        else:
            a[0]["findings"][0]["text"] = "수익률 +0.5% 상승"

    _fake(monkeypatch, change)
    result = news.analyze_news_batch(
        [_item("A", "수익률 -0.5% 감소"), _item("B", "별개 산업 소식")]
    )
    assert result["A"].get("error") or result["A"]["findings"][0]["text"] == "수익률 -0.5% 감소"
    if failure == "bad_shape":
        assert result["A"] == {"error": "model_output_invalid"}
    assert result["B"]["findings"][0]["text"] == "별개 산업 소식"


def test_long_article_parts_cover_original_text_exactly_and_missing_tail_is_incomplete(monkeypatch):
    from trader.features.ingest import news_analysis_model as news

    monkeypatch.setattr(news, "_BATCH_CHARS", 100)
    body = "처음 부분입니다.\n" + "중간 문장과 수치 100bp.\n" * 28 + "맨 마지막 문단 전망"
    requests = _fake(monkeypatch)
    result = news.analyze_news_batch([_item("A", body)])
    assert len(requests) > 1 and "".join(p["body"] for b in requests for p in b) == body
    assert any("맨 마지막 문단 전망" in f["text"] for f in result["A"]["findings"])

    def remove_tail(a, p):
        if "맨 마지막 문단 전망" in p[-1]["body"]:
            a.pop()

    _fake(monkeypatch, remove_tail)
    assert news.analyze_news_batch([_item("A", body)])["A"]["error"] == "incomplete_evidence"


def test_fulltext_news_requires_exact_contiguous_original_quote(monkeypatch):
    from trader.features.ingest import news_analysis_model as news

    def change(a, p):
        a[0]["findings"][0]["evidence"] = ["처음. … 나중."]

    _fake(monkeypatch, change)
    assert news.analyze_news_batch([_item("A", "처음. 다른 내용. 나중.")])["A"]["error"]


def test_model_failure_keeps_previous_complete_articles(monkeypatch):
    from trader.features.ingest import news_analysis_model as news
    from trader.kernel.session import codex, runner

    monkeypatch.setattr(news, "_BATCH_ARTICLES", 1)
    _fake(monkeypatch)
    previous = runner.run_claude
    runs = 0

    def fail_second(cmd, **kw):
        nonlocal runs
        runs += 1
        if runs == 2:
            raise codex.CodexBudgetExceeded("사용 한도")
        return previous(cmd, **kw)

    monkeypatch.setattr(runner, "run_claude", fail_second)
    with pytest.raises(RuntimeError) as error:
        news.analyze_news_batch([_item("A", "합성 기사 A"), _item("B", "합성 기사 B")])
    assert error.value.code == "model_budget" and error.value.global_failure
    assert error.value.partial_results["A"]["findings"][0]["text"] == "합성 기사 A"
    assert "B" not in error.value.partial_results


@pytest.mark.parametrize(
    ("body", "quote", "claim"),
    [
        ("합성 수익률 -0.5% 수준", "0.5%", "+0.5% 상승"),
        ("합성 100bp 조정", "100", "100% 조정"),
        ("Synthetic revenue 10 million dollars", "10 million dollars", "10 billion dollars"),
    ],
)
def test_signed_or_scaled_news_values_are_bound_to_complete_source_tokens(
    monkeypatch, body, quote, claim
):
    from trader.features.ingest import news_analysis_model as news

    def change(rows, parts):
        rows[0]["findings"][0].update(text=claim, evidence=[quote])

    _fake(monkeypatch, change)
    result = news.analyze_news_batch([_item("A", body)])["A"]
    if "error" not in result:
        assert result["findings"][0]["text"] == quote and claim != quote


def test_isolated_retry_cites_numbered_source_passages_without_duplicating_or_omitting_text(
    monkeypatch,
):
    from trader.features.ingest import news_analysis_model as news
    from trader.kernel.session import codex, runner

    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    monkeypatch.setattr(codex, "find_codex", lambda *args: Path("/fake/codex"))
    body = ("합성 발행사는 정기 검사를 마쳤다. " * 370) + "\n마지막 공시에서 손익 -4%를 확인했다."
    seen = []

    def run(cmd, **kw):
        raw = json.loads(kw["input"].rsplit("\n", 1)[1])["articles"]
        rows = []
        for article in raw:
            passages = article["passages"]
            seen.extend(passages.values())
            # JSON 키 정렬에 의존하지 않고 실제 마지막 구간을 골라 근거로 돌려준다.
            key = next((k for k, v in passages.items() if "손익 -4%" in v), next(iter(passages)))
            rows.append(
                {
                    "key": article["key"],
                    "status": "analyzed",
                    "findings": [
                        {"kind": "summary", "text": "합성 문장", "evidence": [key], "tickers": []}
                    ],
                }
            )
        Path(cmd[cmd.index("--output-last-message") + 1]).write_text(json.dumps({"articles": rows}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(runner, "run_claude", run)
    result = news.analyze_news_batch([{**_item("a", body), "isolated_retry": True}])
    assert "".join(seen) == body
    assert any("손익 -4%" in f["evidence"][0] for f in result["a"]["findings"])


@pytest.mark.parametrize(
    "status,reason", [("boilerplate", "no_evidence"), ("unreadable", "unreadable_body")]
)
def test_entire_model_reported_nonarticle_or_unreadable_body_needs_new_source(
    monkeypatch, status, reason
):
    from trader.features.ingest import news_analysis_model as news

    def change(rows, parts):
        rows[0].update(status=status, findings=[])

    _fake(monkeypatch, change)
    assert news.analyze_news_batch([_item("A", "합성 출처 란")])["A"] == {"error": reason}


def test_title_only_body_is_not_sent_to_paid_model(monkeypatch):
    from trader.features.ingest import news_analysis_model as news

    requests = _fake(monkeypatch)
    result = news.analyze_news_batch([_item("A", "합성 기사"), _item("B", "합성 본문 정상")])
    assert result["A"] == {"error": "headline_only"}
    assert len(requests[0]) == 1 and result["B"]["findings"]


@pytest.mark.parametrize(
    ("limit", "prefix", "value"),
    [
        (240, "가" * 239, "-0.5%"),
        (240, "나" * 236, "−3,200.40억 원"),
        (240, "다" * 235, "100 basis points"),
        (240, "라" * 232, "+$10 million dollars"),
        (240, "㈜" + "마" * 235, "－２.５０％"),
        (6_000, "바" * 5995, "-100 억 원"),
        (48_000, "사" * 47999, "-100bp"),
    ],
)
def test_analysis_parts_preserve_signed_quantities_across_boundaries(limit, prefix, value):
    from trader.features.ingest import news_analysis_model as news

    body = prefix + value + " 합성 전망."
    retry = limit != 48_000
    parts, rejected = news._parts([{**_item("A", body), "isolated_retry": retry}])
    assert not rejected and "".join(p.body for p in parts) == body
    assert any(value in p.body for p in parts)
    if retry:
        spans = [span for p in parts for span in p.payload["passages"].values()]
        assert "".join(spans) == body
        assert any(value in span for span in spans)
        for part in parts:
            refs = list(part.payload["passages"])
            result = news._Article.model_validate(
                {
                    "key": part.payload["key"],
                    "status": "analyzed",
                    "findings": [
                        {"kind": "summary", "text": "합성", "tickers": [], "evidence": [key]}
                        for key in refs
                    ],
                }
            )
            assert len(news._validated(result, part) or []) == len(refs)


@pytest.mark.parametrize(
    "body,fragment",
    [("합성 변동률 +0.5%", "0.5%"), ("합성 종목 001234", "1234"), ("합성 배수 1.10", "1.1")],
)
def test_unaltered_quote_must_include_even_numerically_equivalent_token(
    monkeypatch, body, fragment
):
    from trader.features.ingest import news_analysis_model as news

    def clip(answers, parts):
        answers[0]["findings"][0].update(text=fragment, evidence=[fragment])

    _fake(monkeypatch, clip)
    result = news.analyze_news_batch([_item("A", body)])
    assert result["A"] == {"error": "incomplete_evidence"}
