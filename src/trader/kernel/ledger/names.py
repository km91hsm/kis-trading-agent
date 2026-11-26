"""종목 표기: 이름이 있으면 `이름(코드)`, 없으면 코드. 이름은 원장 `ticker_names` → 캐시 JSON
(DART 기업코드 맵·EDGAR 티커 맵) 순으로 찾고, 어떤 경로도 네트워크를 타지 않는다."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from pathlib import Path

logger = logging.getLogger("trader.names")

_CACHE_FILES = (("KR", "dart_corpcode.json", "corp_name"), ("US", "edgar_tickers.json", "name"))


def label(ticker: str, name: str | None) -> str:
    """사용자 대면 종목 표기."""
    return f"{name}({ticker})" if name else ticker


def resolve(conn: sqlite3.Connection, market: str, ticker: str) -> str | None:
    """원장 `ticker_names` 의 종목명(없으면 None). 네트워크를 타지 않는다."""
    row = conn.execute(
        "SELECT name FROM ticker_names WHERE market=? AND ticker=?", (market, ticker)
    ).fetchone()
    return str(row["name"]) if row else None


def load_cache_names(cache_dir: Path) -> dict[tuple[str, str], str]:
    """캐시 JSON 두 개를 직접 읽는다. 만료된 캐시도 이름은 유효하다. 없음·깨짐은 빈 dict."""
    out: dict[tuple[str, str], str] = {}
    for market, fname, key in _CACHE_FILES:
        p = cache_dir / fname
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            table = data.get("map") or {}
        except (OSError, ValueError, AttributeError) as e:
            logger.warning("종목명 캐시를 읽지 못함 %s: %s", p.name, e)
            continue
        for ticker, row in table.items():
            name = str((row or {}).get(key) or "").strip() if isinstance(row, dict) else ""
            if name and name != ticker:
                out[(market, str(ticker))] = name
    return out


def display(conn: sqlite3.Connection | None, cache_dir: Path, market: str, ticker: str) -> str:
    """표시용 라벨(원장 → 캐시 → 코드). 이름은 보조 정보라 원장 잠금·캐시 오류가 호출자를 막지
    않는다 — 어떤 예외도 코드만 돌려준다."""
    try:
        name = resolve(conn, market, ticker) if conn is not None else None
        if not name:
            name = load_cache_names(cache_dir).get((market, ticker))
        return label(ticker, name)
    except Exception as e:  # noqa: BLE001
        logger.debug("종목명 조회 실패 %s %s: %s", market, ticker, e)
        return label(ticker, None)


_KR_CODE = re.compile(r"[0-9]{6}|[A-Z0-9]{6}\.KR")


def kr_ticker_code(ticker: str, *, market: str | None = None) -> str | None:
    """세이브티커 국내 종목 태그를 조회용 코드로 바꾼다."""
    symbol = ticker.strip().upper()
    if _KR_CODE.fullmatch(symbol):
        return symbol.removesuffix(".KR")
    # 국내 원장은 영숫자 종목도 접미사 없이 저장한다. 수집 시장이 확인된 행에서만 복구한다.
    if market == "KR" and re.fullmatch(r"[A-Z0-9]{6}", symbol) and any(c.isdigit() for c in symbol):
        return symbol
    return None


def tickers_by_market(item: dict) -> dict[str, list[str]]:
    """원문 티커를 시장별 조회 코드로 바꾼다. 티커 없는 거시·속보는 두 시장에 싣는다."""
    codes: dict[str, set[str]] = {"KR": set(), "US": set()}
    for value in item.get("tickers") or []:
        ticker = str(value or "").strip().upper()
        if not ticker:
            continue
        if kr_code := kr_ticker_code(ticker, market=item.get("market")):
            codes["KR"].add(kr_code)
        else:
            codes["US"].add(ticker)
    return {m: sorted(ts) for m, ts in codes.items() if ts} or {"KR": [], "US": []}


def official_name_pattern(
    ticker: str | None,
    market: str | None,
    name: str | None,
) -> re.Pattern | None:
    """수집한 전체 공식명만 사용한다. 코드 대체값과 짧은 영문 약칭은 제외한다."""
    if not ticker or market not in ("KR", "US") or not name:
        return None
    name = name.strip()
    if (
        len(name) < 2
        or name.casefold() == ticker.casefold()
        or re.fullmatch(r"[A-Za-z]{1,3}", name)
    ):
        return None
    full_name = r"\s+".join(re.escape(word) for word in name.split())
    # 조사 뒤도 단어 경계여야 '삼성전자우'·'삼성전자서비스' 등이 원주로 들어오지 않는다.
    particles = r"(?:에서는|에서|으로|에게|까지|부터|보다|처럼|[은는이가을를의와과에도만로])?"
    return re.compile(rf"(?<!\w){full_name}{particles}(?!\w)", re.IGNORECASE)


def matches_finding(
    row: dict,
    market: str | None,
    ticker: str | None,
    name_pattern: re.Pattern | None,
) -> bool:
    by_market = tickers_by_market(row)
    if market and market not in by_market:
        return False
    if ticker is None:
        return True
    code = kr_ticker_code(ticker) or ticker.strip().upper()
    if name_pattern and not row.get("tickers"):
        return bool(name_pattern.search(row["text"]))
    markets = [market] if market else by_market
    return any(code in by_market[key] for key in markets)
