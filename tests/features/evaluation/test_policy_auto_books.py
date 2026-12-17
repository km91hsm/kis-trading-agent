"""AI가 고른 당일 전략은 신규 편입에만 적용한다."""

import pytest

from tests.features.evaluation.test_policy_trial import day
from trader.features.evaluation.policy_sim import compare


def _allocation(variant):
    return dict(variant=variant, reason="단기 거래대금", rebuttal="하락 위험 반영")


def test_separate_auto_books_limit_weight_and_force_without_changing_baselines():
    days = [day(0, action="HOLD"), day(1)]
    days[0]["final"][0]["target"] = 115
    baseline = compare(days, "KR")
    days[0]["allocation"] = _allocation("short-half-10-force")
    result = compare(days, "KR")
    for key in ("books", "controls", "pairs"):
        assert result[key] == baseline[key]
    assert len(result["books"]) == 22 and len(result["controls"]) == 4
    rows = {b["id"]: b for b in result["auto_books"]}
    assert len(rows) == 4
    assert not rows["auto-5-pass"]["fills"] and not rows["auto-10-pass"]["fills"]
    assert rows["auto-5-force"]["fills"][0]["qty"] == 25000
    assert rows["auto-10-force"]["fills"][0]["qty"] == 50000
    assert rows["auto-5-force"]["double_cost_return"] < rows["auto-5-force"]["return_pct"]
    assert compare(days, "KR", quant_only=True)["auto_books"] == []


@pytest.mark.parametrize(
    "variant", [None, "A1", "auto-5-force", "mid-quant-10", "short-flat-50-pass"]
)
def test_missing_or_invalid_allocation_cannot_fall_back_to_a_fixed_book(variant):
    days = [day(0), day(1)]
    if variant:
        days[0]["allocation"] = _allocation(variant)
    assert all(not row["fills"] for row in compare(days, "KR")["auto_books"])


def test_ai_can_lower_the_ceiling_or_decline_force():
    days = [day(0, action="HOLD"), day(1), day(2)]
    for d in days:
        d["allocation"] = _allocation("short-flat-5-pass")
    for row in compare(days, "KR")["auto_books"]:
        assert len(row["fills"]) == 1
        assert row["fills"][0]["date"] == days[2]["date"]
        assert row["fills"][0]["qty"] == 50000


def test_daily_switch_preserves_each_lots_original_expiry():
    days = [day(i) for i in range(23)]
    for d in days:
        d["bars"]["Y"] = dict(d["bars"]["X"])
        d["mid"] = ["Y"]
        d["final"][1]["ticker"] = "Y"
    days[0]["allocation"] = _allocation("short-flat-5-pass")
    days[1]["allocation"] = _allocation("mid-flat-5-pass")
    for row in compare(days, "KR")["auto_books"]:
        assert [(r["date"], r["side"], r["ticker"]) for r in row["fills"]] == [
            (days[1]["date"], "BUY", "X"),
            (days[2]["date"], "BUY", "Y"),
            (days[6]["date"], "SELL", "X"),
            (days[22]["date"], "SELL", "Y"),
        ]
