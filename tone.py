"""실적 톤: 미국 기업 실적 발표문의 워딩이 전분기·전년 동기와 어떻게 달라졌는지 비교.

SEC 8-K(항목 2.02)에 첨부된 실적 발표문(EX-99)을 받아 단어 빈도와 문장을 비교하고 tone.json에 저장한다.
AI를 쓰지 않고 정해 둔 단어 목록으로 세므로 비꼼·맥락까지 읽지는 못한다.
SEC가 GitHub 서버의 접속을 막아서 내 PC에서 "python tone.py"로 모은 뒤 tone.json을 GitHub에 올린다.
회사마다 6시간에 한 번 새 발표가 있는지 보고, 새 발표가 있을 때만 원문을 받는다.
"""
import gzip
import html as htmllib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT = BASE / "tone.json"
VERSION = 1          # 분석 방식을 바꾸면 올린다 (전부 다시 분석)
UNIVERSE = 150       # 시가총액 상위 몇 개 회사까지 볼지
CHECK_SEC = 6 * 3600
BUDGET = 100         # 한 번 실행에 쓰는 시간(초). 남은 회사는 다음 실행 때 이어서
MIN_WORDS = 200      # 이보다 짧으면 실적 발표문으로 보지 않는다
# SEC는 자동 접속 도구에 연락처(이메일)를 요구한다. 저장소가 공개라 코드에 적지 않고
# 환경 변수 SEC_CONTACT나 내 PC에만 있는 .sec_contact 파일에서 읽는다 (.gitignore에 있음)
CONTACT_FILE = BASE / ".sec_contact"


def contact():
    c = os.environ.get("SEC_CONTACT", "").strip()
    if not c and CONTACT_FILE.exists():
        c = CONTACT_FILE.read_text(encoding="utf-8").strip()
    return c if re.fullmatch(r"[!-?A-~]+@[!-?A-~]+\.[!-?A-~]+", c) else ""


# (정규식, 한글 이름, 성격: 1 긍정 · -1 부정 · 0 주제)
TERMS = [(re.compile(rf"\b(?:{p})\b", re.I), ko, pol) for p, ko, pol in [
    (r"strong(?:er|est|ly)?|strength", "강한 (strong)", 1),
    (r"record(?! date| holders?)(?<!of record)", "사상 최대 (record)", 1),
    (r"robust", "견조한 (robust)", 1),
    (r"solid", "탄탄한 (solid)", 1),
    (r"momentum", "모멘텀 (momentum)", 1),
    (r"accelerat(?:e|es|ed|ing|ion)", "가속 (accelerate)", 1),
    (r"growth|grew|growing", "성장 (growth)", 1),
    (r"exceed(?:s|ed|ing)?|outperform\w*", "상회 (exceed)", 1),
    (r"confiden(?:t|ce)", "자신감 (confident)", 1),
    (r"resilien(?:t|ce|cy)", "회복력 (resilient)", 1),
    (r"exceptional\w*|outstanding (?:results|performance|quarter|execution)", "탁월한 (exceptional)", 1),
    (r"expan(?:d|ds|ded|ding|sion)", "확대 (expand)", 1),
    (r"improv(?:e|es|ed|ing|ement|ements)", "개선 (improve)", 1),
    (r"excited|pleased|proud", "만족·기대 (pleased)", 1),
    (r"rais(?:e|es|ed|ing) (?:\w+ ){0,5}(?:guidance|outlook|forecast)", "가이던스 상향 (raise)", 1),
    (r"headwinds?", "역풍 (headwind)", -1),
    (r"challeng(?:e|es|ed|ing)", "어려움 (challenging)", -1),
    (r"uncertain(?:ty|ties)?", "불확실성 (uncertainty)", -1),
    (r"soft(?:er|ness|ening|ened)?|weak(?:er|ness|ening|ened)?", "약세·둔화 (soft/weak)", -1),
    (r"declin(?:e|es|ed|ing)|decreas(?:e|es|ed|ing)", "감소 (decline)", -1),
    (r"slow(?:er|ed|ing|down)", "둔화 (slow)", -1),
    (r"pressures?|pressured", "압박 (pressure)", -1),
    (r"volatil(?:e|ity)", "변동성 (volatility)", -1),
    (r"cautious(?:ly)?|prudent(?:ly)?", "신중 (cautious)", -1),
    (r"impairments?", "손상차손 (impairment)", -1),
    (r"restructuring|layoffs?|workforce reductions?", "구조조정 (restructuring)", -1),
    (r"disrupt(?:ed|ions?)|shortages?|constraints?|constrained", "차질·제약 (constraint)", -1),
    (r"lower(?:s|ed|ing) (?:\w+ ){0,5}(?:guidance|outlook|forecast)", "가이던스 하향 (lower)", -1),
    (r"AI|artificial intelligence", "AI", 0),
    (r"data ?cent(?:er|re)s?", "데이터센터", 0),
    (r"tariffs?", "관세 (tariff)", 0),
    (r"inflation(?:ary)?", "인플레이션", 0),
    (r"demand", "수요 (demand)", 0),
    (r"pricing", "가격 (pricing)", 0),
    (r"inventor(?:y|ies)", "재고 (inventory)", 0),
    (r"backlog", "수주잔고 (backlog)", 0),
    (r"China|Chinese", "중국", 0),
    (r"repurchas(?:e|es|ed|ing)|buybacks?", "자사주 매입", 0),
    (r"efficienc(?:y|ies)|productivity", "효율화 (efficiency)", 0),
    (r"invest(?:ing|ments?)", "투자 (investment)", 0),
]]
OUTLOOK = re.compile(r"\b(?:expects?|expected|anticipates?|outlook|guidance|forecasts?|looking ahead|full[- ]year|"
                     r"we (?:believe|see|remain|continue)|going forward)\b", re.I)
