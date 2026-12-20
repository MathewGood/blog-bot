"""소재 자동 발굴 + 네이버 예약발행 파이프라인.

흐름: 소재 발굴(한국 트렌드 우선 — 구글 트렌드 ∪ 다음 실시간 80% + 뉴욕타임스 20%, 독자에 맞게 선별)
      → 글·사진 생성(생산 스레드) → 네이버 '예약 발행'(발행 스레드, 기본 13분 간격 슬롯)

생성과 발행을 따로 돌려 두 단계가 겹치게 한다(생성 중에 이전 글을 예약).
슬롯은 네이버 예약 UI의 분 단위(00·10·20…)에 맞춘 10분 격자 위에 둔다. 간격이 13분처럼 격자와 안 맞으면
평균이 그 간격이 되도록 가장 가까운 격자(10·20·10·10·20…분 간격)에 놓는다.
"""

from __future__ import annotations

import datetime as dt
import json
import queue
import re
import threading
import time

from . import config

STATE_FILE = config.ROOT / "autopilot_state.json"
MAX_COUNT = 20
GRID_MIN = 10              # 네이버 예약 UI의 분 선택 단위
DEFAULT_INTERVAL = 13      # 글과 글 사이 평균 간격(분) — 2026-10-30 사용자 지정
MIN_LEAD_MIN = 15          # 예약 시각은 지금부터 최소 이만큼 뒤여야 한다
DEFAULT_START_MIN = 20     # 첫 글은 지금부터 이 정도 뒤 격자 시각에

_LOCK = threading.Lock()
STOP = threading.Event()
STATE: dict = {"running": False, "items": [], "log": [], "message": ""}


# ─────────────────────────────────────────────────────────────
# 상태 · 로그
# ─────────────────────────────────────────────────────────────

def _log(msg: str):
    line = f"{dt.datetime.now():%H:%M:%S} {msg}"
    print(f"[autopilot] {msg}", flush=True)
    with _LOCK:
        STATE["log"].append(line)
        del STATE["log"][:-200]


def snapshot() -> dict:
    with _LOCK:
        return json.loads(json.dumps(STATE, ensure_ascii=False, default=str))


def _set(item: dict, **kw):
    with _LOCK:
        item.update(kw)


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"used": []}


def _remember(query: str, title: str, trend: str = "", draft: str = ""):
    st = _load_state()
    st.setdefault("used", []).append({"query": query, "title": title, "trend": trend, "draft": draft,
                                      "at": int(time.time())})
    st["used"] = st["used"][-300:]
    try:
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", (s or "").lower())


def used_titles(limit: int = 60) -> list:
    """이미 쓴 글 제목·소재 (중복 소재 방지용)."""
    out = [u.get("title") or u.get("query") or "" for u in reversed(_load_state().get("used", []))]
    try:
        for d in sorted(config.DRAFTS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:80]:
            pj = d / "post.json"
            if pj.exists():
                out.append(json.loads(pj.read_text(encoding="utf-8")).get("title", ""))
    except Exception:
        pass
    seen, uniq = set(), []
    for t in out:
        k = _norm(t)
        if t and k not in seen:
            seen.add(k)
            uniq.append(t)
    return uniq[:limit]


RECENT_DAYS = 2   # 이 기간에 블로그에 발행(·예약)된 글과 같은 글감은 고르지 않는다 (2026-12-20 사용자 지정)


def recent_published(days: int = RECENT_DAYS) -> list:
    """최근 days일 동안 블로그에 발행됐거나 예약된 글 → [{"title", "query", "trend"}].

    ① blogbot 초안 중 발행 기록(published.json)·예약 기록(reserved.json, 앞으로 나갈 예약 포함)이 기간 안인 것
    ② 네이버 블로그 공개 글 RSS에서 기간 안에 올라온 글 (blogbot 밖에서 직접 쓴 글까지)
    자동 예약 기록(autopilot_state)에서 같은 글의 주제문·트렌드 키워드를 찾아 붙인다."""
    import html as htmllib
    from email.utils import parsedate_to_datetime

    since = time.time() - days * 86400
    since_s = dt.datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M")
    used = _load_state().get("used", [])
    by_title = {_norm(u.get("title", "")): u for u in used if u.get("title")}
    by_draft = {u.get("draft"): u for u in used if u.get("draft")}
    out, seen = [], set()

    def add(title, draft=""):
        k = _norm(title)
        if not k or k in seen:
            return
        seen.add(k)
        u = by_draft.get(draft) or by_title.get(k) or {}
        out.append({"title": title, "query": u.get("query", ""), "trend": u.get("trend", "")})

    try:
        for d in config.DRAFTS_DIR.iterdir():
            if d.stat().st_mtime < since - 3 * 86400:    # 오래된 초안은 건너뜀 (빠르게)
                continue
            hit = False
            try:
                pub = json.loads((d / "published.json").read_text(encoding="utf-8"))
                hit = float(pub.get("at", 0)) >= since
            except Exception:
                pass
            try:
                res = json.loads((d / "reserved.json").read_text(encoding="utf-8"))
                hit = hit or str(res.get("at", "")) >= since_s
            except Exception:
                pass
            if hit:
                try:
                    add(json.loads((d / "post.json").read_text(encoding="utf-8")).get("title", ""), d.name)
                except Exception:
                    pass
    except Exception:
        pass
    try:
        import requests

        r = requests.get(f"https://rss.blog.naver.com/{config.NAVER_BLOG_ID}.xml", timeout=10)
        r.encoding = "utf-8"
        strip = lambda s: htmllib.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", s)).strip()
        for t, date in re.findall(r"<item>.*?<title>(.*?)</title>.*?<pubDate>(.*?)</pubDate>", r.text, re.S):
            try:
                if parsedate_to_datetime(strip(date)).timestamp() >= since:
                    add(strip(t))
            except Exception:
                continue
    except Exception:
        pass
    return out


