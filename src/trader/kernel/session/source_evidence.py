"""원문 인용과 수치·종목 표기의 일치 여부를 검증한다."""

import re
import unicodedata
from decimal import Decimal

_QUANTITY = re.compile(
    r"(?:(?P<sign>[+-])\s*)?(?:(?P<currency>US\$|USD|KRW|EUR|JPY|[$₩€¥])\s*)?"
    r"(?P<number>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*"
    r"(?P<unit>percentage\s+points?|percent(?:age)?|basis\s+points?|"
    r"퍼센트포인트|퍼센트|%\s*(?:포인트|pts?|p)|%|‰|bps?|pp|"
    r"(?:십억|백만|천만|조|억|만|천)\s*(?:달러|원|주)?|달러|원|유로|엔|배|주|"
    r"(?:trillion|billion|million|thousand|tn|bn|mn|mln|[kmb])\b(?:\s+(?:dollars?|euros?|shares?))?|"
    r"dollars?|euros?|shares?|USD|KRW|EUR|JPY|[$₩€¥])?",
    re.IGNORECASE,
)
_UNITS = {
    **dict.fromkeys(("bps", "basispoint", "basispoints"), "bp"),
    **dict.fromkeys(
        ("pp", "%pt", "%pts", "%포인트", "퍼센트포인트", "percentagepoint", "percentagepoints"),
        "%p",
    ),
    **dict.fromkeys(("percent", "percentage", "퍼센트"), "%"),
    **dict.fromkeys(("$", "us$", "달러"), "usd"),
    **dict.fromkeys(("₩", "원"), "krw"),
    **dict.fromkeys(("€", "유로"), "eur"),
    **dict.fromkeys(("¥", "엔"), "jpy"),
}


def _notation(text):
    return unicodedata.normalize("NFKC", text).translate(str.maketrans("−﹣–", "---"))


def _quantity(match):
    sign = "-" if match["sign"] == "-" else ""
    value = Decimal(match["number"].replace(",", ""))
    # 정수·소수 표기와 천 단위 쉼표만 통일하고, 부호·단위·자릿수는 보존한다.
    number = format(value, "f")
    if "." in number:
        number = number.rstrip("0").rstrip(".")
    units = ["".join((match[key] or "").casefold().split()) for key in ("currency", "unit")]
    return sign + number + "".join(_UNITS.get(unit, unit) for unit in units)


def _normalized(text):
    # 수치 경계를 보존해 0.5가 -0.5나 10.5의 부분 문자열이 되지 않게 한다.
    marked = _QUANTITY.sub(lambda m: "【" + _quantity(m) + "】", _notation(text))
    return "".join(c for c in marked.casefold() if c.isalnum() or c in "【】.-%‰")


def supports_excerpt(excerpt, page):
    # PDF 텍스트층의 자간·구두점·줄바꿈과 생략 부호 표기 차이를 허용한다.
    content = _normalized(page)
    fragments = [_normalized(f) for f in re.split(r"(?:…+|\.{2,})", excerpt)]
    cursor = 0
    for fragment in filter(None, fragments):
        start = content.find(fragment, cursor)
        if start < 0:
            return False
        cursor = start + len(fragment)
    return cursor > 0


def quantities(text):
    return {_quantity(m) for m in _QUANTITY.finditer(_notation(text))}


def _quantity_spans(text):
    # 단위가 없을 때 정규식이 소비한 뒷공백은 경계 검사에서 제외한다.
    for token in _QUANTITY.finditer(text):
        yield token.start(), token.end("unit" if token["unit"] else "number")


def split_source(body: str, limit: int):
    """원문을 순서대로 나누되 수치와 그 부호·통화·단위를 같은 조각에 둔다."""
    if limit < 1:
        raise ValueError("원문 구간 길이는 양수여야 합니다")
    if len(body) <= limit:
        if body:
            yield body
        return
    # ㈜처럼 정규화로 길이가 바뀌는 문자는 원문 좌표를 유지한다. 반환값은 원문 그대로다.
    folded = body.translate(
        {ord(c): value for c in set(body) if not c.isascii() and len(value := _notation(c)) == 1}
    )
    numbers = _quantity_spans(folded)
    token = next(numbers, None)
    start = 0
    while start < len(body):
        end = min(start + limit, len(body))
        if end < len(body):
            # 문단·단어 경계가 있으면 그곳에서 나누고 공백도 한쪽 조각에 남긴다.
            lower = start + limit // 2
            boundary = body.rfind("\n", lower, end)
            if boundary < 0:
                boundary = body.rfind(" ", lower, end)
            if boundary >= lower:
                end = boundary + 1
            while token and token[1] <= end:
                token = next(numbers, None)
            if token and token[0] < end < token[1]:
                # 공백 자체가 숫자와 단위 사이일 수도 있다.
                end = token[0] if token[0] > start else min(start + limit, token[1])
        yield body[start:end]
        start = end


def source_passages(body: str, prefix: str) -> dict[str, str]:
    """기사 구간이나 PDF 페이지 안에서만 유효한 인용 번호를 붙인다."""
    return {f"{prefix}-{i:04d}": span for i, span in enumerate(split_source(body, 240), 1)}


def confirmed_tickers(tickers, sources):
    result = []
    for ticker in dict.fromkeys(t.upper() for t in tickers):
        if not re.fullmatch(r"[0-9]{6}|[A-Z0-9]{6}\.KR|[A-Z]{1,8}(?:[.\-/][A-Z0-9]{1,4})?", ticker):
            continue
        symbol = re.escape(ticker.removesuffix(".KR"))
        exact = rf"(?<![A-Za-z0-9]){symbol}(?![A-Za-z0-9])"
        if len(ticker) <= 2 or ticker in {"ALL", "FOR", "NOW", "ARE", "CAN", "ANY", "LOW", "NEW"}:
            label = r"(?i:NASDAQ|NYSE(?:ARCA)?|AMEX|OTC|ticker|symbol|티커|종목코드|심볼)"
            exact = rf"(?:\$|(?<![A-Za-z]){label}\s*[:：=]?\s*){exact}|{exact} US Equity"
        if re.search(exact, sources):
            result.append(ticker)
    return result


def continuous_quote(body: str, excerpt: str) -> str | None:
    """줄바꿈 차이를 허용하되 실제 연속 문자열을 돌려준다. 잘린 부호·수치·단위는 거부한다."""
    words = excerpt.strip().split()
    if not words or len(excerpt) > 360:
        return None
    pattern = r"\s+".join(re.escape(word) for word in words)
    for hit in re.finditer(pattern, body):
        quote = hit.group()
        if not quantities(quote):
            return quote
        # 경계 밖의 부호·소수·단위만 함께 검사한다. 반복되는 짧은 인용마다 전문을 재탐색하지 않는다.
        left = _notation(body[max(0, hit.start() - 48) : hit.start()])
        right = _notation(body[hit.end() : hit.end() + 48])
        value = _notation(quote)
        begin, end = len(left), len(left) + len(value)
        # 001234와 1234처럼 산술값이 같아도 인용에서는 원문의 모든 자릿수가 필요하다.
        if not any(
            lo < begin < hi or lo < end < hi for lo, hi in _quantity_spans(left + value + right)
        ):
            return quote
    return None
