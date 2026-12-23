"""나만의 대시보드 사이트 서버.

http://localhost:8080 (같은 와이파이의 폰: http://PC주소:8080)
  /             화면 (index.html)
  /data/*.json  시세·신고가·매크로·뉴스·추정치·국장(차트·공시)·종목 JSON (GitHub Pages와 같은 주소)
"""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
PORT = 8080
PREFIX = "/diamond_rong"
SITE = "https://jhmin401.github.io" + PREFIX
CACHE_SEC = 60

# (구역, 이름, 야후 심볼)
SYMBOLS = {
    "kr_index": [("코스피", "^KS11"), ("코스닥", "^KQ11"), ("원/달러", "KRW=X")],
    "us_index": [("S&P 500", "^GSPC"), ("나스닥", "^IXIC"), ("다우", "^DJI"),
                 ("필라델피아 반도체", "^SOX"), ("나스닥 선물", "NQ=F"), ("VIX 공포지수", "^VIX")],
}

_cache = {"at": 0, "data": None}


def fetch(name, symbol):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{urllib.parse.quote(symbol)}?range=1d&interval=5m")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            res = json.loads(r.read())["chart"]["result"][0]
        meta = res["meta"]
        price = meta["regularMarketPrice"]
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        closes = [c for c in (res.get("indicators", {}).get("quote", [{}])[0].get("close") or []) if c]
        period = dict(meta.get("currentTradingPeriod", {}).get("regular", {}))
        if symbol in ("^KS11", "^KQ11") and period.get("end"):
            period["end"] += 1800  # 야후는 15:00으로 주지만 국장은 15:30 마감
        return {
            "name": name, "symbol": symbol, "price": price, "prev": prev,
            "change": price - prev if prev else None,
            "pct": (price / prev - 1) * 100 if prev else None,
            "currency": meta.get("currency"),
            "spark": closes[::3],  # 15분 간격으로 줄이기
            "time": meta.get("regularMarketTime"),
            "open": period.get("start"), "close": period.get("end"),
        }
    except Exception as e:
        return {"name": name, "symbol": symbol, "error": str(e)}


def market():
    if _cache["data"] and time.time() - _cache["at"] < CACHE_SEC:
        return _cache["data"]
    jobs = [(g, n, s) for g, items in SYMBOLS.items() for n, s in items]
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda j: fetch(j[1], j[2]), jobs))
    data = {g: [] for g in SYMBOLS}
    for (g, _, _), r in zip(jobs, results):
        data[g].append(r)
    data["updated"] = int(time.time())
    _cache.update(at=time.time(), data=data)
    return data


_high_cache = {"at": 0, "data": None}


def new_highs():
    """오늘 52주 신고가를 찍은 국내 종목 (네이버 증권)."""
    if _high_cache["data"] and time.time() - _high_cache["at"] < CACHE_SEC:
        return _high_cache["data"]
    # startIdx로 넘기는 방식이 불규칙해서 한 번에 넉넉히 받는다
    url = ("https://stock.naver.com/api/domestic/market/stock/default?tradeType=KRX"
           "&marketType=ALL&orderType=high52week&startIdx=0&pageSize=1000")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        items = json.loads(r.read())

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    stocks = [{
        "name": it["itemname"], "code": it["itemcode"],
        "market": "코스피" if it.get("sosok") == "0" else "코스닥",
        "price": num(it.get("nowPrice")), "pct": num(it.get("prevChangeRate")),
        "change": num(it.get("prevChangePrice")), "high": num(it.get("highPrice")),
        "high52": num(it.get("week52HighPrice")), "amount": num(it.get("tradeAmount")),
        "cap": num(it.get("marketSum")),
    } for it in items]
    # upDownGb 4(하한)·5(하락)인데 변동폭이 양수로 오면 부호를 맞춘다
    signs = {it["itemcode"]: it.get("upDownGb") for it in items}
    for s in stocks:
        if signs.get(s["code"]) in ("4", "5") and s["change"] and s["change"] > 0:
            s["change"] = -s["change"]
            if s["pct"] and s["pct"] > 0:
                s["pct"] = -s["pct"]
    stocks.sort(key=lambda s: s["pct"] or 0, reverse=True)
    data = {"stocks": stocks, "updated": int(time.time())}
    _high_cache.update(at=time.time(), data=data)
    return data


def get(url, data=None, timeout=20, tries=2):
    """GET/POST 한 번. 시간 초과 같은 일시적 오류면 한 번 더 시도한다."""
    body = urllib.parse.urlencode(data).encode() if data else None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception:
            if k == tries - 1:
                raise
            time.sleep(1.5)


def safe(fn, *a, label=""):
    """한 부분이 실패해도 나머지는 살리도록: 실패하면 None을 돌려주고 로그만 남긴다."""
    try:
        return fn(*a)
    except Exception as e:
        print(f"  {label or fn.__name__}: 실패 {e}")
        return None


_stocks_cache = {"at": 0, "data": None}


