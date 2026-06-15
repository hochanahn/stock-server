# -*- coding: utf-8 -*-
"""
종목 브리핑 백엔드 스크래퍼 서버
- 네이버 금융에서 뉴스 / 수급(외국인·기관) / 재무 / 종토방 데이터를 수집해
  앱이 읽을 수 있는 JSON으로 반환합니다.
- Claude API를 대체하므로 토큰 소모가 없습니다.

로컬 실행:
  pip install -r requirements.txt
  uvicorn main:app --reload
  → http://127.0.0.1:8000/api/briefing?query=삼성전자

배포: Render.com 무료 플랜 권장 (아래 안내 참고)
"""

import re
import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="종목 브리핑 스크래퍼")

# 앱(브라우저/웹뷰)에서 호출할 수 있도록 CORS 허용
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Referer": "https://finance.naver.com/",
}


# ──────────────────────────────────────────────
# 1) 종목명 → 종목코드 변환
#    네이버가 검색 주소를 자주 바꾸므로 여러 방법을 순서대로 시도한다.
#    입력이 이미 6자리 숫자(종목코드)면 그대로 사용.
# ──────────────────────────────────────────────
def _try_autocomplete(query: str):
    """네이버 통합검색 자동완성 API"""
    url = "https://ac.stock.naver.com/ac"
    params = {"q": query, "target": "stock,index,marketindicator",
              "where": "stock", "key": query}
    r = requests.get(url, params=params, headers=HEADERS, timeout=10)
    r.raise_for_status()
    data = r.json()
    items = data.get("items", [])
    for it in items:
        # 응답이 리스트들의 묶음 형태인 경우가 있어 평탄화
        seq = it if isinstance(it, list) else [it]
        for row in seq:
            if not isinstance(row, dict):
                continue
            code = row.get("code") or row.get("reutersCode") or row.get("cd")
            name = row.get("name") or row.get("nm")
            typ = (row.get("typeCode") or row.get("typeName") or "")
            if code and re.fullmatch(r"\d{6}", str(code)) and "KOSPI" not in str(typ).upper() + "":
                return str(code), str(name or query)
            if code and re.fullmatch(r"\d{6}", str(code)):
                return str(code), str(name or query)
    return None


def _try_mobile_search(query: str):
    """모바일 stock 검색 API (구버전 fallback)"""
    url = "https://m.stock.naver.com/api/searches/autocomplete"
    r = requests.get(url, params={"query": query}, headers=HEADERS, timeout=10)
    r.raise_for_status()
    data = r.json()
    items = (data.get("result", {}).get("items")
             or data.get("items")
             or data.get("stocks") or [])
    for s in items:
        code = s.get("code") or s.get("itemCode") or s.get("cd")
        name = s.get("name") or s.get("stockName") or s.get("nm")
        if code and re.fullmatch(r"\d{6}", str(code)):
            return str(code), str(name or query)
    return None


def find_stock(query: str):
    q = query.strip()
    # 이미 종목코드를 입력한 경우
    if re.fullmatch(r"\d{6}", q):
        return q, q

    errors = []
    for fn in (_try_autocomplete, _try_mobile_search):
        try:
            result = fn(q)
            if result:
                return result
        except Exception as e:  # noqa: BLE001
            errors.append(f"{fn.__name__}: {e}")

    raise HTTPException(
        404,
        f"'{query}' 종목을 찾지 못했어요. 정확한 종목명 또는 6자리 종목코드(예: 005930)를 입력해 보세요. "
        f"[디버그: {' / '.join(errors) if errors else '검색 결과 없음'}]"
    )


def soup_get(url: str) -> BeautifulSoup:
    r = requests.get(url, headers=HEADERS, timeout=10)
    r.raise_for_status()
    # 네이버 금융 PC 페이지는 euc-kr 인코딩.
    # 페이지가 선언한 charset을 우선 신뢰하고, 없으면 euc-kr로 강제.
    if "finance.naver.com" in url:
        head = r.content[:2048].decode("ascii", errors="ignore").lower()
        if "utf-8" in head:
            r.encoding = "utf-8"
        else:
            r.encoding = "euc-kr"
    else:
        r.encoding = r.apparent_encoding
    return BeautifulSoup(r.content, "html.parser", from_encoding=r.encoding)