# 어느 회사나 똑같이 붙이는 문단
BOILER = re.compile(r"forward-looking|non-gaap|conference call|webcast|undertakes? no obligation|private securities|"
                    r"safe harbor|risk factors|investor relations|form 10-[kq]|in accordance with gaap|"
                    r"reconciliation|trademarks?|all rights reserved|dial-in", re.I)
PERIOD = {"first", "second", "third", "fourth", "january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december", "quarter", "year", "fiscal", "full-year"}

_lock = threading.Lock()
_next = [0.0]


def fetch(url):
    """SEC 요청 제한(초당 10건)을 넘지 않게 초당 6건 정도로 받는다."""
    with _lock:
        wait = max(0.0, _next[0] - time.monotonic())
        _next[0] = time.monotonic() + wait + 0.17
    time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": f"Personal Market Dashboard {contact()}".strip(), "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read()
            return gzip.decompress(body) if r.headers.get("Content-Encoding") == "gzip" else body
    except urllib.error.HTTPError as e:
        # SEC는 막은 이유를 페이지 제목에 적어 준다 (연락처 없음 / 요청 과다)
        body = e.read()
        if e.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        m = re.search(rb"<title>(.*?)</title>", body, re.S)
        why = m.group(1).decode("utf-8", "replace").strip() if m else e.reason
        raise RuntimeError(f"{e.code} {why} [{url.split('?')[0]}]") from None


# ---------------- 원문 → 문장 ----------------

def paragraphs(doc):
    doc = re.sub(r"<(script|style|title)\b.*?</\1>|<!--.*?-->", " ", doc, flags=re.S | re.I)

    def table(m):  # 숫자표는 버리고, 글머리표를 표로 만든 것은 살린다
        t = htmllib.unescape(re.sub(r"<[^>]+>", " ", m.group(0)))
        letters, digits = len(re.findall(r"[A-Za-z]", t)), len(re.findall(r"\d", t))
        return " " if digits * 8 > letters else m.group(0)

    doc = re.sub(r"<table\b(?:(?!<table\b).)*?</table>", table, doc, flags=re.S | re.I)
    doc = re.sub(r"</?(?:p|div|li|tr|h\d|table|ul|ol)\b[^>]*>|<br\s*/?>", "\n", doc, flags=re.I)
    text = htmllib.unescape(re.sub(r"<[^>]+>", "", doc)).replace("\xa0", " ").replace("\u200b", "")
    text = text.translate({0x2019: "'", 0x2018: "'", 0x201c: '"', 0x201d: '"'})
    return [p for p in (re.sub(r"\s+", " ", x).strip(" •●▪◦·") for x in text.split("\n")) if p]