def drop_recent_dups(items: list, recent: list, log=None, label: str = "") -> list:
    """고른 소재 중 최근 발행 글과 '같은 글감'인 것을 뺀다.
    1차: 글자 유사도(주제문·트렌드 키워드 vs 최근 글 제목·주제문·키워드) / 2차: AI가 같은 이슈인지 판정.
    AI 판정이 실패하면 1차 결과만 쓴다."""
    log = log or _log
    if not items or not recent:
        return items
    refs = [x for r in recent for x in (r["title"], r.get("query"), r.get("trend")) if x]
    keep, dropped = [], []
    for it in items:
        # 짧은 키워드(예: '금리', 'LP')는 아무 제목에나 들어 있어 글자 검사에서 빼고 AI 판정에 맡긴다
        tr = it.get("trend") or ""
        if _too_similar(it["query"], refs) or (len(_norm(tr)) >= 4 and _too_similar(tr, refs)):
            dropped.append((it, "제목·키워드 유사"))
        else:
            keep.append(it)
    if keep:
        from . import research

        rec_lines = "\n".join(f"{j}. {r['title']}" + (f" (키워드: {r['trend']})" if r.get("trend") else "")
                               for j, r in enumerate(recent[:80]))
        cand_lines = "\n".join(f"{i}. {it['query']}" + (f" (키워드: {it['trend']})" if it.get("trend") else "")
                                for i, it in enumerate(keep))
        prompt = ("한국 블로그 편집장으로서 중복 글감을 걸러라.\n"
                  f"[최근 {RECENT_DAYS}일 동안 이미 발행·예약한 글]\n{rec_lines}\n\n[새로 쓰려는 소재]\n{cand_lines}\n\n"
                  "새 소재 중 이미 발행한 글과 **같은 글감**인 것을 골라라. 같은 글감이란 같은 뉴스 이슈·같은 사건·같은 "
                  "핵심 대상(같은 제도 개편, 같은 회사의 같은 일, 같은 트렌드 키워드)을 다루는 것이다. 관점이나 제목이 달라도 "
                  "같은 이슈면 중복이다. 주제 유형만 같고 대상·사건이 다르면 중복이 아니다 — 예: 'LG에너지솔루션 해킹'과 "
                  "'실업급여 시스템 해킹'은 서로 다른 사건이라 중복 아님, '로또 1등 실수령액'과 '로또 당첨금 세금 계산'은 "
                  "같은 글감이라 중복. 확실할 때만 중복으로 골라라.\n"
                  'JSON만 출력: {"dup":[{"i":새 소재 번호,"with":이미 발행한 글 번호}]}')
        try:
            text = research.ask_json(prompt, max_tokens=1500, timeout=90)
            m = re.search(r"\{.*\}", text, re.S)
            dup = {}
            for d in (json.loads(m.group(0)).get("dup", []) if m else []):
                if isinstance(d, dict) and isinstance(d.get("i"), int) and 0 <= d["i"] < len(keep):
                    w = d.get("with")
                    dup[d["i"]] = recent[w]["title"] if isinstance(w, int) and 0 <= w < len(recent) else ""
            dropped += [(it, f"같은 글감: {dup[i][:30]}") for i, it in enumerate(keep) if i in dup]
            keep = [it for i, it in enumerate(keep) if i not in dup]
        except Exception as ex:
            log(f"  · 중복 글감 AI 판정 실패({str(ex)[:50]}) — 글자 유사도 검사만 적용")
    for it, why in dropped:
        log(f"  · {label}최근 {RECENT_DAYS}일 발행 글과 겹쳐 제외: {it['query'][:40]} ({why})")
    return keep


def _too_similar(query: str, used: list) -> bool:
    q = _norm(query)
    if not q:
        return True
    for u in used:
        n = _norm(u)
        if not n:
            continue
        if q in n or n in q:
            return True
        a, b = set(q[i:i + 2] for i in range(len(q) - 1)), set(n[i:i + 2] for i in range(len(n) - 1))
        if a and b and len(a & b) / max(1, min(len(a), len(b))) > 0.7:
            return True
    return False


# ─────────────────────────────────────────────────────────────
# 소재 발굴
#  · 독자 사연 대기열은 가장 후순위 — 트렌드·NYT 글이 요청 편수에 모자랄 때만 그 부족분을 맨 끝에 채운다(2026-11-03 사용자 지정).
#  · 트렌드 글(80%): 한국 트렌드를 우선 최대한 많이 확보하고, 모자란 만큼만 미국 → 일본 트렌드로 채운다(2026-12-09 사용자 지정, 이전 한국 5 : 미국 3 : 일본 2).
#    한국 후보: 구글 4시간 활성 항목(관련성순, 40개가 안 되면 24시간 활성 항목으로 보충) ∪ 다음 실시간 키워드.
#    양쪽에 오른 이슈는 우선 고려(2026-11-07 사용자 지정, 이전엔 교집합 우선).
#  · NYT 글(20%): 뉴욕타임스 피드에서 고른 글감. 트렌드가 모자라면 그만큼 NYT 글을 더 골라 독자 사연보다 먼저 채운다(2026-12-09 사용자 지정).
# ─────────────────────────────────────────────────────────────