def stocks():
    """국장 전 종목 (종목검색용). 한 종목 = [코드, 이름, 시장(0 코스피·1 코스닥), 현재가, 등락률,
    시총(억), 거래대금(억), PER, PBR, 52주 최고, 52주 최저, 외국인 비율]."""
    if _stocks_cache["data"] and time.time() - _stocks_cache["at"] < CACHE_SEC:
        return _stocks_cache["data"]
    items = json.loads(get("https://stock.naver.com/api/domestic/market/stock/default?tradeType=KRX"
                           "&marketType=ALL&orderType=marketSum&startIdx=0&pageSize=5000"))

    def f(v, nd=2):
        try:
            return round(float(v), nd)
        except (TypeError, ValueError):
            return None

    rows = []
    for it in items:
        if it.get("sosok") not in ("0", "1"):
            continue  # 코넥스 제외
        pct = f(it.get("prevChangeRate"))
        if it.get("upDownGb") in ("4", "5") and pct and pct > 0:
            pct = -pct
        cap, amt = f(it.get("marketSum"), 0), f(it.get("tradeAmount"), 0)
        rows.append([it["itemcode"], it["itemname"], int(it["sosok"]), f(it.get("nowPrice"), 0), pct,
                     round(cap / 1e8) if cap else None, round(amt / 1e8) if amt else None,
                     f(it.get("per")), f(it.get("pbr")), f(it.get("week52HighPrice"), 0),
                     f(it.get("week52LowPrice"), 0), f(it.get("frgnHoldRate"))])
    data = {"rows": rows, "updated": int(time.time())}
    _stocks_cache.update(at=time.time(), data=data)
    return data


def yahoo_points(symbol, rng, interval):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
           f"?range={rng}&interval={interval}")
    res = json.loads(get(url))["chart"]["result"][0]
    closes = res["indicators"]["quote"][0]["close"]
    pts = [(t, round(c, 2)) for t, c in zip(res.get("timestamp") or [], closes) if c is not None]
    return pts, res["meta"].get("chartPreviousClose")


def index_chart(symbol):
    """지수 차트: 당일 5분봉(한국시간 HH:MM)과 1년 일봉(YYYY-MM-DD)."""
    kst = lambda t, fmt: time.strftime(fmt, time.gmtime(t + 9 * 3600))
    day, prev = yahoo_points(symbol, "1d", "5m")
    year, _ = yahoo_points(symbol, "1y", "1d")
    return {"prev": prev, "day": [(kst(t, "%H:%M"), v) for t, v in day],
            "year": [(kst(t, "%Y-%m-%d"), v) for t, v in year]}


# 공시 분류 (제목에 이 말이 들어가면)
DISC_CATS = [
    ("실적", ("잠정)실적", "잠정실적", "결산실적", "매출액또는손익구조")),
    ("계약", ("공급계약", "단일판매", "수주")),
    ("주주환원", ("자기주식", "배당", "소각", "무상증자")),
    ("자금조달", ("유상증자", "전환사채", "신주인수권", "교환사채", "사채권")),
    ("지분", ("대량보유", "임원ㆍ주요주주", "최대주주")),
]


def dart_day(day):
    """DART '오늘의 공시'에서 그날 유가·코스닥 공시를 모두 가져온다 (최신순)."""
    import html as htmllib
    import re
    out = []
    for group, mkt in (("Y", "코스피"), ("K", "코스닥")):
        for page in range(1, 20):
            h = get("https://dart.fss.or.kr/dsac001/search.ax", {
                "currentPage": page, "maxResults": 100, "maxLinks": 10, "pageGrouping": group,
                "mdayCnt": 0, "selectDate": day.replace("-", ".")}).decode("utf-8")
            rows = re.findall(r"<tr>(.*?)</tr>", h, re.S)
            got = 0
            for r in rows:
                m = re.search(r"openReportViewer\('(\d+)'\)[^>]*>(.*?)</a>", r, re.S)
                if not m:
                    continue
                cells = re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)
                text = lambda s: re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", s))).strip()
                corp = re.search(r"openCorpInfoNew[^>]*>(.*?)</a>", r, re.S)
                title = text(m.group(2))
                out.append({"t": text(cells[0]), "m": mkt, "nm": text(corp.group(1)) if corp else "",
                            "title": title, "id": m.group(1),
                            "cat": next((c for c, kws in DISC_CATS if any(k in title for k in kws)), "기타")})
                got += 1
            total = re.search(r'id="totalCnt" value="(\d+)"', h)
            if got < 100 or (total and page * 100 >= int(total.group(1))):
                break
    out.sort(key=lambda d: (d["t"], d["id"]), reverse=True)
    return out


def naver_api(path):
    return json.loads(get("https://m.stock.naver.com/api" + path))


def signed(v):
    try:
        return int(str(v).replace(",", "").replace("+", ""))
    except (TypeError, ValueError):
        return None


FLOW_DAYS = 20