def sentences(doc):
    out, seen = [], set()
    for p in paragraphs(doc):
        # 면책 문구부터는 모두 상투적인 내용. 첫머리에 언급만 된 경우는 넘어간다
        if len(p.split()) < 12 and re.search(r"forward-looking|safe harbor|use of non-gaap", p, re.I) and len(out) > 8:
            break
        for s in re.split(r"(?<=[.!?])[\"')]*\s+(?=[\"'(]?[A-Z])", p):
            s, n = s.strip(), len(s.split())
            if n < 6 or n > 90 or BOILER.search(s) or s in seen:
                continue
            if len(re.findall(r"\d", s)) > len(re.findall(r"[A-Za-z]", s)) * 0.35:
                continue
            seen.add(s)
            out.append(s)
    return out


# ---------------- 비교 ----------------

def measure(sents):
    text = "\n".join(sents)
    counts = {}
    for i, (rx, _, pol) in enumerate(TERMS):
        n = 0
        for m in rx.finditer(text):
            # "not strong"처럼 바로 앞에서 부정하면 세지 않는다
            if pol and re.search(r"\b(?:not|no|without|never)\s+(?:\w+\s+)?$", text[max(0, m.start() - 20):m.start()], re.I):
                continue
            n += 1
        if n:
            counts[i] = n
    pos = sum(n for i, n in counts.items() if TERMS[i][2] > 0)
    neg = sum(n for i, n in counts.items() if TERMS[i][2] < 0)
    # 단어가 몇 개 없을 때 점수가 극단으로 튀지 않게 분모에 5를 더한다
    return {"counts": counts, "pos": pos, "neg": neg, "words": len(text.split()),
            "score": round((pos - neg) / (pos + neg + 5) * 100)}


def norm(s):
    """숫자·분기·월은 어차피 바뀌므로 같은 것으로 본다."""
    out = []
    for w in re.findall(r"[A-Za-z][A-Za-z'\-]*|\d[\d.,]*", s.lower()):
        w = "#" if w[0].isdigit() or w in PERIOD else w
        if not (w == "#" and out and out[-1] == "#"):
            out.append(w)
    return out


def segments(old, new):
    """[구분, 글] 목록. 0 그대로 · 1 새로 들어감 · -1 빠짐."""
    a, b, out = old.split(), new.split(), []
    for op, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            out.append([0, " ".join(a[i1:i2])])
        else:
            if i2 > i1:
                out.append([-1, " ".join(a[i1:i2])])
            if j2 > j1:
                out.append([1, " ".join(b[j1:j2])])
    return out


def readable(s):
    """용어 정의나 줄이 잘려 끊긴 조각은 보여주지 않는다."""
    return not re.search(r"\b(?:is|are) defined as\b|\bwe define\b|\bexcluding \(i\)", s, re.I) \
        and re.search(r"[.!?][\"')]*$", s) is not None


def tidy(c):
    """비교 결과에서 읽을 만한 문장만 남긴다."""
    c["changed"] = [g for g in c["changed"] if readable(" ".join(t for k, t in g if k >= 0))]
    c["new"], c["gone"] = ([s for s in c[k] if readable(s)] for k in ("new", "gone"))
    return c


def weight(s):
    """보여줄 만한 문장인가: 전망 문장과 톤 단어가 많은 문장을 앞에."""
    return (2 if OUTLOOK.search(s) else 0) + min(3, sum(bool(rx.search(s)) for rx, _, pol in TERMS if pol)) \
        + (1 if '"' in s else 0)