TREND_TOP = 20          # 미국·일본 후보 수
KR_TOP = 40             # 한국 후보 수 — 4시간 목록이 모자라면 24시간 목록으로 보충
TREND_HOURS = 4
NYT_SHARE = 0.2
# 소재를 고를 때 몫보다 넉넉하게 더 달라고 하는 수 — 남는 소재는 다른 나라 몫·생성 실패 대비 여분으로 쓴다(2026-12-09 사용자 지정, 이전 +2/+1)
PICK_SPARE = 4
SRC_BOTH, SRC_GOOGLE, SRC_DAUM, SRC_NYT = "구글·다음 겹침", "구글", "다음", "NYT"
SRC_STORY = "독자 사연"
FOREIGN_GEOS = {"JP": "일본", "US": "미국"}
# 트렌드 글을 채우는 나라 순서 — 한국을 최대한 먼저, 모자라면 미국 → 일본 (2026-12-09 사용자 지정, 이전 비율 5:3:2)
GEO_ORDER = ("KR", "US", "JP")
GEO_LABEL = {"KR": "한국", "US": "미국", "JP": "일본"}
SRC_FOREIGN = {g: f"구글 {n}" for g, n in FOREIGN_GEOS.items()}

_AUD_DESC = {
    "women": "40~65세 여성 (건강, 가계와 노후, 부모·자녀, 일상 선택, 교양에 관심)",
    "worker": "40~65세 직장인 (출퇴근 시간대에 휴대전화로 읽음. 커리어·직장 생활, 재테크와 노후 준비, "
              "건강 관리, 업무에 쓰는 AI·기술, 경제 흐름에 관심)",
    "worker_young": "30~40대 직장인 (출퇴근 시간대에 휴대전화로 읽음. 커리어 성장·이직·연봉, 내 집 마련·전세·대출, "
                    "맞벌이·육아, 재테크(ETF·연금저축), 업무에 쓰는 AI·기술, 번아웃·운동 같은 건강에 관심)",
}


def split_counts(n: int) -> tuple:
    """전체 n편 → (트렌드 글 수, NYT 글 수). NYT는 20%(3편 이상일 때 최소 1편)."""
    nyt = int(n * NYT_SHARE + 0.5) if n >= 3 else 0
    return n - nyt, nyt


# 소재 고르기용 '관련 뉴스 제목' 검색 결과를 잠시 재사용한다 — 자동 예약을 하루 여러 번 돌리면
# 같은 트렌드 키워드를 매번 다시 검색해(실행당 약 40회 × $0.003) 검색 비용의 1/3을 차지했다(2026-11 실측).
_TITLE_CACHE: dict = {}
_TITLE_TTL = 6 * 3600


def _kimi_ok() -> bool:
    from . import llm_guard

    return bool(config.KIMI_API_KEY) and not llm_guard.provider_blocked("kimi")


def _gnews_titles(query: str, n: int = 3) -> list:
    """구글 뉴스 RSS 검색(무료·키 불필요) — 최근 14일 뉴스 제목. Kimi를 못 쓸 때 소재 고르기용 맥락으로 쓴다."""
    import feedparser
    import requests

    from . import trends

    kw = re.sub(r"\s*(최근 이슈|latest news)$", "", query).strip()
    hl = "hl=en-US&gl=US&ceid=US:en" if kw.isascii() else "hl=ko&gl=KR&ceid=KR:ko"
    r = requests.get(f"https://news.google.com/rss/search?q={requests.utils.quote(kw + ' when:14d')}&{hl}",
                     headers=trends._UA, timeout=15)
    r.raise_for_status()
    out = []
    for e in feedparser.parse(r.content).entries:
        t = re.sub(r"\s+-\s+[^-]+$", "", e.get("title", "")).strip()   # 끝의 ' - 매체명' 제거
        if t and t not in out:
            out.append(t)
        if len(out) >= n:
            break
    return out


def _recent_titles(query: str) -> list:
    """최근 14일 뉴스 제목 3개 (Kimi Search Pro, 6시간 캐시). Kimi 키가 없거나 막혔거나 결과가 없으면
    구글 뉴스 RSS로 대신한다(2026-12-11 사용자 지정 — Kimi 없이도 트렌드 소재를 고른다). 모두 실패하면 빈 목록."""
    import time as _t

    from . import kimi_search

    hit = _TITLE_CACHE.get(query)
    if hit and _t.time() - hit[0] < _TITLE_TTL:
        return hit[1]
    titles = []
    if _kimi_ok():
        try:
            titles = [h.get("title", "") for h in (kimi_search.search_pro(query, days=14) or [])[:3] if h.get("title")]
        except Exception:
            titles = []
    if not titles:
        try:
            titles = _gnews_titles(query)
        except Exception:
            titles = []
    if titles:
        _TITLE_CACHE[query] = (_t.time(), titles)
    return titles


def _trend_candidates(log, geo: str = "KR") -> list:
    """구글 트렌드(4시간 기준) 활성 항목 + 각 키워드의 관련 뉴스 제목(맥락). geo: KR | JP | US.
    한국은 KR_TOP개까지 — 4시간 목록이 짧으면 24시간 활성 항목으로 보충한다."""
    from . import kimi_search, trends

    label = FOREIGN_GEOS.get(geo, "한국")
    items = trends.fetch(geo, KR_TOP if geo == "KR" else TREND_TOP, hours=TREND_HOURS)
    # 4시간 목록이 비거나 KR_TOP보다 적으면 24시간 목록으로 보충 (0개일 때도 시도)
    if geo == "KR" and len(items) < KR_TOP:
        have = {i["term"] for i in items}
        try:
            more = [i for i in trends.fetch(geo, KR_TOP * 2, hours=24) if i["term"] not in have]
        except Exception:
            more = []
        for it in more[:KR_TOP - len(items)]:
            items.append(dict(it, rank=len(items) + 1, day=True))
    if not items:
        if geo == "KR":
            raise RuntimeError("구글 트렌드 목록을 가져오지 못했습니다(4시간·24시간 모두 빈 상태).")
        log(f"  · 구글 트렌드({label})를 가져오지 못해 건너뜁니다")
        return []
    for it in items:
        it["geo"] = geo
    log(f"구글 트렌드({label}, {TREND_HOURS}시간" + (", 모자란 만큼 24시간" if any(i.get("day") for i in items) else "")
        + f") 1~{len(items)}위: " + ", ".join(f"{i['rank']}.{i['term']}" for i in items))

    def news(it):
        q = f"{it['term']} 최근 이슈" if geo == "KR" else f"{it['term']} latest news"
        return _recent_titles(q) or it["related"]

    import concurrent.futures as cf

    with cf.ThreadPoolExecutor(max_workers=6) as pool:
        for it, titles in zip(items, pool.map(news, items)):
            it["news"] = titles
    return items