def kr_flows(dates):
    """코스피·코스닥 투자자별 순매수(억원) 최근 거래일들과 오늘 프로그램 매매."""
    jobs = [(mk, d) for mk in ("KOSPI", "KOSDAQ") for d in dates]

    def one(j):
        try:
            r = naver_api(f"/index/{j[0]}/trend?bizdate={j[1].replace('-', '')}")
            return j, {"d": j[1], "ind": signed(r.get("personalValue")), "frg": signed(r.get("foreignValue")),
                       "inst": signed(r.get("institutionalValue")), "bd": r.get("bizdate")}
        except Exception:
            return j, None

    def program(mk):
        try:
            p = naver_api(f"/index/{mk}/integration").get("programTrendInfo") or {}
            return {"d": p.get("bizdate"), "arb": signed(p.get("indexDifferenceReal")),
                    "nonarb": signed(p.get("indexBiDifferenceReal")), "total": signed(p.get("indexTotalReal"))}
        except Exception:
            return None

    with ThreadPoolExecutor(10) as ex:
        res = list(ex.map(one, jobs))
        prog = dict(zip(("kospi", "kosdaq"), ex.map(program, ("KOSPI", "KOSDAQ"))))
    out = {"kospi": [], "kosdaq": [], "program": prog}
    for (mk, d), r in res:
        # 요청한 날짜와 다른 날 값이 오거나(아직 집계 전) 모두 0이면(휴장) 뺀다
        if not r or r["bd"] != d.replace("-", "") or not any(r[k] for k in ("ind", "frg", "inst")):
            continue
        del r["bd"]
        out[mk.lower()].append(r)
    return out


def kr_sectors():
    """네이버 업종별 등락과 업종에 속한 종목 [코드, 이름, 시장(0·1), 등락률, 시총(억)]."""
    groups = naver_api("/stocks/industry?page=1&pageSize=100")["groups"]
    jobs = [(g["no"], p) for g in groups for p in range(1, (g["totalCount"] - 1) // 100 + 2)]

    def one(j):
        try:
            return j[0], naver_api(f"/stocks/industry/{j[0]}?page={j[1]}&pageSize=100")["stocks"]
        except Exception:
            return j[0], []

    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(one, jobs))
    members = {}
    for no, stocks in res:
        for it in stocks:
            if it.get("stockEndType") != "stock" or it.get("sosok") not in ("0", "1"):
                continue
            try:
                pct = float(it.get("fluctuationsRatio"))
            except (TypeError, ValueError):
                pct = None
            members.setdefault(no, []).append([it["itemCode"], it["stockName"], int(it["sosok"]), pct, signed(it.get("marketValue"))])
    out = []
    for g in groups:
        ms = sorted(members.get(g["no"], []), key=lambda m: -(m[4] or 0))
        try:
            pct = float(g["changeRate"])
        except (TypeError, ValueError):
            pct = None
        out.append({"no": g["no"], "nm": g["name"], "pct": pct, "up": g.get("riseCount"), "dn": g.get("fallCount"),
                    "fl": g.get("steadyCount"), "cap": sum(m[4] or 0 for m in ms), "stocks": ms})
    out.sort(key=lambda x: -(x["pct"] or 0))
    return out


def kr_board():
    """국장 탭: 코스피·코스닥 차트, 투자자별 수급, 업종별 등락, 오늘의 공시."""
    def recent_disc():
        # 주말·휴일이면 공시가 있는 가장 최근 날로
        for back in range(0, 5):
            day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 9 * 3600 - back * 86400))
            items = dart_day(day)
            if items:
                return {"day": day, "items": items}
        return {"day": None, "items": []}

    with ThreadPoolExecutor(4) as ex:
        sectors = ex.submit(safe, kr_sectors)
        disc = ex.submit(safe, recent_disc, label="공시")
        charts = dict(zip(["kospi", "kosdaq"], ex.map(lambda s: safe(index_chart, s, label=s), ["^KS11", "^KQ11"])))
        # 수급은 코스피 일봉에 나온 최근 거래일들로 묻는다 (차트가 실패하면 최근 평일들로)
        if charts["kospi"]:
            dates = [d for d, _ in charts["kospi"]["year"]][-FLOW_DAYS:]
        else:
            now = time.time() + 9 * 3600
            dates = sorted({time.strftime("%Y-%m-%d", time.gmtime(now - k * 86400)) for k in range(40)
                            if time.gmtime(now - k * 86400).tm_wday < 5})[-FLOW_DAYS:]
        flows = ex.submit(safe, kr_flows, dates)
        data = {"charts": charts, "disc": disc.result() or {"day": None, "items": [], "error": "실패"},
                "flows": flows.result(), "sectors": sectors.result(), "updated": int(time.time())}
    return data



# ---------------- 미장 탭 ----------------
# SEC는 자동 접속에 도구 이름을 밝힌 User-Agent를 요구한다
SEC_UA = "personal-market-dashboard/1.0"
NASDAQ_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36", "Accept": "application/json"}


def get_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def us_time(t, fmt):
    """유닉스 시각 → 한국시간 문자열."""
    return time.strftime(fmt, time.gmtime(t + 9 * 3600))


