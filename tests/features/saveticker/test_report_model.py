"""합성 PDF의 본문·이미지·페이지 근거와 구독 CLI 경계를 함께 검증한다."""

import json
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def _document(path, count):
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    for index in range(1, count + 1):
        page = writer.add_blank_page(width=360, height=540)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        # 2쪽에는 텍스트층 없이 도표만 있다. 바 색으로 페이지와 실제 첨부의 순서를 검증한다.
        text = "" if index == 2 else f"BT /F1 12 Tf 20 100 Td (Synthetic basis {index}) Tj ET"
        color = "1 0 0" if index == 2 else "0 0 1"
        stream.set_data(f"{color} rg 0 0 360 200 re f {text}".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(path)


def _answer(pages):
    reviews, findings = [], []
    for number in pages:
        chart = number == 2
        source = "합성 수익률 차트" if chart else "text"
        reviews.append(
            {
                "page": number,
                "complete": True,
                "visuals": [{"name": source, "reading": "빨간 막대"}] if chart else [],
            }
        )
        findings.append(
            {
                "kind": "metric" if chart else "outlook",
                "text": "도표의 빨간 막대" if chart else f"합성 전망 {number}",
                "tickers": [],
                "evidence": [
                    {
                        "page": number,
                        "source": source,
                        "excerpt": "빨간 막대" if chart else f"Synthetic basis {number}",
                    }
                ],
            }
        )
    return {"reviews": reviews, "findings": findings}


def _fake_cli(monkeypatch, change=None, *, repair=None):
    from trader.kernel.session import codex, runner

    captures = []
    monkeypatch.delenv("FAKE_CLAUDE", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    monkeypatch.setenv("TRADER_HOME", "synthetic-home")
    monkeypatch.setattr(codex, "find_codex", lambda *args: Path("/fake/codex"))

    def fake(cmd, **kw):
        payload = json.loads(kw["input"].split("\n")[-1])
        pages = [row["page"] for row in payload["pages"]]
        files = [Path(cmd[index + 1]) for index, flag in enumerate(cmd) if flag == "--image"]
        assert len(files) == len(pages) and all(p.parent == Path(kw["cwd"]) for p in files)
        for path, row in zip(files, payload["pages"], strict=True):
            number = row["page"]
            text = "".join(row["passages"].values()) if "passages" in row else row["text"]
            assert text.strip() == ("" if number == 2 else f"Synthetic basis {number}")
            with Image.open(path) as im:
                pixel = im.convert("RGB").getpixel((im.width // 2, im.height - 12))
            assert pixel == ((255, 0, 0) if number == 2 else (0, 0, 255))
        assert "mcp_servers={}" in cmd and "features.shell_tool=false" in cmd
        assert 'forced_login_method="chatgpt"' in cmd
        assert {"OPENAI_API_KEY", "TRADER_HOME"}.isdisjoint(kw["env"])
        assert "--ignore-user-config" in cmd and "--ephemeral" in cmd and not kw["shell"]
        captures.append((Path(kw["cwd"]), pages))
        answer = _answer(pages)
        if repair and "must_cite_pages" in payload:
            repair(answer, payload)
        elif change:
            change(answer)
        output = Path(cmd[cmd.index("--output-last-message") + 1])
        output.write_text(json.dumps(answer), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(runner, "run_claude", fake)
    return captures


def test_pdf_sends_all_text_and_images_in_order_across_batches(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 13)
    monkeypatch.setattr(report_model, "_BATCH_PAGES", 10)
    captures = _fake_cli(monkeypatch)
    result = report_model.analyze_pdf(path)
    assert result["page_count"] == 13
    assert result["findings"][1] == {
        "kind": "metric",
        "text": "도표의 빨간 막대",
        "tickers": [],
        "pages": [2],
    }
    assert [f["pages"][0] for f in result["findings"]] == list(range(1, 14))
    assert [p for _, pages in captures for p in pages] == list(range(1, 14))
    assert len(captures) == 2 and all(not cwd.exists() for cwd, _ in captures)


@pytest.mark.parametrize(
    "change",
    [
        lambda a: a["reviews"].pop(),
        lambda a: a["reviews"][-1].update(complete=False),
        lambda a: a["reviews"][-1]["visuals"][0].update(reading=""),
        lambda a: a["findings"][0]["evidence"][0].update(page=3),
        lambda a: a["findings"][0]["evidence"][0].update(excerpt="fabricated excerpt"),
    ],
)
def test_incomplete_or_unsupported_evidence_is_not_published(tmp_path, monkeypatch, change):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 2)
    captures = _fake_cli(monkeypatch, change)
    with pytest.raises(report_model.ReportAnalysisError) as err:
        report_model.analyze_pdf(path)
    assert err.value.code == "incomplete_evidence" and not err.value.global_failure
    assert "fabricated" not in str(err.value) and "999999" not in str(err.value)
    assert all(not cwd.exists() for cwd, _ in captures)


def test_invalid_document_and_disabled_real_calls_are_classified(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    path.write_bytes(b"not a document containing private text")
    with pytest.raises(report_model.ReportAnalysisError) as err:
        report_model.analyze_pdf(path)
    assert err.value.code == "invalid_pdf" and not err.value.retryable
    _document(path, 1)
    monkeypatch.setenv("FAKE_CLAUDE", "1")
    with pytest.raises(report_model.ReportAnalysisError) as err:
        report_model.analyze_pdf(path)
    assert err.value.code == "model_unavailable" and err.value.global_failure


def test_completed_visual_survives_without_duplicate_finding(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 2)

    def change(a):
        a["findings"].pop()
        a["findings"][0]["evidence"][0]["excerpt"] = "Synthetic … basis 1"
        a["findings"][0]["tickers"] = ["NVDA"]

    _fake_cli(monkeypatch, change)
    result = report_model.analyze_pdf(path)
    assert result["findings"][0]["tickers"] == []
    assert any(f["pages"] == [2] and "빨간 막대" in f["text"] for f in result["findings"])


def test_resume_only_missing_pages_after_cancel_and_reject_new_model_or_pdf(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model
    from trader.kernel.config import CodexDebateSettings
    from trader.kernel.session import runner

    path = tmp_path / "synthetic.pdf"
    checkpoint = tmp_path / "checkpoints"
    _document(path, 12)
    cancel = threading.Event()
    monkeypatch.setattr(report_model, "_BATCH_PAGES", 10)

    def cancel_second(a):
        if a["reviews"][0]["page"] > 1:
            cancel.set()
            raise runner.SessionCancelled(["codex"], 30)

    first = _fake_cli(monkeypatch, cancel_second)
    with pytest.raises(report_model.ReportAnalysisError) as err:
        report_model.analyze_pdf(path, checkpoint_dir=checkpoint, cancel=cancel)
    assert err.value.code == "cancelled" and len(first) == 2
    persisted = "".join(
        p.read_text(encoding="utf-8") for p in checkpoint.iterdir() if p.is_file()
    )
    assert "Synthetic basis" not in persisted
    second = _fake_cli(monkeypatch)
    result = report_model.analyze_pdf(path, checkpoint_dir=checkpoint)
    assert result["page_count"] == 12 and [pages for _, pages in second] == [first[1][1]]
    _document(path, 2)
    third = _fake_cli(monkeypatch)
    assert report_model.analyze_pdf(path, checkpoint_dir=checkpoint)["page_count"] == 2
    assert len(third) == 1
    fourth = _fake_cli(monkeypatch)
    cfg = CodexDebateSettings(model="synthetic-other-model")
    report_model.analyze_pdf(path, checkpoint_dir=checkpoint, config=cfg)
    assert len(fourth) == 1


def test_checkpoint_symlink_is_rejected_before_model(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "checkpoints"
    link.symlink_to(target, target_is_directory=True)
    path = tmp_path / "synthetic.pdf"
    _document(path, 1)
    calls = _fake_cli(monkeypatch)
    with pytest.raises(report_model.ReportAnalysisError) as err:
        report_model.analyze_pdf(path, checkpoint_dir=link)
    assert err.value.code == "checkpoint_error" and calls == [] and not list(target.iterdir())


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("401 unauthorized", "model_auth"),
        ("usage_limit_reached", "model_quota"),
        ("rate_limit_exceeded", "model_rate_limit"),
        ("model_not_found", "model_selection"),
        ("unexpected argument", "model_options"),
        ("connection refused", "model_connection"),
    ],
)
def test_model_failure_classifies_without_provider_data(tmp_path, monkeypatch, reason, code):
    from trader.features.saveticker import report_model
    from trader.kernel.session import runner

    path = tmp_path / "synthetic.pdf"
    _document(path, 1)
    _fake_cli(monkeypatch)

    def failed(cmd, **kw):
        msg = json.dumps({"type": "error", "message": reason + " synthetic-private-payload"})
        return subprocess.CompletedProcess(cmd, 1, msg, "")

    monkeypatch.setattr(runner, "run_claude", failed)
    with pytest.raises(report_model.ReportAnalysisError) as err:
        report_model.analyze_pdf(path)
    assert err.value.global_failure and err.value.code == code
    assert "synthetic-private" not in str(err.value)


def test_normal_length_report_charged_once_and_receipted_after_validation(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 31)
    calls = _fake_cli(monkeypatch)
    receipts = []

    class Receipt:
        def read_usage(self, stdout):
            self.used = True

    @contextmanager
    def budget(**metadata):
        assert metadata["model"] == "gpt-6.2-sol"
        for key in ("policy_hash", "input_hash", "prompt_hash", "schema_hash"):
            assert len(metadata[key]) == 64
        r = Receipt()
        yield r
        receipts.append((r.used, r.result_hash))

    checkpoint = tmp_path / "checkpoints"
    result = report_model.analyze_pdf(path, checkpoint_dir=checkpoint, call_budget=budget)
    assert result["page_count"] == 31 and len(calls) == len(receipts) == 1
    assert receipts[0][0] and len(receipts[0][1]) == 64
    assert report_model.analyze_pdf(path, checkpoint_dir=checkpoint, call_budget=budget) == result
    assert len(calls) == len(receipts) == 1


@pytest.mark.parametrize(
    ("source", "quote", "claim"),
    [
        ("수익률 -0.5%", "수익률 -0.5%", "수익률 +0.5%"),
        ("수익률 1.23%", "수익률 12.3%", "수익률 12.3%"),
        ("금리 변화 100bp", "금리 변화 100bp", "금리 변화 100%"),
    ],
)
def test_text_numeric_sign_decimal_and_unit_must_match_source(source, quote, claim):
    from trader.features.saveticker import report_model

    answer = report_model._Batch.model_validate(
        {
            "reviews": [{"page": 1, "complete": True, "visuals": []}],
            "findings": [
                {
                    "kind": "metric",
                    "text": claim,
                    "tickers": [],
                    "evidence": [{"page": 1, "source": "text", "excerpt": quote}],
                }
            ],
        }
    )
    if source != quote:
        with pytest.raises(report_model.ReportAnalysisError, match="근거"):
            report_model._validated(answer, {1: source})
    else:
        result = report_model._validated(answer, {1: source})
        assert source in result[0]["text"] and claim not in result[0]["text"]


def test_fake_mode_does_not_consume_any_real_call_budget(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 1)
    _fake_cli(monkeypatch)
    monkeypatch.setenv("FAKE_CLAUDE", "1")

    def no_charge(**kwargs):
        pytest.fail("실제 CLI를 실행할 수 없는 상태에서 호출 상한을 차감했습니다")

    with pytest.raises(report_model.ReportAnalysisError, match="Codex"):
        report_model.analyze_pdf(path, call_budget=no_charge)


def test_no_evidence_is_terminal_only_after_all_pages(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 2)
    monkeypatch.setattr(report_model, "_BATCH_PAGES", 1)

    def clear_first(a):
        if a["reviews"][0]["page"] == 1:
            a["findings"].clear()

    _fake_cli(monkeypatch, clear_first)
    assert report_model.analyze_pdf(path)["findings"][0]["pages"] == [2]

    def clear_every_page(a):
        a["findings"].clear()
        for review in a["reviews"]:
            review["visuals"].clear()

    checkpoint = tmp_path / "checkpoints"
    calls = _fake_cli(monkeypatch, clear_every_page)
    for _ in range(2):
        with pytest.raises(report_model.ReportAnalysisError) as err:
            report_model.analyze_pdf(path, checkpoint_dir=checkpoint)
        assert err.value.code == "no_evidence"
        assert not err.value.global_failure and not err.value.retryable
    assert len(calls) == 2


def test_us_tickers_need_cased_local_evidence_and_explicit_short_symbols():
    from trader.features.saveticker import report_model

    symbols = ["IT", "ON", "A"]
    assert report_model._confirmed_tickers(symbols, "It was a small gain on Thursday.") == []
    assert report_model._confirmed_tickers(symbols, "IT sector: A FOCUS ON DATA") == []
    assert report_model._confirmed_tickers(symbols, "NYSE: IT / ticker: ON / $A") == symbols

    answer = report_model._Batch.model_validate(
        {
            "reviews": [{"page": 1, "complete": True, "visuals": []}],
            "findings": [
                {
                    "kind": "outlook",
                    "text": "수요 증가",
                    "tickers": ["AMD", "NVDA"],
                    "evidence": [{"page": 1, "source": "text", "excerpt": "AMD demand rose"}],
                }
            ],
        }
    )
    page = {1: "AMD demand rose. Elsewhere, NVDA reduced inventory."}
    assert report_model._validated(answer, page)[0]["tickers"] == ["AMD"]


def test_bad_quotes_and_bad_chart_metrics_do_not_erase_other_verified_work():
    from trader.features.saveticker import report_model

    batch = _answer([1, 2])
    batch["findings"][1]["text"] = "근거 없는 수익률 +999%"
    batch["findings"].append(
        {
            "kind": "risk",
            "text": "잘못 옮긴 근거",
            "tickers": [],
            "evidence": [{"page": 1, "source": "text", "excerpt": "bad quote"}],
        }
    )
    result = report_model._validated(
        report_model._Batch.model_validate(batch), {1: "Synthetic basis 1", 2: ""}
    )
    assert len(result) == 2 and {p for x in result for p in x["pages"]} == {1, 2}
    assert any("빨간 막대" in x["text"] for x in result)
    assert all("999" not in x["text"] and "잘못" not in x["text"] for x in result)


def test_only_unverified_page_reaches_repair_and_receives_its_own_receipt(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 3)
    metadata = []

    @contextmanager
    def budget(**meta):
        metadata.append(meta)
        yield None

    def miss_one(a):
        if len(a["reviews"]) > 1:
            a["reviews"].pop(1)

    calls = _fake_cli(monkeypatch, miss_one)
    out = report_model.analyze_pdf(path, checkpoint_dir=tmp_path / "check", call_budget=budget)
    assert [pages for _, pages in calls] == [[1, 2, 3], [2]]
    assert len(metadata) == 2
    assert metadata[0]["input_hash"] != metadata[1]["input_hash"]
    assert metadata[0]["prompt_hash"] != metadata[1]["prompt_hash"]
    assert {p for f in out["findings"] for p in f["pages"]} == {1, 2, 3}


def test_persistent_bad_page_does_not_restart_verified_pages(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 3)
    directory = tmp_path / "check"

    def bad(a):
        for r in a["reviews"]:
            if r["page"] == 2:
                r["complete"] = False

    failed = _fake_cli(monkeypatch, bad)
    with pytest.raises(report_model.ReportAnalysisError) as error:
        report_model.analyze_pdf(path, checkpoint_dir=directory)
    assert error.value.code == "incomplete_evidence"
    assert [pages for _, pages in failed] == [[1, 2, 3], [2]]
    again = _fake_cli(monkeypatch)
    assert report_model.analyze_pdf(path, checkpoint_dir=directory)["page_count"] == 3
    assert [pages for _, pages in again] == [[2]]


def test_ambiguous_draft_is_split_and_its_singles_checked(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 4)

    def unlocatable(a):
        if len(a["reviews"]) > 1:
            a["reviews"].clear()

    calls = _fake_cli(monkeypatch, unlocatable)
    result = report_model.analyze_pdf(path)
    assert result["page_count"] == 4
    slices = [pages for _, pages in calls]
    assert slices.count([1, 2, 3, 4]) == 1
    assert set(p[0] for p in slices if len(p) == 1) == {1, 2, 3, 4}
    assert len(slices) <= 7


def test_repair_cannot_turn_failed_financial_page_into_no_evidence(tmp_path, monkeypatch):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 2)

    def bad(a):
        if len(a["reviews"]) > 1:
            a["findings"][0]["evidence"][0]["excerpt"] = "잘못된 근거"
        else:
            a["findings"] = []

    _fake_cli(monkeypatch, bad)
    with pytest.raises(report_model.ReportAnalysisError, match="근거"):
        report_model.analyze_pdf(path)


def test_repair_accepts_a_legible_source_discrepancy_as_cited_risk():
    from trader.features.saveticker import report_model

    assert "원문 표기 충돌" in report_model._REPAIR_PROMPT
    value = "예시 지수 100 → 101 ▼"
    report = report_model._Batch.model_validate(
        {
            "reviews": [{"page": 3, "complete": True, "visuals": []}],
            "findings": [
                {
                    "kind": "risk",
                    "text": "표기된 수치와 방향 기호가 서로 다릅니다.",
                    "tickers": [],
                    "evidence": [{"page": 3, "source": "text", "excerpt": value}],
                }
            ],
        }
    )
    assert report_model._validated(report, {3: value}, {3})[0]["kind"] == "risk"


@pytest.mark.parametrize("invalid", [False, True])
def test_repair_resolves_only_the_named_pages_passage_and_checks_numeric_claims(
    tmp_path, monkeypatch, invalid
):
    from trader.features.saveticker import report_model

    path = tmp_path / "synthetic.pdf"
    _document(path, 3)

    def bad_quote(answer):
        answer["findings"][-1]["evidence"][0]["excerpt"] = "합성 오인용"

    def cite(answer, payload):
        assert payload["must_cite_pages"] == [3]
        (page,) = payload["pages"]
        assert page["page"] == 3
        (ref,) = page["passages"]
        note = answer["findings"][0]
        note["evidence"][0]["excerpt"] = "@p1-0001" if invalid else ref
        note["text"] = "합성 수익률 -999%"

    calls = _fake_cli(monkeypatch, bad_quote, repair=cite)
    if invalid:
        with pytest.raises(report_model.ReportAnalysisError, match="근거"):
            report_model.analyze_pdf(path)
    else:
        out = report_model.analyze_pdf(path)
        (verified,) = [f for f in out["findings"] if f["pages"] == [3]]
        assert "999%" not in verified["text"] and "Synthetic basis 3" in verified["text"]
    assert [pages for _, pages in calls] == [[1, 2, 3], [3]]