def _find_overlap(google: list, daum: list, log) -> list:
    """구글 후보 중 다음 실시간 트렌드에도 오른 이슈 → 해당 후보에 daum 키워드를 붙여 반환.

    두 목록 모두 관련 뉴스 제목을 붙여 Kimi가 '같은 사건·같은 인물의 같은 뉴스'인지 엄격히 판정한다.
    낱말만 비슷한 것(예: 재혼 소식 ↔ 드라마 '재혼 황후')은 겹침이 아니다.
    AI를 못 쓰면 키워드가 사실상 같은 경우(길이 3자 이상 포함 관계)만 인정한다."""
    from . import kimi_search, research

    hit: dict = {}
    for g in google:
        gn = _norm(g["term"])
        for d in daum:
            dn = _norm(d["term"])
            short = min(len(gn), len(dn))
            if short >= 3 and (gn == dn or gn in dn or dn in gn):
                hit[g["rank"]] = d["term"]
                break
    if daum:
        try:
            def dctx(d):
                return _recent_titles(f"{d['term']} 최근 이슈")

            import concurrent.futures as cf

            with cf.ThreadPoolExecutor(max_workers=5) as pool:
                for d, t in zip(daum, pool.map(dctx, daum)):
                    d["news"] = t
            g_lines = "\n".join(f"{g['rank']}위 | {g['term']} | 뉴스: {' / '.join(g.get('news') or g['related'])[:200]}"
                                for g in google)
            d_lines = "\n".join(f"- {d['term']} | 뉴스: {' / '.join(d.get('news', []))[:200]}" for d in daum)
            text = research.ask_json((
                "[구글]의 급상승 검색어와 [다음] 실시간 트렌드 키워드 중, **같은 사건·같은 인물의 같은 뉴스**를 가리키는 쌍만 "
                "골라라. 각 키워드의 뉴스 제목으로 실제로 같은 이슈인지 확인하라. 표현이 달라도 같은 뉴스면 인정하지만, "
                "낱말만 같거나 막연히 비슷한 주제는 제외한다(예: 연예인의 재혼 소식과 드라마 제목 '재혼 황후'는 다른 이슈). "
                "확실하지 않으면 제외하라. 없으면 빈 배열.\n\n"
                f"[구글]\n{g_lines}\n\n[다음]\n{d_lines}\n\n"
                'JSON만 출력: {"matches":[{"google_rank":숫자,"daum":"다음 키워드","reason":"같은 뉴스 한 줄"}]}'),
                max_tokens=1500, timeout=90)
            m = re.search(r"\{.*\}", text, re.S)
            terms = {d["term"] for d in daum}
            for x in (json.loads(m.group(0)).get("matches", []) if m else []):
                if isinstance(x, dict) and x.get("daum") in terms:
                    hit.setdefault(int(x.get("google_rank", -1)), x["daum"])
                    log(f"  · 겹침 판정: {x.get('google_rank')}위 ↔ {x['daum']} — {str(x.get('reason', ''))[:60]}")
        except Exception as ex:
            log(f"  · 겹침 판정 AI 실패({str(ex)[:60]}) — 키워드가 같은 경우만 겹침으로 인정")
    return [dict(g, daum=hit[g["rank"]]) for g in google if g["rank"] in hit]


def _nyt_candidates(cats: list, log, wide: bool = False) -> list:
    """NYT 피드 헤드라인. wide=True(자동 예약 기본)면 분야별 피드 전부·피드당 12건으로 넓혀 넉넉히 고른다."""
    import feedparser

    out = []
    for cat in cats:
        for feed_url in config.NYT_FEEDS.get(cat, [])[:(None if wide else 2)]:
            try:
                for e in feedparser.parse(feed_url).entries[:(12 if wide else 6)]:
                    out.append({"category": cat, "title": e.get("title", ""),
                                "summary": re.sub(r"<[^>]+>", "", e.get("summary", ""))[:200]})
            except Exception as ex:
                log(f"  · NYT 피드 실패({cat}): {str(ex)[:50]}")
    return [c for c in out if c["title"]]