def compare(now, old):
    m1, m0 = measure(now), measure(old)
    words = []
    for i in set(m1["counts"]) | set(m0["counts"]):
        n1, n0 = m1["counts"].get(i, 0), m0["counts"].get(i, 0)
        # 발표문 길이가 달라진 효과를 빼려고 1,000단어당 횟수로 비교
        d = n1 / m1["words"] * 1000 - n0 / m0["words"] * 1000
        if abs(n1 - n0) >= 2 or (n1 != n0 and not min(n1, n0)):
            if d * (n1 - n0) > 0:
                words.append((abs(d), [TERMS[i][1], TERMS[i][2], n1, n0]))
    words.sort(key=lambda x: -x[0])

    nn, on = [(s, norm(s)) for s in now], [(s, norm(s)) for s in old]
    pairs = []
    for i, (_, a) in enumerate(nn):
        sa = set(a)
        for j, (_, b) in enumerate(on):
            sb = set(b)
            if not sa or not sb or len(sa & sb) / len(sa | sb) < 0.3:
                continue
            r = SequenceMatcher(None, b, a, autojunk=False).ratio()
            if r >= 0.55:
                pairs.append((r, i, j))
    used_n, used_o, changed = set(), set(), []
    for r, i, j in sorted(pairs, reverse=True):
        if i in used_n or j in used_o:
            continue
        used_n.add(i)
        used_o.add(j)
        if nn[i][1] != on[j][1]:
            changed.append((weight(nn[i][0]) + weight(on[j][0]), segments(on[j][0], nn[i][0])))
    changed.sort(key=lambda x: -x[0])
    pick = lambda xs, used: [s for w, s in sorted(((weight(s), s) for k, (s, _) in enumerate(xs) if k not in used),
                                                  key=lambda x: -x[0]) if w >= 2 and readable(s)][:4]
    return tidy({"score": m0["score"], "words": [w for _, w in words[:12]],
            "changed": [s for w, s in changed if w >= 2][:4],
            "new": pick(nn, used_n), "gone": pick(on, used_o)})


# ---------------- SEC에서 받기 ----------------

def filings(cik):
    """실적 발표 8-K 목록 [(날짜, 접수번호)], 최신순."""
    d = json.loads(fetch(f"https://data.sec.gov/submissions/CIK{cik:010d}.json"))["filings"]

    def pick(r):
        return [(dt, acc) for dt, acc, form, items in zip(r["filingDate"], r["accessionNumber"], r["form"], r["items"])
                if form == "8-K" and "2.02" in (items or "").split(",")]

    out = pick(d["recent"])
    # 공시가 아주 많은 회사(은행 등)는 1년 전 것이 다른 파일에 있다. 전년 동기가 들어 있을 파일만 받는다
    if out:
        last = max(out)[0]
        for f in d.get("files", []):
            if gap(last, f["filingFrom"]) >= 330 and gap(last, f["filingTo"]) <= 400:
                out += pick(json.loads(fetch("https://data.sec.gov/submissions/" + f["name"])))
    return sorted(out, reverse=True)


def gap(a, b):
    return (date.fromisoformat(a) - date.fromisoformat(b)).days


def release(cik, acc):
    """공시에 첨부된 실적 발표문 (주소, 문장들). 실적 발표문이 아니면 None."""
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{acc}-index.htm"
    page = fetch(base).decode("utf-8", "replace")
    docs = []
    for row in re.findall(r"<tr\b.*?</tr>", page, re.S | re.I):
        typ, href = re.search(r">\s*EX-99(?:\.\d+)?\s*<", row), re.search(r'href="(/Archives/[^"]+\.html?)"', row, re.I)
        if typ and href:
            docs.append("https://www.sec.gov" + href.group(1))
    for url in docs[:2]:
        sents = sentences(fetch(url).decode("utf-8", "replace"))
        text = " ".join(sents)
        if len(text.split()) >= MIN_WORDS and re.search(r"\bquarter|\bresults\b", text, re.I):
            return url, sents
    return None


def nearest(cik, fl, day, target, lo, hi):
    """day보다 target일쯤 전의 실적 발표문."""
    cands = sorted((abs(gap(day, d) - target), d, acc) for d, acc in fl if lo <= gap(day, d) <= hi)
    for _, d, acc in cands[:3]:
        r = release(cik, acc)
        if r:
            return d, r
    return None


def analyze(cik, prev):
    """새 발표가 없으면 지난 결과를, 볼 발표문이 없으면 None을 돌려준다."""
    fl = filings(cik)
    if prev and fl and prev["last"] == fl[0][1]:
        return prev
    for day, acc in fl[:3]:
        if prev and prev["acc"] == acc:
            return {**prev, "last": fl[0][1]}
        got = release(cik, acc)
        if not got:
            continue
        url, now = got
        m = measure(now)
        out = {"acc": acc, "last": fl[0][1], "d": day, "url": url, "score": m["score"], "pos": m["pos"], "neg": m["neg"]}
        for key, args in (("q", (91, 60, 125)), ("y", (365, 330, 400))):
            old = nearest(cik, fl, day, *args)
            out[key] = {"d": old[0], "url": old[1][0], **compare(now, old[1][1])} if old else None
        return out
    return None