def us_index_chart(symbol):
    """미국 지수 차트: 당일 5분(한국시간, 정규장 전체 칸 포함)과 1년 일봉."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
           "?range=1d&interval=5m")
    res = json.loads(get(url))["chart"]["result"][0]
    meta = res["meta"]
    closes = res["indicators"]["quote"][0]["close"]
    day = [(us_time(t, "%H:%M"), round(c, 2)) for t, c in zip(res.get("timestamp") or [], closes) if c is not None]
    reg = meta.get("currentTradingPeriod", {}).get("regular", {})
    # 장이 쉬는 날이면 currentTradingPeriod가 다음 장을 가리키므로 실제 데이터 시각으로 맞춘다
    ts = res.get("timestamp") or []
    start = ts[0] - ts[0] % 300 if ts else reg.get("start")
    end = start + (reg["end"] - reg["start"]) if start and reg.get("end") else None
    session = [us_time(t, "%H:%M") for t in range(start, end + 1, 300)] if start and end else None
    year, _ = yahoo_points(symbol, "1y", "1d")
    return {"prev": meta.get("chartPreviousClose"), "day": day, "session": session,
            "year": [(us_time(t - 9 * 3600, "%Y-%m-%d"), v) for t, v in year]}


US_INDEX = [("spx", "^GSPC"), ("ndx", "^IXIC"), ("dji", "^DJI"), ("sox", "^SOX")]

# 8-K 항목 번호 → 한글 이름, 분류
ITEM_8K = {
    "1.01": ("주요 계약 체결", "계약·M&A"), "1.02": ("주요 계약 해지", "계약·M&A"), "1.03": ("파산·회생", "리스크"),
    "1.05": ("사이버 보안 사고", "리스크"),
    "2.01": ("자산 인수·처분", "계약·M&A"), "2.02": ("실적 발표", "실적"), "2.03": ("채무 발생", "자금조달"),
    "2.04": ("채무 조기상환 사유", "리스크"), "2.05": ("구조조정 비용", "리스크"), "2.06": ("자산 손상", "리스크"),
    "3.01": ("상장 유지 요건 미달", "리스크"), "3.02": ("비등록 증권 발행", "자금조달"), "3.03": ("주주 권리 변경", "지배구조"),
    "4.01": ("감사인 변경", "리스크"), "4.02": ("과거 재무제표 신뢰 불가", "리스크"),
    "5.01": ("지배권 변경", "계약·M&A"), "5.02": ("임원·이사 변동", "지배구조"), "5.03": ("정관 변경", "지배구조"),
    "5.07": ("주총 결과", "지배구조"), "5.08": ("주총 일정", "지배구조"),
    "7.01": ("공정공시(Reg FD)", "기타"), "8.01": ("기타 주요사항", "기타"), "9.01": ("재무제표·첨부", "기타"),
}
CAT_ORDER = ["실적", "계약·M&A", "자금조달", "리스크", "지배구조", "기타"]


def sec_8k(days=4):
    """최근 며칠 SEC 8-K 중 상장 종목(티커가 있는 회사) 것만."""
    import re
    end = time.strftime("%Y-%m-%d", time.gmtime())
    start = time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))
    hits = []
    for page in range(10):
        d = get_json("https://efts.sec.gov/LATEST/search-index?forms=8-K&dateRange=custom"
                     f"&startdt={start}&enddt={end}&from={page * 100}", {"User-Agent": SEC_UA})
        part = d["hits"]["hits"]
        hits += part
        if len(part) < 100:
            break
    seen, out = set(), []
    for h in hits:
        src = h["_source"]
        adsh = src.get("adsh")
        if not adsh or adsh in seen:
            continue
        for name in src.get("display_names", []):
            m = re.match(r"(.*?)\s+\(([A-Z0-9.\-, ]+)\)\s+\(CIK (\d+)\)", name)
            if m:
                break
        else:
            continue  # 티커 없는 회사(펀드·비상장)는 뺀다
        seen.add(adsh)
        items = [i for i in src.get("items", []) if i in ITEM_8K]
        main = [i for i in items if i != "9.01"] or items
        cats = [ITEM_8K[i][1] for i in main]
        cat = min(cats, key=CAT_ORDER.index) if cats else "기타"
        cik = int(m.group(3))
        out.append({"t": src["file_date"][5:].replace("-", "/"), "d": src["file_date"], "code": m.group(2).split(",")[0].strip(),
                    "nm": m.group(1).strip(), "title": " · ".join(ITEM_8K[i][0] for i in main) or "수시공시",
                    "cat": cat, "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/{adsh}-index.htm"})
    out.sort(key=lambda x: x["d"], reverse=True)
    return out


_us_lock = threading.Lock()


def us_by_symbol():
    """티커 → us_stocks() 한 줄. 여러 스레드가 동시에 불러도 한 번만 받는다."""
    with _us_lock:
        return {r[0]: r for r in us_stocks()["rows"]}


def sec_earnings(day):
    """그날 SEC에 실적(8-K 2.02)을 낸 회사. EPS·예상치는 없고, us_stocks()에 있는 회사만."""
    import re
    known, seen, out = us_by_symbol(), set(), []
    for page in range(10):
        url = ("https://efts.sec.gov/LATEST/search-index?q=%222.02%22&forms=8-K&dateRange=custom"
               f"&startdt={day}&enddt={day}&from={page * 100}")
        try:
            hits = get_json(url, {"User-Agent": SEC_UA})["hits"]["hits"]
        except urllib.error.HTTPError:  # SEC 검색이 가끔 500을 준다
            time.sleep(1.5)
            hits = get_json(url, {"User-Agent": SEC_UA})["hits"]["hits"]
        for h in hits:
            src = h["_source"]
            m = re.search(r"\(([A-Z0-9.\-, ]+)\)\s+\(CIK (\d+)\)", " ".join(src.get("display_names", [])))
            if not m or "2.02" not in src.get("items", []):
                continue
            sym = next((s for s in (x.strip().replace("-", ".") for x in m.group(1).split(",")) if s in known), None)
            if not sym or sym in seen or not known[sym][5]:
                continue
            seen.add(sym)
            adsh = src["adsh"]
            out.append({"d": day, "sym": sym, "nm": known[sym][2] or known[sym][1], "cap": known[sym][5], "when": "",
                        "url": f"https://www.sec.gov/Archives/edgar/data/{int(m.group(2))}/{adsh.replace('-', '')}/{adsh}-index.htm"})
        if len(hits) < 100:
            break
    return sorted(out, key=lambda x: -x["cap"])


_nasdaq_fails = []  # 이번 실행에서 나스닥 일정이 실패한 시각들


def earnings_day(day):
    """그날(미국 날짜) 실적 발표 목록 (시총 큰 순). 못 받으면 예외.

    나스닥이 막히면 지난 날짜는 SEC 공시로 대신한다 (앞으로의 일정은 SEC에 없다)."""
    recent = [t for t in _nasdaq_fails if time.time() - t < 600]
    if len(recent) < 3:
        try:
            return nasdaq_earnings(day)
        except Exception as e:
            _nasdaq_fails.append(time.time())
            print(f"  나스닥 실적 일정 {day}: 실패 {e}")
    if day > ny_day():
        raise RuntimeError("나스닥이 막혀 앞으로의 일정을 받지 못함")
    return sec_earnings(day)


def nasdaq_earnings(day):
    """나스닥 실적 캘린더 (시총 3억 달러 이상)."""
    def money(v):
        try:
            return float(str(v).replace("$", "").replace(",", "").replace("(", "-").replace(")", ""))
        except (TypeError, ValueError):
            return None

    d = get_json(f"https://api.nasdaq.com/api/calendar/earnings?date={day}", NASDAQ_HEADERS, timeout=15)
    if (d.get("status") or {}).get("rCode", 200) != 200:
        raise RuntimeError("나스닥 응답 오류")
    out = []
    for r in (d.get("data") or {}).get("rows") or []:
        cap = money(r.get("marketCap"))
        if not cap or cap < 3e8:
            continue
        out.append({"d": day, "sym": r["symbol"], "nm": r["name"], "cap": round(cap / 1e6),
                    "when": {"time-pre-market": "pre", "time-after-hours": "post"}.get(r.get("time"), ""),
                    "q": r.get("fiscalQuarterEnding"), "est": money(r.get("epsForecast")), "n": r.get("noOfEsts"),
                    "eps": money(r.get("eps")), "sur": money(r.get("surprise")), "ly": money(r.get("lastYearEPS"))})
    return sorted(out, key=lambda x: -x["cap"])


def ny_day(shift=0):
    """미국 동부 날짜 (대략)."""
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() - 5 * 3600 + shift * 86400))


def ny_weekdays(a, b):
    """미국 기준 오늘 + a일 ~ 오늘 + b일 중 평일."""
    days = (ny_day(k) for k in range(a, b + 1))
    return [d for d in days if time.strptime(d, "%Y-%m-%d").tm_wday < 5]


def earnings_week():
    """나스닥 실적 발표 일정: 미국 기준 지난 3거래일 ~ 다음 7거래일."""
    today = ny_day()
    days = ny_weekdays(-5, -1)[-3:] + ny_weekdays(0, 11)[:7]
    with ThreadPoolExecutor(3) as ex:
        res = list(ex.map(lambda d: safe(earnings_day, d, label="실적 일정 " + d), days))
    # 받지 못한 날은 "일정 없음"과 구분할 수 있게 따로 적는다
    return {"days": days, "today": today, "items": [x for part in res for x in part or []],
            "missing": [d for d, part in zip(days, res) if part is None]}


EARN_BACK, EARN_AHEAD = 92, 31  # 날짜로 조회할 수 있는 범위 (일)
EARN_PER_RUN = 24               # 한 번에 새로 받는 날짜 수. 처음에는 몇 번에 나눠 채운다
_earn_cache = {"at": 0, "data": None}


def earnings_history():
    """날짜별 실적 일정 {from, to, at: {날짜: 받은 시각}, days: {날짜: [...]}}.

    사이트에 있던 파일에 이어 채운다. 발표 후 1주일이 지나면 결과가 굳은 것으로 보고 다시 받지 않고,
    그 전에는 12시간마다 새로 받는다."""
    if _earn_cache["data"] and time.time() - _earn_cache["at"] < 600:
        return _earn_cache["data"]
    try:
        old = json.loads(get(f"{SITE}/data/earnings.json?t={int(time.time())}"))
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise  # 있던 기록을 잃지 않도록 여기서 멈춘다 (build.py가 기존 파일을 유지)
        old = {"at": {}, "days": {}}
    want, now = ny_weekdays(-EARN_BACK, EARN_AHEAD), time.time()
    at = {d: old["at"][d] for d in want if d in old["days"]}
    days = {d: old["days"][d] for d in at}

    def due(d):
        if d not in at:
            return True
        settled = time.mktime(time.strptime(d, "%Y-%m-%d")) + 7 * 86400
        return at[d] < settled and now - at[d] > 12 * 3600

    # 오늘과 가까운 날부터 채운다
    today = ny_day()
    todo = sorted((d for d in want if due(d)), key=lambda d: abs(time.mktime(time.strptime(d, "%Y-%m-%d")) - now))
    todo.sort(key=lambda d: d in at)
    if len([t for t in _nasdaq_fails if now - t < 600]) >= 3:
        todo = [d for d in todo if d <= today]  # 나스닥이 막혔으면 지난 날짜만 (SEC)
    fails = []

    def one(d):
        if len(fails) >= 4:
            return  # 나스닥이 막힌 것 같으면 그만
        try:
            days[d] = earnings_day(d)
            at[d] = int(time.time())
        except Exception as e:
            fails.append(d)
            print(f"  실적 일정 {d}: 실패 {e}")

    with ThreadPoolExecutor(3) as ex:
        list(ex.map(one, todo[:EARN_PER_RUN]))
    if not days:
        raise RuntimeError("실적 일정을 하나도 받지 못함")
    data = {"from": want[0], "to": want[-1], "today": today, "at": at, "days": dict(sorted(days.items())), "updated": int(now)}
    _earn_cache.update(at=time.time(), data=data)
    return data


# S&P 500 11개 섹터 (SPDR 섹터 ETF)
US_SECTOR_ETF = [("XLK", "기술"), ("XLC", "커뮤니케이션"), ("XLY", "경기소비재"), ("XLP", "필수소비재"),
                 ("XLE", "에너지"), ("XLF", "금융"), ("XLV", "헬스케어"), ("XLI", "산업재"), ("XLB", "소재"),
                 ("XLRE", "부동산"), ("XLU", "유틸리티")]


def us_sector_etfs():
    """섹터 ETF의 1일·1주(5거래일)·1개월(21거래일)·연초 이후 수익률."""
    def one(x):
        sym, nm = x
        pts, _ = yahoo_points(sym, "1y", "1d")
        if len(pts) < 2:
            return None
        last = pts[-1][1]
        ret = lambda k: round((last / pts[-1 - k][1] - 1) * 100, 2) if len(pts) > k else None
        year = time.strftime("%Y", time.gmtime(pts[-1][0]))
        prev_year = [v for t, v in pts if time.strftime("%Y", time.gmtime(t)) < year]
        return {"sym": sym, "nm": nm, "last": last, "r": {"1": ret(1), "5": ret(5), "21": ret(21),
                "ytd": round((last / prev_year[-1] - 1) * 100, 2) if prev_year else None}}
    with ThreadPoolExecutor(6) as ex:
        return [r for r in ex.map(lambda x: safe(one, x, label=x[0]), US_SECTOR_ETF) if r]


def us_industries():
    """시총 상위 종목(네이버 한글 업종이 있는 것)을 업종별로 묶어 시총 가중 등락률을 낸다.
    국장 업종 히트맵과 같은 모양: {no, nm, pct, up, dn, fl, cap(백만 달러), stocks:[[티커, 이름, null, 등락률, 시총]]}"""
    groups = {}
    for r in us_stocks()["rows"]:
        if not r[7] or not r[6] or r[4] is None or not r[5]:
            continue  # 네이버 업종이 있는 종목만
        groups.setdefault(r[6], []).append([r[0], r[1] or r[2], None, r[4], r[5]])
    out = []
    for i, (nm, ms) in enumerate(sorted(groups.items())):
        if len(ms) < 3:
            continue  # 종목이 너무 적은 업종은 뺀다
        cap = sum(m[4] for m in ms)
        out.append({"no": i, "nm": nm, "pct": round(sum(m[3] * m[4] for m in ms) / cap, 2),
                    "up": sum(m[3] > 0 for m in ms), "dn": sum(m[3] < 0 for m in ms), "fl": sum(m[3] == 0 for m in ms),
                    "cap": cap, "stocks": sorted(ms, key=lambda m: -m[4])})
    out.sort(key=lambda x: -x["pct"])
    return out


def us_board():
    """미장 탭: 지수 차트 · SEC 8-K · 실적 발표 일정."""
    with ThreadPoolExecutor(6) as ex:
        charts = ex.map(lambda x: safe(us_index_chart, x[1], label=x[1]), US_INDEX)
        disc = ex.submit(sec_8k)
        earn = ex.submit(earnings_week)
        etfs = ex.submit(safe, us_sector_etfs)
        inds = ex.submit(safe, us_industries)
        charts = dict(zip([k for k, _ in US_INDEX], charts))
        data = {"charts": charts, "etfs": etfs.result(), "sectors": inds.result(), "updated": int(time.time())}
        try:
            data["disc"] = {"items": disc.result()}
        except Exception as e:
            data["disc"] = {"items": [], "error": str(e)}
        try:
            data["earn"] = earn.result()
        except Exception as e:
            data["earn"] = {"days": [], "items": [], "error": str(e)}
    return data


_us_stocks_cache = {"at": 0, "data": None}
NAVER_US = [("NASDAQ", 5), ("NYSE", 5), ("AMEX", 1)]  # (거래소, 100종목씩 몇 페이지)


def us_stocks():
    """미국 종목 (종목검색용). 한 종목 = [티커, 한글 이름, 영문 이름, 현재가, 등락률, 시총(백만 달러),
    업종, 네이버 코드(차트 이미지용, 없으면 null)]."""
    if _us_stocks_cache["data"] and time.time() - _us_stocks_cache["at"] < CACHE_SEC:
        return _us_stocks_cache["data"]

    def num(v):
        try:
            return float(str(v).replace("$", "").replace(",", "").replace("%", ""))
        except (TypeError, ValueError):
            return None

    jobs = [("naver", ex_, p) for ex_, n in NAVER_US for p in range(1, n + 1)] + [("nasdaq", None, None)]

    def fetch_job(j):
        try:
            if j[0] == "naver":
                return j, get_json(f"https://api.stock.naver.com/stock/exchange/{j[1]}/marketValue?page={j[2]}&pageSize=100")["stocks"]
            return j, get_json("https://api.nasdaq.com/api/screener/stocks?tableonly=true&download=true", NASDAQ_HEADERS)["data"]["rows"]
        except Exception:
            return j, []

    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(fetch_job, jobs))
    key = lambda sym: sym.replace("/", ".").replace(" ", ".").upper()
    rows = {}
    for j, items in results:
        if j[0] != "naver":
            continue
        for it in items:
            if it.get("stockEndType") != "stock":
                continue
            sym = key(it["symbolCode"])
            cap = num(it.get("marketValue"))  # 천 달러 단위
            ind = (it.get("industryCodeType") or {}).get("industryGroupKor")
            rows[sym] = [sym, it.get("stockName"), it.get("stockNameEng"), num(it.get("closePrice")),
                         num(it.get("fluctuationsRatio")), round(cap / 1000) if cap else None, ind, it["reutersCode"]]
    for j, items in results:
        if j[0] != "nasdaq":
            continue
        for it in items:
            sym = key(it["symbol"])
            if "^" in sym:
                continue  # 우선주 제외
            cap = num(it.get("marketCap"))
            price, pct = num(it.get("lastsale")), num(it.get("pctchange"))
            if sym in rows:
                continue  # 네이버에 있는 종목은 네이버 시세를 쓴다 (차트 이미지와 맞추려고)
            if not cap or cap < 1e8:
                continue
            nm = it.get("name", "")
            for cut in (" Common Stock", " Class A", " Ordinary Shares", " American Depositary"):
                nm = nm.split(cut)[0]
            rows[sym] = [sym, None, nm.strip(), price, pct, round(cap / 1e6), it.get("sector") or None, None]
    out = sorted(rows.values(), key=lambda r: -(r[5] or 0))
    data = {"rows": out, "updated": int(time.time())}
    _us_stocks_cache.update(at=time.time(), data=data)
    return data

_news_cache = {"at": 0, "data": None}
NEWS_API = "https://m.stock.naver.com/front-api/news/category?category={}&page={}&pageSize=20"
# 실시간 뉴스 중에서 이 말머리가 붙은 것만 '속보'로 남긴다
FLASH_TAGS = ("속보", "긴급", "1보", "단독")


def news():
    """네이버 증권 주요뉴스 + 실시간 뉴스 중 속보만."""
    if _news_cache["data"] and time.time() - _news_cache["at"] < CACHE_SEC:
        return _news_cache["data"]

    def get(category, pages):
        # 한 번에 많이 달라고 하면 400이 나서 20건씩 나눠 받는다
        out = []
        for page in range(1, pages + 1):
            req = urllib.request.Request(NEWS_API.format(category, page), headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as r:
                out += json.loads(r.read()).get("result") or []
        return out

    def item(it, kind):
        dt = it.get("datetime", "")
        return {
            "kind": kind, "title": it.get("titleFull") or it.get("title"), "press": it.get("officeName"),
            "time": f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}T{dt[8:10]}:{dt[10:12]}:{dt[12:14]}+09:00" if len(dt) >= 14 else None,
            "url": f"https://n.news.naver.com/mnews/article/{it.get('officeId')}/{it.get('articleId')}",
            "summary": (it.get("body") or "").strip(),
        }

    items = {}
    for it in get("flashnews", 5):
        head = (it.get("titleFull") or it.get("title") or "")[:12]
        if any(t in head for t in FLASH_TAGS):
            items[it["articleId"]] = item(it, "flash")
    for it in get("mainnews", 1):
        items.setdefault(it["articleId"], item(it, "main"))
    data = {"items": sorted(items.values(), key=lambda x: x["time"] or "", reverse=True),
            "updated": int(time.time())}
    _news_cache.update(at=time.time(), data=data)
    return data


NAVER = "https://stock.naver.com/api/securityService/marketindex"
# (그룹, 이름, 네이버 종류, 로이터 코드, 과거 시세를 받을 곳)
# 네이버가 일부 선물의 과거 시세를 로그인해야 볼 수 있게 바꿔서(현재가는 공개), 그런 항목은
# 야후의 같은 선물(심볼)에서 받거나, 야후에 없으면("site") 사이트에 쌓인 기록에 이어붙인다
MACRO = [
    ("oil", "WTI", "energy", "CLcv1", "CL=F"),
    ("oil", "브렌트유", "energy", "LCOcv1", "naver"),
    ("oil", "두바이유", "energy", "DCBc1", "site"),
    ("kr_bond", "국채 3년", "bond", "KR3YT=RR", "naver"),
    ("kr_bond", "국채 10년", "bond", "KR10YT=RR", "naver"),
    ("us_bond", "국채 5년", "bond", "US5YT=RR", "naver"),
    ("us_bond", "국채 10년", "bond", "US10YT=RR", "naver"),
    ("dxy", "달러인덱스", "exchange", ".DXY", "naver"),
    ("gold", "국제 금", "metals", "GCcv1", "GC=F"),
]
MACRO_PAGES = 5  # 한 번에 60일씩 → 약 1년치
_macro_cache = {"at": 0, "data": None}


def naver_json(path):
    req = urllib.request.Request(NAVER + path, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def num(v):
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def macro_history(kind, code, src):
    if src == "site":
        return []
    if src != "naver":
        pts, _ = yahoo_points(src, "1y", "1d")
        # 미국 동부 자정이 찍혀 오므로 UTC 날짜가 곧 거래일이다
        return [(time.strftime("%Y-%m-%d", time.gmtime(t)), v) for t, v in pts]
    rows = []
    for page in range(1, MACRO_PAGES + 1):
        part = naver_json(f"/{kind}/{code}/prices?page={page}&pageSize=60")
        rows += part
        if len(part) < 60:
            break
    pts = {r["localTradedAt"][:10]: num(r["closePrice"]) for r in rows}
    return sorted((d, v) for d, v in pts.items() if v is not None)


def macro_saved():
    """지금 사이트에 올라가 있는 매크로 기록 {코드: [(날짜, 값)]}."""
    d = json.loads(get(f"{SITE}/data/macro.json?t={int(time.time())}"))
    return {s["code"]: s["points"] for v in d.values() if isinstance(v, list) for s in v}


def macro():
    if _macro_cache["data"] and time.time() - _macro_cache["at"] < 600:
        return _macro_cache["data"]
    # 지금 값 (실시간). 한 곳이 막혀도 나머지 항목은 갱신한다
    now = {}
    for path in ["/energy", "/bond/nation/KOR?sortType=", "/bond/nation/USA?sortType=",
                 "/metals", "/majors/exchange"]:
        for it in safe(naver_json, path, label="매크로 " + path) or []:
            now[it["reutersCode"]] = (it["localTradedAt"][:10], num(it["closePrice"]))
    with ThreadPoolExecutor(len(MACRO)) as ex:
        hists = list(ex.map(lambda m: safe(macro_history, *m[2:], label="매크로 " + m[1]), MACRO))
    # 과거 시세를 못 받은 항목은 사이트에 있던 기록을 쓴다
    saved = {} if all(hists) else safe(macro_saved) or {}
    data = {"updated": int(time.time())}
    for (group, name, _, code, _), hist in zip(MACRO, hists):
        pts = dict(hist or saved.get(code, []))
        if code in now and now[code][1] is not None:
            pts[now[code][0]] = now[code][1]
        if len(pts) >= 2:
            data.setdefault(group, []).append({"name": name, "code": code, "points": sorted(pts.items())[-MACRO_PAGES * 60 - 1:]})
    missing = {m[0] for m in MACRO} - set(data)
    if missing:
        raise RuntimeError(f"매크로 {missing} 자료가 없음")
    _macro_cache.update(at=time.time(), data=data)
    return data


def estimates_data():
    path = BASE / "estimates.json"
    if not path.exists():
        return {"stocks": [], "updated": None, "collecting": True}
    return json.loads(path.read_text(encoding="utf-8"))


def tone_data():
    """실적 톤. 화면에 필요 없는 확인 기록은 뺀다."""
    import tone
    d = tone.load()
    return {"updated": d["updated"], "items": [{"sym": s, **v} for s, v in d["items"].items()]}


def highlights_data():
    """발표문 핵심 문구. 종목별 [한국어, 영어 원문]"""
    return json.loads((BASE / "highlights.json").read_text(encoding="utf-8"))


def tone_refresher():
    """새 실적 발표문이 있는지 30분마다 확인 (회사별로는 6시간에 한 번)."""
    import tone
    while True:
        safe(lambda: tone.collect(us_stocks()["rows"]), label="실적 톤")
        time.sleep(1800)


def estimates_refresher():
    """estimates.json이 12시간보다 오래됐으면 새로 모은다 (1시간마다 확인)."""
    import estimates
    while True:
        path = BASE / "estimates.json"
        if not path.exists() or time.time() - path.stat().st_mtime > 12 * 3600:
            try:
                estimates.collect()
            except Exception:
                pass
        time.sleep(3600)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(BASE), **kw)

    def do_GET(self):
        # 사이트 주소는 /diamond_rong/ 아래. 다른 주소는 그쪽으로 보낸다
        if self.path == PREFIX or not self.path.startswith(PREFIX + "/"):
            self.send_response(302)
            self.send_header("Location", PREFIX + "/")
            self.end_headers()
            return
        self.path = self.path[len(PREFIX):]
        # GitHub Pages와 같은 주소(data/*.json)로 내 PC에서도 바로 데이터를 준다
        api = {"/data/market.json": market, "/data/newhigh.json": new_highs, "/data/macro.json": macro,
               "/data/news.json": news, "/data/kr.json": kr_board, "/data/stocks.json": stocks,
               "/data/us.json": us_board, "/data/us_stocks.json": us_stocks,
               "/data/estimates.json": estimates_data, "/data/tone.json": tone_data,
               "/data/highlights.json": highlights_data,
               "/data/earnings.json": earnings_history}.get(self.path.split("?")[0])
        if api:
            try:
                body = json.dumps(api(), ensure_ascii=False).encode()
            except Exception as e:
                self.send_error(502, str(e))
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.endswith((".py", ".json", ".tmp")):
            self.send_error(404)
            return
        super().do_GET()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=estimates_refresher, daemon=True).start()
    threading.Thread(target=tone_refresher, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