def _pick(cands: list, used: list, cats: list, want: int, audience: str, kind: str, eager: bool = False,
          recent: list = None) -> list:
    """Kimi가 독자에게 맞는 소재를 주제문으로 고른다. kind: 'trend' | 'nyt'."""
    from . import research

    cat_names = ", ".join(f"{k}={config.CATEGORIES[k]}" for k in cats)
    who = _AUD_DESC[audience]
    if kind == "trend":
        lines = "\n".join(
            (f"한국(다음 실시간) {c['rank']}위 | {c['term']} | 관련: {' / '.join(c.get('news') or [])[:160]}"
             if c.get("daum_only") else
             f"{FOREIGN_GEOS.get(c.get('geo'), '한국')}(구글) {c['rank']}위 | {c['term']} | 다음 실시간: {c.get('daum', '-')} | 관련: "
             f"{' / '.join(c.get('news') or c['related'])[:160]}") for c in cands)
        head = (f"아래는 구글 트렌드(한국·일본·미국, 4시간 기준) 급상승 검색어다. **이 목록 안에서만** 블로그 글 소재를 골라라"
                f"(최대 {want}개, 한 키워드는 한 번만). 독자에게 맞지 않는 키워드는 억지로 쓰지 말고 건너뛰어라 — 개수가 모자라도 된다. "
                "나라 구분 없이 순위가 높은 것을 우선하되, 일본·미국 키워드는 한국 독자가 읽을 만한 이슈일 때만 고르고 "
                "일본어·영어 키워드는 뜻을 풀어 한국어 주제문으로 써라. 한국 키워드는 구글과 다음 실시간 두 목록의 합집합이며, "
                "'다음 실시간' 칸에 값이 있는 구글 키워드는 두 곳에서 동시에 뜬 이슈이므로 우선 고려하라. 같은 이슈를 가리키는 키워드는 한 번만 골라라.\n"
                "스포츠(경기·선수·구단 이슈)도 소재로 쓴다 — 경기 결과 속보를 옮기지 말고 팬·직장인의 생활, 지역 경제, 문화 현상 같은 "
                "관점의 주제문으로 바꾸고, 분야 키는 society(사회·문화)로 둔다.\n"
                "건너뛸 것: 연예인 사생활·가십, 정당 간 정치 공방, 사건사고 속보, 특정 종목 투자 권유, "
                "의미가 불분명한 단어.\n"
                "고를 때: 키워드가 가리키는 이슈를 독자의 생활·일 관점의 주제문으로 바꿔라(25~50자). 뉴스 제목을 그대로 쓰지 말고 "
                "자료 조사가 가능한 구체적 주제여야 한다.")
        if eager:
            head += (f"\n한국 트렌드는 **가능한 한 많이**(최대 {want}개) 골라라. 위 '건너뛸 것'이 아니라면, 키워드가 다소 가벼워 보여도 "
                     "독자의 일·돈·생활과 이어지는 관점(비용, 일자리, 소비, 제도, 건강 등)을 찾아 주제문으로 만들어라.")
        key = "trend"
    else:
        lines = "\n".join(f"- [{c['category']}] {c['title']} — {c['summary']}" for c in cands[:120])
        head = (f"아래는 뉴욕타임스 최근 기사 헤드라인이다. 한국 독자에게 의미 있는 글감 {want}개를 골라라. "
                "기사를 번역하지 말고 한국 독자 관점의 주제문(25~50자)으로 다시 써라. 정치 편향·투자 종목 권유는 피하라. "
                "자료 조사가 가능한 구체적 주제여야 한다.")
        key = "title"
    prompt = (
        f"당신은 한국 네이버 블로그 편집장이다. 독자는 {who}이다.\n{head}\n"
        "아래 '이미 쓴 글'과 겹치지 마라. 특히 '최근 발행 글'과 같은 이슈·같은 키워드는 관점을 바꿔도 고르지 마라.\n"
        f"분야 키: {cat_names}.\n\n[후보]\n{lines}\n\n"
        + (f"[최근 {RECENT_DAYS}일 발행·예약 글 — 같은 글감 금지]\n" + "\n".join(f"- {r['title']}" for r in (recent or [])[:80]) + "\n\n"
           if recent else "")
        + "[이미 쓴 글]\n" + "\n".join(f"- {t}" for t in used[:40]) +
        '\n\nJSON만 출력: {"topics":[{"trend":"원래 키워드 또는 기사 제목","category":"분야키","query":"주제문",'
        '"angle":"돈과 자본의 흐름 관점 한 줄(누가 얻고 누가 지불하나, 돈이 어디로 가는가)"}]}')
    text = research.ask_json(prompt, max_tokens=3000, timeout=120)
    m = re.search(r"\{.*\}", text, re.S)
    data = json.loads(m.group(0)) if m else {}
    return [t for t in data.get("topics", []) if isinstance(t, dict)]


def _clean(picked: list, cats: list, used: list, seen_q: list, source) -> list:
    """source: 라벨 문자열, 또는 원래 키워드(trend)를 받아 라벨을 돌려주는 함수."""
    out, seen_t = [], set()
    for p in picked:
        q = (p.get("query") or "").strip()
        t = str(p.get("trend") or "")
        if p.get("category") not in cats or not q or t in seen_t or _too_similar(q, used + seen_q):
            continue
        seen_q.append(q)
        seen_t.add(t)
        out.append({"category": p["category"], "query": q, "angle": (p.get("angle") or "").strip(),
                    "trend": t, "source": source(t) if callable(source) else source})
    return out


def _interleave(items: list, cats: list) -> list:
    """분야가 번갈아 나오도록 섞는다."""
    buckets = {c: [i for i in items if i["category"] == c] for c in cats}
    out = []
    while any(buckets.values()):
        for c in cats:
            if buckets[c]:
                out.append(buckets[c].pop(0))
    return out


