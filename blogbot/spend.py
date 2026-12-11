"""이번 달 API 사용액 장부 — 상단 상태 표시줄용 (2026-12-11 사용자 결정).

OpenAI·Claude(Anthropic)·Gemini(Google Cloud)는 일반 API 키로 잔액을 조회할 수 없다
(OpenAI는 브라우저 세션 전용, Anthropic은 관리자 키로도 사용액만, Google은 결제 계정 권한 필요).
그래서 blogbot이 부른 호출의 비용을 한 곳에 모아 '이번 달 사용액'으로 보여 준다.
- Claude: anthropic SDK의 messages.create를 감싸 모든 호출을 자동으로 센다(스트리밍은 호출측에서 add_claude).
- Gemini·OpenAI: 각 호출 지점에서 add()로 비용을 더한다.
- Kimi는 실제 잔액 API가 있어 여기서 세지 않는다.
blogbot 밖에서 쓴 비용(다른 앱·콘솔 테스트)은 빠진다. 월 구분은 한국 시각 기준.
"""

from __future__ import annotations

import datetime as dt
import json
import threading

from . import config

FILE = config.ROOT / "spend_month.json"
_lock = threading.Lock()
_KST = dt.timezone(dt.timedelta(hours=9))
PROVIDERS = ("claude", "openai", "gemini")


def _month() -> str:
    return dt.datetime.now(_KST).strftime("%Y-%m")


def _load() -> dict:
    try:
        return json.loads(FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def add(provider: str, usd: float):
    if not usd or usd <= 0:
        return
    try:
        with _lock:
            data = _load()
            m = data.setdefault(_month(), {})
            m[provider] = round(m.get(provider, 0.0) + float(usd), 6)
            # 최근 13개월만 남긴다
            for k in sorted(data)[:-13]:
                data.pop(k, None)
            FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def month(key: str = None) -> dict:
    """{'claude': $, 'openai': $, 'gemini': $, 'month': 'YYYY-MM', 'since': 'YYYY-MM-DD'}"""
    data = _load()
    key = key or _month()
    m = data.get(key, {})
    out = {p: round(m.get(p, 0.0), 2) for p in PROVIDERS}
    out["month"] = key
    out["since"] = data.get("_since", "")
    return out


def add_claude(usage, model: str):
    """Anthropic 응답의 usage 객체 → 비용을 더한다."""
    from . import usage_log

    try:
        stu = getattr(usage, "server_tool_use", None)
        searches = (getattr(stu, "web_search_requests", 0) or 0) if stu else 0
        add("claude", usage_log.claude_cost(model or "", usage.input_tokens or 0,
                                            usage.output_tokens or 0, searches))
    except Exception:
        pass


def add_openai_responses(d: dict, model: str):
    """OpenAI Responses API 응답(dict) → 비용을 더한다."""
    from . import ai_images

    try:
        add("openai", ai_images._cost(model, d.get("usage", {}) or {}))
    except Exception:
        pass


def install_claude_hook():
    """anthropic의 Messages.create를 감싸 비스트리밍 호출 비용을 자동으로 장부에 넣는다 (한 번만)."""
    try:
        from anthropic.resources.messages import Messages
    except Exception:
        return
    if getattr(Messages.create, "_spend_hooked", False):
        return
    orig = Messages.create

    def create(self, *a, **kw):
        resp = orig(self, *a, **kw)
        if not kw.get("stream") and getattr(resp, "usage", None) is not None:
            add_claude(resp.usage, kw.get("model") or getattr(resp, "model", ""))
        return resp

    create._spend_hooked = True
    Messages.create = create


def backfill_from_usage_log():
    """처음 한 번: 이번 달 usage_log의 Gemini 기록(연결 첫날부터 빠짐없이 기록됨)으로 Gemini 사용액을 채운다."""
    from . import usage_log

    data = _load()
    if data.get("_since"):
        return
    start = dt.datetime.now(_KST).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    total = 0.0
    for o in usage_log._read(start):
        if o.get("ev") == "call" and o.get("provider") == "gemini" and o.get("ok"):
            total += usage_log.gemini_cost(o.get("model", ""), o.get("in", 0), o.get("out", 0), o.get("ts"))
    with _lock:
        data = _load()
        if data.get("_since"):
            return
        data["_since"] = dt.datetime.now(_KST).strftime("%Y-%m-%d")
        m = data.setdefault(_month(), {})
        m["gemini"] = round(m.get("gemini", 0.0) + total, 6)
        FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