def load():
    try:
        d = json.loads(OUT.read_text(encoding="utf-8"))
        if d.get("version") == VERSION:
            return d
    except Exception:
        pass
    return {"version": VERSION, "updated": None, "checked": {}, "items": {}}


def tickers():
    """티커 → SEC 회사 번호(CIK). SEC가 GitHub 서버에는 티커 목록 파일을 내주지 않아 저장소에 넣어 둔다.
    시총 상위 미국 종목 중 실적 8-K를 내는 회사만 있다. 새로 커진 회사는 cik.json에 추가하면 된다."""
    return json.loads((BASE / "cik.json").read_text(encoding="utf-8"))


def collect(rows, budget=BUDGET):
    """rows: server.us_stocks()의 종목들 (시총 큰 순). 확인할 때가 된 회사만 본다."""
    data, start = load(), time.time()
    checked, items = data["checked"], data["items"]
    # 요청할 것이 없으면 SEC에 아예 접속하지 않는다
    if checked and len(checked) >= UNIVERSE * 0.9 and all(start - t < CHECK_SEC for t in checked.values()):
        return data
    if not contact():
        raise RuntimeError("SEC 연락처 이메일이 없음 (python tone.py를 먼저 실행)")
    ciks = tickers()
    uni, seen = {}, set()
    for r in rows:
        cik = ciks.get(r[0].replace(".", "-"))
        if cik and cik not in seen:  # GOOG·GOOGL처럼 같은 회사는 한 번만
            seen.add(cik)
            uni[r[0]] = (cik, r)
            if len(uni) == UNIVERSE:
                break
    if len(uni) < UNIVERSE * 0.5:
        raise RuntimeError(f"종목 목록이 {len(uni)}개뿐이라 건너뜀")
    due = [s for s in uni if start - checked.get(s, 0) >= CHECK_SEC]
    stat = {"ok": 0, "fail": 0}

    def one(sym):
        # 시간이 다 됐거나 SEC가 막은 것 같으면 멈춘다
        if time.time() - start > budget or (stat["fail"] >= 10 and stat["fail"] > stat["ok"]):
            return
        try:
            res = analyze(uni[sym][0], items.get(sym))
        except Exception as e:
            with _lock:
                stat["fail"] += 1
                checked[sym] = int(time.time()) - CHECK_SEC + 3600  # 1시간 뒤에 다시
            print(f"  tone {sym}: 실패 {e}")
            return
        with _lock:
            stat["ok"] += 1
            checked[sym] = int(time.time())
            if res:
                items[sym] = res

    with ThreadPoolExecutor(4) as ex:
        list(ex.map(one, due))
    print(f"tone: 확인 {stat['ok']}, 실패 {stat['fail']}, 남음 {len(due) - stat['ok'] - stat['fail']}")
    if due and not stat["ok"]:
        raise RuntimeError("SEC에서 하나도 받지 못함, 저장하지 않음")
    for sym in uni:
        if sym in items:
            r = uni[sym][1]
            items[sym].update(nm=r[1] or r[2], cap=r[5])
    data["items"] = {s: v for s, v in items.items() if s in uni}
    data["checked"] = {s: t for s, t in checked.items() if s in uni}
    data["updated"] = int(time.time())
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(OUT)
    return data


if __name__ == "__main__":
    import server
    if not contact():
        CONTACT_FILE.write_text(input("SEC에 알릴 이메일 주소 (이 PC에만 저장): ").strip(), encoding="utf-8")
        if not contact():
            CONTACT_FILE.unlink()
            raise SystemExit("이메일 형식이 아니에요. 다시 실행해 주세요")
    d = collect(server.us_stocks()["rows"], budget=900)
    print(f"{len(d['items'])}개 회사를 tone.json에 저장했어요. GitHub에 올리면 사이트에 나와요")
