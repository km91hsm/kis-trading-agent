"""ingest 웹 자원: 시장 뉴스 저장소·공시 조회(토큰 없음)와 '읽은 기사 붙여 넣기'(토큰).

- `GET /news?market=&hours=48&limit=100[&ticker=]` → `news_store.recent`의 목록 행
  (`id, market, source, query, title, url, published_at, received_at, summary, lang, tickers[]`).
  세이브티커 묶음 기사는 그 시점에 확인된 대표 제목을 표시한다.
  촉매·테마 라벨은 scan 소유라 scan 의 `GET /news/labels?ids=` 가 따로 낸다(프런트가 합친다).
- `GET /news/events?market=&hours=72&limit=100` → 공시(`query='disclosure'`, severity 포함).
- `GET /news/{id}/content?market=` → 저장된 본문 또는 원장 발췌, 유효한 원문 링크.
- `GET /news/manual?market=`·`POST /news/manual {market, text, url?}` → 시장 공통 수동 입력
  (`manual_inputs.read_market`/`append_market`, `state/manual_inputs/_market_<시장>.md`).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from trader.features.ingest import macro_view, manual_inputs, news_store
from trader.features.saveticker.api import home as saveticker_home
from trader.features.saveticker.api import news_revision, read_group_headlines, read_news_article
from trader.kernel.registry.types import SseKey
from trader.kernel.web.auth import (
    is_direct_local,
    require_direct_local,
    require_same_origin,
    require_token,
)

router = APIRouter(prefix="/news", tags=["news"])
macro_router = APIRouter(prefix="/macro", tags=["macro"])
ROUTERS = (router, macro_router)
WRITE = [Depends(require_token), Depends(require_same_origin)]


def _market(value: str | None) -> str:
    if value not in ("KR", "US"):
        raise HTTPException(status_code=400, detail=f"시장은 KR 또는 US: {value!r}")
    return value


@macro_router.get("")
def macro_overview(request: Request, market: str = Query("KR")) -> dict:
    """최근 저장된 입력의 매크로 관측값. GET은 외부 수집이나 키 읽기를 하지 않는다."""
    m = _market(market)
    deps = request.app.state.deps
    return macro_view.overview(deps.state, m, now=deps.now())


@router.get("")
def list_news(
    request: Request,
    market: str = Query("KR"),
    hours: int = Query(48, ge=1, le=24 * 30),
    limit: int = Query(100, ge=1, le=500),
    ticker: str | None = None,
    source: Literal["saveticker", "naver", "google_rss", "disclosure"] | None = None,
) -> dict:
    """최근 뉴스. `source` 는 출처 묶음(세이브티커·네이버·구글·공시) — 수가 많은 출처에 다른
    출처가 최신 limit 건에서 밀리지 않게 따로 본다."""
    m = _market(market)
    deps = request.app.state.deps
    now = deps.now()
    with closing(deps.conn_factory()) as conn:
        items = news_store.recent(
            conn, m, asof=now, hours=hours, limit=limit, ticker=ticker, source=source
        )
        total = news_store.count(conn, m)
    headlines = read_group_headlines(items, asof=now)
    for item in items:
        if item["id"] in headlines:
            item["title"] = headlines[item["id"]]
    return {"market": m, "hours": hours, "total": total, "asof": now.isoformat(), "items": items}


@router.get("/fulltext")
def fulltext_library(request: Request, market: str = "KR", ticker: str | None = None) -> dict:
    """전체 출처의 본문 확보 현황과 선택 시장·종목의 판독 근거를 조회한다."""
    from trader.features.ingest.fulltext import analysis_root
    from trader.features.ingest.news_analysis_store import analyzed_news, news_analysis_status
    from trader.features.ingest.settings import load_sources

    m = _market(market)
    since = load_sources().news.fulltext_from
    if since is None:
        return {"since": None, "counts": None, "items": []}
    root = analysis_root()
    return {
        "since": since.isoformat(),
        "local_body": is_direct_local(request),
        "counts": news_analysis_status(root, since=since),
        "items": analyzed_news(root, since=since, market=m, ticker=ticker,
                               asof=request.app.state.deps.now(), limit=30),
    }


@router.get("/fulltext/{sha256}/body", dependencies=[Depends(require_direct_local)])
def fulltext_body(request: Request, sha256: str) -> PlainTextResponse:
    """이 PC에서 분석 당시 읽은 기사 본문을 텍스트로 연다."""
    from trader.features.ingest.fulltext import analysis_root
    from trader.features.ingest.news_analysis_store import analyzed_body
    from trader.features.ingest.settings import load_sources

    since = load_sources().news.fulltext_from
    text = analyzed_body(analysis_root(), since=since, asof=request.app.state.deps.now(),
                         sha256=sha256) if since else None
    if text is None:
        raise HTTPException(404, "분석한 기사 본문을 찾을 수 없습니다")
    return PlainTextResponse(text, headers={"Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff", "Cross-Origin-Resource-Policy": "same-origin"})
def _article_link(url: str | None, *, saveticker: bool) -> tuple[str | None, str | None]:
    """원문 URL과 세이브티커 멱등 저장에 쓰는 합성 ID를 구분한다."""
    if not url:
        return None, None
    try:
        link = urlsplit(url)
    except ValueError:
        return None, None
    if link.scheme not in {"http", "https"} or not link.hostname or link.username or link.password:
        return None, None
    if (
        saveticker
        and link.hostname in {"saveticker.com", "www.saveticker.com"}
        and link.path.rstrip("/") == "/news"
        and not link.query
    ):
        return None, link.fragment or None
    return url, None


@router.get("/{news_id}/content")
def news_content(
    request: Request, news_id: int = Path(gt=0, le=2**63 - 1), market: str = Query("KR")
) -> dict:
    """목록에서 선택한 기사 하나의 저장된 내용을 읽는다."""
    m = _market(market)
    deps = request.app.state.deps
    now = deps.now()
    stamp = now.astimezone(UTC).isoformat()
    with closing(deps.conn_factory()) as conn:
        row = conn.execute(
            "SELECT source,query,title,url,summary FROM news_items WHERE id=? AND market=? "
            "AND received_at<=? AND COALESCE(published_at, received_at)<=?",
            (news_id, m, stamp, stamp),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="뉴스를 찾을 수 없습니다")

    saveticker = row["source"].startswith("saveticker:")
    url, item_id = _article_link(row["url"], saveticker=saveticker)
    article = None
    if saveticker and row["query"] == "news_all":
        try:
            article = read_news_article(
                saveticker_home(),
                asof=now,
                publisher=row["source"].split(":", 1)[1],
                title=row["title"],
                item_id=item_id,
            )
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail="수집 DB를 읽을 수 없습니다") from exc
    if article and article.source_url:
        url = _article_link(article.source_url, saveticker=True)[0] or url
    if article and article.detail_status == "ok" and article.body.strip():
        return {"kind": "body", "text": article.body, "url": url}
    if row["summary"] and row["summary"].strip():
        return {"kind": "summary", "text": row["summary"], "url": url}
    kind = "headline" if article and article.detail_status == "ok" else "unavailable"
    return {"kind": kind, "text": None, "url": url}


@router.get("/events")
def news_events(
    request: Request,
    market: str,
    hours: int = Query(72, ge=1, le=24 * 30),
    limit: int = Query(100, ge=1, le=500),
) -> dict:
    """최근 공시(DART·EDGAR, 중요도 severity 포함). asof 뒤에 발행·수신된 항목은 보이지 않는다.
    거시 지표는 원장에 남지 않아(세션 입력 체크포인트에만 있다) 여기서 내지 않는다."""
    m = _market(market)
    deps = request.app.state.deps
    now = deps.now().astimezone(UTC)
    since = (now - timedelta(hours=hours)).isoformat()
    with closing(deps.conn_factory()) as conn:
        rows = conn.execute(
            "SELECT id, source, title, url, published_at, received_at, severity, tickers_json "
            "FROM news_items WHERE market=? AND query='disclosure' AND received_at <= ? "
            "AND COALESCE(published_at, received_at) <= ? "
            "AND COALESCE(published_at, received_at) >= ? "
            "ORDER BY COALESCE(published_at, received_at) DESC, id DESC LIMIT ?",
            (m, now.isoformat(), now.isoformat(), since, limit),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tickers"] = json.loads(d.pop("tickers_json") or "[]")
        out.append(d)
    return {"market": m, "hours": hours, "asof": now.isoformat(), "disclosures": out}


class ManualBody(BaseModel):
    """'읽은 기사 붙여 넣기': 첫 줄이 제목, 나머지가 메모."""

    model_config = ConfigDict(extra="forbid")

    market: Literal["KR", "US"]
    text: str = Field(max_length=4000)
    url: str = ""


@router.get("/manual")
def manual_list(request: Request, market: str) -> dict:
    """시장 공통 수동 입력 목록(최신 순). 종목별 파일은 포함하지 않는다."""
    m = _market(market)
    deps = request.app.state.deps
    return {"market": m, "items": manual_inputs.read_market(m, state=deps.state)}


@router.post("/manual", dependencies=WRITE)
def manual_add(request: Request, body: ManualBody) -> dict:
    deps = request.app.state.deps
    title, _, note = body.text.strip().partition("\n")
    try:
        return manual_inputs.append_market(
            body.market, title=title, url=body.url, note=note, now=deps.now(), state=deps.state
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


def _news_fp(deps: Any) -> str:
    """뉴스 저장소 건수·최대 ID와 세이브티커 목록의 마지막 관측 리비전."""
    with closing(deps.conn_factory()) as conn:
        row = conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM news_items").fetchone()
    return f"{row[0]}:{row[1]}:{news_revision(asof=deps.now())}"


SSE_KEYS = (SseKey("news", _news_fp),)