def to_num(text: str):
    t = re.sub(r"[,\s%]", "", text or "")
    if t in ("", "-", "N/A"):
        return None
    try:
        return float(t)
    except ValueError:
        return None


# ──────────────────────────────────────────────
# 2) 뉴스 (finance.naver.com/item/news_news.naver)
# ──────────────────────────────────────────────
def get_news(code: str, limit: int = 5):
    soup = soup_get(f"https://finance.naver.com/item/news_news.naver?code={code}")
    items = []
    for a in soup.select("table.type5 td.title a"):
        title = a.get_text(strip=True)
        if title and title not in [i["title"] for i in items]:
            items.append({
                "title": title,
                "link": "https://finance.naver.com" + a.get("href", ""),
            })
        if len(items) >= limit:
            break
    return items


# ──────────────────────────────────────────────
# 3) 수급: 외국인·기관 순매매 (item/frgn.naver)
# ──────────────────────────────────────────────
def get_flow(code: str, days: int = 5):
    soup = soup_get(f"https://finance.naver.com/item/frgn.naver?code={code}")
    rows = []
    for tr in soup.select("table.type2 tr"):
        tds = tr.select("td")
        if len(tds) >= 7 and re.match(r"\d{4}\.\d{2}\.\d{2}", tds[0].get_text(strip=True)):
            rows.append({
                "date": tds[0].get_text(strip=True),
                "close": tds[1].get_text(strip=True),
                "inst": to_num(tds[5].get_text(strip=True)) or 0,   # 기관 순매매량
                "frgn": to_num(tds[6].get_text(strip=True)) or 0,   # 외국인 순매매량
            })
        if len(rows) >= days:
            break

    bullets = []
    if rows:
        f_sum = sum(r["frgn"] for r in rows)
        i_sum = sum(r["inst"] for r in rows)
        f_dir = "순매수" if f_sum > 0 else "순매도"
        i_dir = "순매수" if i_sum > 0 else "순매도"
        bullets.append(f"외국인: 최근 {len(rows)}거래일 누적 {abs(f_sum):,.0f}주 {f_dir}")
        bullets.append(f"기관: 최근 {len(rows)}거래일 누적 {abs(i_sum):,.0f}주 {i_dir}")
        latest = rows[0]
        bullets.append(
            f"최근 거래일({latest['date']}) 외국인 {latest['frgn']:+,.0f}주 · "
            f"기관 {latest['inst']:+,.0f}주"
        )
    else:
        bullets.append("수급 데이터를 불러오지 못했어요 (페이지 구조 변경 가능성).")
    return bullets, rows


# ──────────────────────────────────────────────
# 4) 재무: 기업실적분석 표 (item/main.naver) → 방향 화살표 계산
# ──────────────────────────────────────────────
EASY = {
    "매출액": ("매출(회사가 판 돈 전체)", "제품·서비스가 {dir_word} 팔렸어요"),
    "영업이익": ("영업이익(장사해서 실제 남긴 돈)", "본업에서 남기는 돈이 {dir_word}"),
    "당기순이익": ("순이익(세금까지 내고 최종으로 남은 돈)", "최종적으로 손에 쥔 돈이 {dir_word}"),
    "영업이익률": ("영업이익률(100원 팔면 몇 원 남나)", "수익성이 {dir_word}"),
    "부채비율": ("부채비율(빚이 자본의 몇 %인가)", "빚 부담이 {dir_word}"),
}
DIR_WORD = {
    "상승": {"매출액": "더 많이", "영업이익": "늘었어요", "당기순이익": "늘었어요",
            "영업이익률": "좋아졌어요", "부채비율": "커졌어요"},
    "하락": {"매출액": "덜", "영업이익": "줄었어요", "당기순이익": "줄었어요",
            "영업이익률": "나빠졌어요", "부채비율": "줄었어요(긍정적)"},
    "유지": {"매출액": "비슷하게", "영업이익": "비슷해요", "당기순이익": "비슷해요",
            "영업이익률": "비슷해요", "부채비율": "비슷해요"},
}