def discover_topics(n: int, categories: list, audience: str = "women", fill: bool = False, log=None,
                    only_stories: str = "") -> dict:
    """소재 발굴 → {"primary": [...n편 순서], "spare": [...실패 대비 여분]}.

    트렌드 글: 한국 트렌드(구글 4시간+24시간 보충 ∪ 다음 실시간)를 최대한 많이 먼저, 모자라면 미국 → 일본. 한국은 다음 실시간과 겹친 이슈 우선, 모자라면 한국 구글 상위로
    채운다(fill 인자는 호환용으로 남겨 두었고 항상 채운다). 나라 몫이 비면 다른 나라 소재로 채움.
    NYT 글: 전체의 20%.
    only_stories="pann": 트렌드·NYT 없이 판 인기글 사연 대기열에서만 고른다(2시간 자동 작성용)."""
    from . import trends

    log = log or _log
    cats = [c for c in categories if c in config.CATEGORIES] or list(config.CATEGORIES)
    used, seen_q = used_titles(), []
    recent = [] if only_stories else recent_published()
    if not only_stories:
        log(f"최근 {RECENT_DAYS}일 발행·예약 글 {len(recent)}편과 같은 글감은 고르지 않습니다")
    trend_n, nyt_n = split_counts(n)
    # 독자 사연은 트렌드·NYT 소재가 모자랄 때만 쓴다 (아래에서 부족분만 채움)
    from . import pann_feed, stories

    # 구글 드라이브의 네이트 판 인기글 파일에서 새 글을 가져와 대기열에 넣는다(이미 본 글은 건너뜀)
    try:
        r = pann_feed.sync(log)
        log(f"판 인기글: 새 글 {r['new']}편 중 대기열 {r['queued']}편 추가 (중복·부적합 {r['dup'] + r['skipped']}편)")
    except Exception as ex:
        log(f"판 인기글 가져오기 실패({str(ex)[:60]}) — 대기열에 있는 사연만 사용")
    # 직접 넣은 사연이 먼저, 판 출신은 1회 최대 MAX_PER_RUN편
    queue = [] if only_stories else [s for s in stories.all_items() if not s.get("pann_id")]
    queue += [s for s in stories.all_items() if s.get("pann_id")][:pann_feed.MAX_PER_RUN]

    def story_items_for(k: int) -> list:
        out = []
        for st in queue[:k]:
            out.append({"category": st["category"], "query": st["query"], "angle": st.get("angle", ""),
                        "trend": "", "source": SRC_STORY, "story_id": st["id"]})
            seen_q.append(st["query"])
        return out

    # Kimi 키가 없어도 트렌드·NYT 소재는 그대로 고른다 — 고르기는 Gemini·Haiku, 키워드 맥락은 구글 뉴스 RSS로 대신(2026-12-11 사용자 지정)
    if not _kimi_ok() and not only_stories:
        log("Kimi를 쓸 수 없어 트렌드 키워드의 관련 뉴스는 구글 뉴스 RSS로 가져옵니다")

    if only_stories:
        items = story_items_for(n)
        log(f"독자: {config.AUDIENCES[audience]['label']} | 판 인기글 사연 {len(items)}편 (트렌드·NYT 제외)")
        return {"primary": items[:n], "spare": []}
    log(f"독자: {config.AUDIENCES[audience]['label']} | 트렌드 글 {trend_n}편 + NYT 글 {nyt_n}편 "
        f"(트렌드가 모자라면 NYT 글로, 그래도 모자라면 독자 사연 {len(queue)}편 대기 중에서 채움)")

    trend_items = []
    if trend_n:
        google = _trend_candidates(log)
        daum = trends.daum_realtime()
        log(f"다음 실시간 트렌드({len(daum)}개): " + ", ".join(f"{d['rank']}.{d['term']}" for d in daum))
        both = _find_overlap(google, daum, log)
        log(f"겹치는 이슈 {len(both)}개: " + (", ".join(f"{b['rank']}위 {b['term']}↔{b['daum']}" for b in both) or "없음"))
        for b in both:
            b["geo"] = "KR"
        log(f"트렌드 글 {trend_n}편: 한국 트렌드를 최대한 많이 먼저, 모자라면 미국 → 일본 트렌드로 채움")
        picked = {g: [] for g in GEO_ORDER}
        # 한국: 구글 ∪ 다음 실시간(합집합)에서 고른다. 양쪽에 오른 이슈는 후보에 표시해 우선 고려하게 한다
        both_by_rank = {b_["rank"]: b_ for b_ in both}
        matched_daum = {b_["daum"] for b_ in both}
        pool = [both_by_rank.get(g["rank"], g) for g in google]
        for g in pool:
            g["geo"] = "KR"
        daum_only = [{"rank": d["rank"], "term": d["term"], "related": [], "news": d.get("news") or [],
                      "geo": "KR", "daum_only": True} for d in daum if d["term"] not in matched_daum]
        pool += daum_only
        log(f"한국 후보 합집합 {len(pool)}개 (구글 {len(google)} + 다음 단독 {len(daum_only)}, 그중 양쪽 {len(both)})")
        origin = {x["term"]: (SRC_DAUM if x.get("daum_only") else SRC_BOTH if x.get("daum") else SRC_GOOGLE) for x in pool}

        def kr_label(t):
            if t in origin:
                return origin[t]
            for k, v in origin.items():
                if k and (k in t or t in k):
                    return v
            return SRC_GOOGLE

        picked["KR"] = drop_recent_dups(
            _clean(_pick(pool, used, cats, trend_n + PICK_SPARE, audience, "trend", eager=True, recent=recent),
                   cats, used, seen_q, kr_label), recent, log, "한국 트렌드: ")
        n_src = {x: sum(1 for p_ in picked["KR"] if p_["source"] == x) for x in (SRC_BOTH, SRC_GOOGLE, SRC_DAUM)}
        log("  · 한국 소재 출처: " + ", ".join(f"{k} {v}개" for k, v in n_src.items()))
        lack = trend_n - len(picked["KR"])
        for geo in ("US", "JP"):                 # 한국이 모자란 만큼만 미국 → 일본 트렌드를 가져와 고른다
            if lack <= 0:
                break
            try:
                cands = _trend_candidates(log, geo)
            except Exception as ex:
                log(f"  · 구글 트렌드({FOREIGN_GEOS[geo]}) 실패({str(ex)[:50]}) — 건너뜁니다")
                continue
            if cands:
                picked[geo] = drop_recent_dups(
                    _clean(_pick(cands, used, cats, lack + 2, audience, "trend", recent=recent),
                           cats, used, seen_q, SRC_FOREIGN[geo]), recent, log, f"{GEO_LABEL[geo]} 트렌드: ")
                lack -= len(picked[geo])
        mains, room = {}, trend_n
        for g in GEO_ORDER:
            mains[g] = picked[g][:room]
            room -= len(mains[g])
        extras = {g: picked[g][len(mains[g]):] for g in GEO_ORDER}
        log("  · 트렌드 소재: " + ", ".join(f"{GEO_LABEL[g]} {len(mains[g])}편" for g in GEO_ORDER)
            + f" (한국 선별 {len(picked['KR'])}개)")
        if room > 0:
            log(f"  · 트렌드 소재가 모자라 {room}편 부족합니다")
        merged = []                              # 나라가 번갈아 나오도록 섞고, 분야도 번갈아 나오게 한다
        for k in range(max([len(v) for v in mains.values()] + [0])):
            merged += [mains[g][k] for g in GEO_ORDER if k < len(mains[g])]
        trend_items = _interleave(merged, cats) + [it for g in GEO_ORDER for it in extras[g]]

    # 트렌드가 모자라면 그만큼 NYT 글을 더 고른다 — 독자 사연보다 먼저 채운다(2026-12-09 사용자 지정)
    nyt_extra = max(0, n - min(len(trend_items), trend_n) - nyt_n)
    if nyt_extra:
        log(f"  · 트렌드가 {nyt_extra}편 모자라 NYT 글을 {nyt_n}편 → {nyt_n + nyt_extra}편으로 늘려 고릅니다")
    nyt_items = []
    if nyt_n or nyt_extra:
        try:
            nyt_items = drop_recent_dups(
                _clean(_pick(_nyt_candidates(cats, log, wide=True), used, cats,
                             nyt_n + nyt_extra + PICK_SPARE, audience, "nyt", recent=recent),
                       cats, used, seen_q, SRC_NYT), recent, log, "NYT: ")
        except Exception as ex:
            log(f"  · NYT 소재 선별 실패({str(ex)[:70]}) — NYT 글은 건너뜁니다")

    t_main, t_spare = trend_items[:trend_n], trend_items[trend_n:]
    n_main, n_spare = nyt_items[:nyt_n], nyt_items[nyt_n:]
    primary = list(t_main)
    total = len(primary) + len(n_main)
    for j, it in enumerate(n_main):        # NYT 글은 중간중간 고르게 끼워 넣는다
        primary.insert(min(len(primary), int(round((j + 1) * total / (len(n_main) + 1)))), it)
    n_fill = n_spare[:max(0, n - len(primary))]   # 트렌드가 모자란 만큼 NYT 글로 먼저 채운다
    n_spare = n_spare[len(n_fill):]
    primary += n_fill
    story_items = story_items_for(max(0, n - len(primary)))   # 그래도 모자란 만큼만 사연으로 채운다
    primary += story_items                 # 독자 사연은 가장 후순위 — 맨 끝에 배치
    log(f"소재 확정: 독자 사연 {len(story_items)}개 + 트렌드 {len(t_main)}개 + NYT {len(n_main) + len(n_fill)}개"
        + (f"(부족분 {len(n_fill)}편 포함)" if n_fill else "") + f" (요청 {n}편)")
    return {"primary": primary, "spare": t_spare + n_spare}