def get_finance(code: str):
    soup = soup_get(f"https://finance.naver.com/item/main.naver?code={code}")

    # 네이버가 표 위치를 바꿔도 견디도록, 페이지의 모든 표를 훑어
    # th 라벨이 우리가 찾는 항목(매출액/영업이익 등)과 일치하는 행을 수집.
    rows_out = []
    seen = set()
    for tr in soup.select("table tr"):
        th = tr.select_one("th")
        if not th:
            continue
        label = re.sub(r"\(.*?\)|\s", "", th.get_text(strip=True))
        # 라벨 정규화 (당기순이익/순이익 등 변형 흡수)
        matched = None
        for key in EASY:
            if key in label or label in key:
                matched = key
                break
        if not matched or matched in seen:
            continue
        vals = [to_num(td.get_text(strip=True)) for td in tr.select("td")]
        vals = [v for v in vals if v is not None]
        if len(vals) < 2:
            continue
        seen.add(matched)
        prev, latest = vals[-2], vals[-1]
        change = 0 if prev == 0 else (latest - prev) / abs(prev)
        if change > 0.03:
            direction = "상승"
        elif change < -0.03:
            direction = "하락"
        else:
            direction = "유지"
        item_name, desc_tpl = EASY[matched]
        desc = desc_tpl.format(dir_word=DIR_WORD[direction][matched])
        rows_out.append({
            "item": item_name,
            "direction": direction,
            "desc": f"{desc} (직전 {prev:,.0f} → 최근 {latest:,.0f})",
        })

    summary = ""
    by = {r["item"].split("(")[0]: r["direction"] for r in rows_out}
    if by.get("매출") == "상승" and by.get("영업이익") == "상승":
        summary = "매출도 늘고 남기는 돈도 늘어나는, 장사가 잘 되는 흐름이에요."
    elif by.get("매출") == "상승" and by.get("영업이익") == "하락":
        summary = "많이 팔지만 남는 게 줄고 있어요. 비용 부담을 살펴볼 시점."
    elif by.get("매출") == "하락":
        summary = "매출 자체가 줄고 있어 본업 회복 여부가 관건이에요."
    elif rows_out:
        summary = "큰 변동 없이 안정적으로 유지되는 모습이에요."
    else:
        summary = "재무표를 읽지 못했어요(페이지 구조 변경). 네이버 금융에서 직접 확인해 주세요."
    return rows_out, summary


# ──────────────────────────────────────────────
# 5) 종토방 최신 글 (투자자 반응 대체)
# ──────────────────────────────────────────────
def get_board(code: str, limit: int = 5):
    soup = soup_get(f"https://finance.naver.com/item/board.naver?code={code}")
    titles = []
    for a in soup.select("table.type2 td.title a"):
        t = a.get("title") or a.get_text(strip=True)
        if t and t not in titles:
            titles.append(t)
        if len(titles) >= limit:
            break
    return titles


# ──────────────────────────────────────────────
# 메인 엔드포인트
# ──────────────────────────────────────────────
@app.get("/api/briefing")
def briefing(query: str):
    code, name = find_stock(query)
    news = get_news(code)
    flow_bullets, flow_rows = get_flow(code)
    fin_rows, fin_summary = get_finance(code)
    board = get_board(code)

    # 핵심 요약 (템플릿 기반)
    summary = []
    if flow_rows:
        summary.append(f"최근 종가 {flow_rows[0]['close']}원 ({flow_rows[0]['date']} 기준)")
    summary += flow_bullets[:2]
    if news:
        summary.append(f"최신 뉴스: {news[0]['title']}")

    return {
        "target": f"{name} ({code})",
        "summary": summary,
        "social": board,            # 종토방 최신 글 제목
        "news": news,
        "flow": flow_bullets,
        "finance": {"rows": fin_rows, "summary": fin_summary},
    }


@app.get("/")
def health():
    return {"status": "ok", "usage": "/api/briefing?query=삼성전자"}