# ─────────────────────────────────────────────────────────────
# 슬롯 계산
# ─────────────────────────────────────────────────────────────

def ceil_grid(t: dt.datetime, step: int = 10) -> dt.datetime:
    t = t.replace(second=0, microsecond=0)
    extra = (-t.minute) % step
    return t + dt.timedelta(minutes=extra)


def first_slot(start_in_min: int = DEFAULT_START_MIN, step: int = 10) -> dt.datetime:
    return ceil_grid(dt.datetime.now() + dt.timedelta(minutes=max(start_in_min, MIN_LEAD_MIN)), step)


def slot_for(i: int, start: dt.datetime, step: int, last: dt.datetime = None) -> dt.datetime:
    """i번째 글의 예약 시각. step은 평균 간격(분)이고 시각은 10분 격자에 맞춘다(13분 → 10·20·10·10·20…).
    생산이 늦어 시각이 임박·경과했으면 가장 가까운 유효 격자로 미룬다."""
    offset = int(step * i / GRID_MIN + 0.5) * GRID_MIN
    slot = start + dt.timedelta(minutes=offset)
    floor = ceil_grid(dt.datetime.now() + dt.timedelta(minutes=MIN_LEAD_MIN), GRID_MIN)
    if slot < floor:
        slot = floor
    if last is not None and slot <= last:
        slot = last + dt.timedelta(minutes=GRID_MIN)
    return slot


# ─────────────────────────────────────────────────────────────
# 실행
# ─────────────────────────────────────────────────────────────

def start(count: int, categories: list, generate_fn, publish_fn, interval: int = DEFAULT_INTERVAL,
          start_in_min: int = DEFAULT_START_MIN, audience: str = None, fill: bool = False,
          only_stories: str = "", first_at: dt.datetime = None) -> dict:
    """백그라운드로 시작한다. generate_fn(query, category, angle, audience) → draft 이름,
    publish_fn(draft 이름, 예약 시각) → None (실패 시 예외).

    audience: 생략하면 지금 시각으로 정한다(06~09시·18~22시 직장인, 그 외 여성).
    first_at: 첫 글의 예약 시각을 직접 지정(10분 격자로 올림). 없으면 지금부터 start_in_min 뒤."""
    audience = audience if audience in config.AUDIENCES else config.audience_for()
    count = max(1, min(int(count), MAX_COUNT))
    interval = max(GRID_MIN, int(interval))
    with _LOCK:
        if STATE.get("running"):
            raise RuntimeError("이미 자동 예약이 진행 중입니다.")
        STATE.clear()
        STATE.update({"running": True, "started": time.time(), "count": count, "interval": interval,
                      "categories": list(categories), "items": [], "log": [], "message": "소재 발굴 중",
                      "audience": config.AUDIENCES[audience]["label"], "fill": bool(fill),
                      "only_stories": only_stories})
    STOP.clear()
    t0 = ceil_grid(first_at, GRID_MIN) if first_at else first_slot(start_in_min)
    threading.Thread(target=_run, args=(count, categories, generate_fn, publish_fn, interval, t0, audience, fill, only_stories),
                     daemon=True).start()
    return {"first_slot": t0.strftime("%m/%d %H:%M"), "count": count, "interval": interval,
            "audience": config.AUDIENCES[audience]["label"]}


def stop():
    STOP.set()
    _log("중지 요청 — 진행 중인 단계가 끝나면 멈춥니다")


def _run(count, categories, generate_fn, publish_fn, interval, t0, audience="women", fill=False, only_stories=""):
    try:
        found = discover_topics(count, categories, audience, fill, only_stories=only_stories)
        topics, spare = found["primary"], found["spare"]
        if not topics and only_stories:
            raise RuntimeError("새로 쓸 판 인기글 사연이 없습니다 (이미 쓴 글·사연이 아닌 글·중복은 제외됨).")
        if not topics:
            raise RuntimeError("조건에 맞는 소재가 없습니다 (구글 트렌드와 다음 실시간 트렌드 합집합 중 "
                               "독자에게 맞는 것이 없음).")
        n = len(topics)
        if n < count:
            _log(f"⚠ 조건에 맞는 소재가 {n}개뿐이라 {n}편만 진행합니다 (요청 {count}편)")
        _log(f"{n}편 생성·예약 시작 (첫 예약 {t0:%m/%d %H:%M}, 평균 {interval}분 간격)")
        for k, t in enumerate(topics):
            with _LOCK:
                STATE["items"].append({"i": k, "category": t["category"], "query": t["query"],
                                       "angle": t.get("angle", ""), "source": t.get("source", ""),
                                       "story_id": t.get("story_id", ""),
                                       "status": "대기", "draft": "", "title": "", "slot": "", "error": ""})
        with _LOCK:
            items = STATE["items"]
        q: queue.Queue = queue.Queue(maxsize=2)
        producer = threading.Thread(target=_produce, args=(items, spare, generate_fn, q, audience), daemon=True)
        producer.start()
        _consume(items, publish_fn, q, interval, t0)
        producer.join(timeout=5)
        done = sum(1 for i in items if i["status"] == "예약완료")
        with _LOCK:
            STATE["message"] = f"완료: {done}/{len(items)}편 예약" + (f" (요청 {count}편)" if len(items) < count else "")
    except Exception as e:
        _log(f"✗ 중단: {e}")
        with _LOCK:
            STATE["message"] = f"중단: {str(e)[:120]}"
    finally:
        with _LOCK:
            STATE["running"] = False


def _produce(items, spare, generate_fn, q: queue.Queue, audience="women"):
    fails = 0
    spare = list(spare)
    for item in items:
        while True:
            if STOP.is_set():
                q.put(None)
                return
            _set(item, status="생성중")
            _log(f"[{item['i'] + 1}] 생성 시작: {item['query']}")
            try:
                draft = generate_fn(item["query"], item["category"], item.get("angle", ""), audience,
                                    item.get("story_id"))
                title = ""
                try:
                    title = json.loads((config.DRAFTS_DIR / draft / "post.json").read_text(encoding="utf-8")).get("title", "")
                except Exception:
                    pass
                _remember(item["query"], title, item.get("trend", ""), draft)
                if item.get("story_id"):
                    from . import stories
                    stories.remove(item["story_id"])  # 글이 만들어진 사연은 대기열에서 뺀다
                _set(item, status="발행대기", draft=draft, title=title)
                _log(f"[{item['i'] + 1}] 생성 완료: {title or draft}")
                fails = 0
                q.put(item)
                break
            except Exception as e:
                fails += 1
                _set(item, error=str(e)[:160])
                _log(f"[{item['i'] + 1}] ✗ 생성 실패: {str(e)[:120]}")
                if fails >= 3:
                    _set(item, status="실패")
                    _log("연속 3회 실패 — 자동 예약을 멈춥니다")
                    STOP.set()
                    q.put(None)
                    return
                same = [s for s in spare if s.get("source") == item.get("source")] or spare
                if same:
                    nxt = same[0]
                    spare.remove(nxt)
                    _set(item, query=nxt["query"], category=nxt["category"], angle=nxt.get("angle", ""),
                         source=nxt.get("source", ""), story_id=nxt.get("story_id", ""), error="")
                    _log(f"[{item['i'] + 1}] 여분 소재로 교체: {nxt['query']}")
                else:
                    _set(item, status="실패")
                    break
    q.put(None)


def _consume(items, publish_fn, q: queue.Queue, interval, t0):
    last = None
    while True:
        item = q.get()
        if item is None:
            return
        if STOP.is_set():
            _set(item, status="중지됨")
            continue
        slot = slot_for(item["i"], t0, interval, last)
        _set(item, status="예약중", slot=slot.strftime("%m/%d %H:%M"))
        _log(f"[{item['i'] + 1}] 네이버 예약 등록 중 → {slot:%m/%d %H:%M}")
        try:
            slot = publish_fn(item["draft"], slot) or slot  # 잠금 대기로 시각이 밀렸으면 실제 값
            last = slot
            _set(item, slot=slot.strftime("%m/%d %H:%M"))
            _set(item, status="예약완료")
            _log(f"[{item['i'] + 1}] ✓ 예약 완료 {slot:%m/%d %H:%M} — {item['title'][:30]}")
        except Exception as e:
            _set(item, status="예약실패", error=str(e)[:160])
            _log(f"[{item['i'] + 1}] ✗ 예약 실패: {str(e)[:120]} (자동 재시도 후에도 실패 — Mac 알림을 남겼습니다. 초안은 ③에 그대로 있음)")
