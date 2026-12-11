"""Gemini Developer API (Google AI Studio) — REST 호출 한 곳.

Haiku 5.5 다음의 대체 경로로 쓴다 (Haiku → Gemini → Kimi).
- SDK 없이 requests로 generateContent를 부른다 (기존 Kimi·EXAONE 호출과 같은 방식).
- Google 검색 그라운딩은 쓰지 않는다: 그라운딩 결과를 보여 줄 때 검색 제안 표시 등 약관 조건이 있어
  자동 발행 글에는 맞지 않는다. 검색은 기존 Kimi Search Pro가 맡는다.
- 크레딧·키 오류는 llm_guard에 'gemini'로 기록해 상태 표시줄에 보이고, 쿨다운 동안 건너뛴다.
"""

from __future__ import annotations

import json
import re

import requests

from . import config, usage_log

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiBlocked(RuntimeError):
    """Gemini가 안전 필터 등으로 답을 내지 않음."""


class GeminiBadJSON(RuntimeError):
    """JSON 모드인데 요청한 형식과 다르게 답함 (호출측은 다음 모델로 넘어간다)."""


def _template(hint: str) -> str:
    """프롬프트의 마지막 'JSON만 출력' 뒤 형식 예시 {…}를 괄호 짝을 맞춰 잘라낸다."""
    i = hint.rfind("JSON만 출력")
    if i < 0:
        return ""
    j = hint.find("{", i)
    if j < 0:
        return ""
    depth = 0
    for k in range(j, len(hint)):
        if hint[k] == "{":
            depth += 1
        elif hint[k] == "}":
            depth -= 1
            if depth == 0:
                return hint[j:k + 1]
    return ""


def normalize_json(text: str, hint: str) -> str:
    """Gemini JSON 응답을 요청 형식에 맞춘다 (2026-12-09 정기 예약 중단 원인).

    Gemini 3.5 Flash-Lite는 JSON 모드에서도 가끔 {"topics":[…]} 대신 배열 […]만 보내거나,
    필드 이름을 틀린다(query 자리에 trend를 두 번 쓰는 식). 호출측은 \\{.*\\} 정규식으로 꺼내므로
    배열이 오면 'Extra data' 오류로 작업 전체가 멈췄다.
    - 배열만 왔으면 형식 예시의 첫 키로 감싼다(한 개짜리 배열에 객체 하나면 그 객체를 쓴다).
    - 형식 예시의 최상위 키가 없거나, 목록 항목 절반 이상이 필수 키를 빠뜨렸으면 GeminiBadJSON.
    """
    try:
        obj = json.loads(text)
    except Exception:
        m = re.search(r"[\[{].*[\]}]", text, re.S)
        try:
            obj = json.loads(m.group(0)) if m else None
        except Exception:
            obj = None
        if obj is None:
            raise GeminiBadJSON("JSON 해석 실패")
    tpl = _template(hint)
    top = re.match(r'\{\s*"(\w+)"\s*:\s*(\[)?', tpl) if tpl else None
    if isinstance(obj, list):
        if top and len(obj) == 1 and isinstance(obj[0], dict) and top.group(1) in obj[0]:
            obj = obj[0]  # [{"items":[…]}]처럼 올바른 객체를 배열로 한 번 더 감싼 경우
        elif top and top.group(2):
            obj = {top.group(1): obj}
        elif len(obj) == 1 and isinstance(obj[0], dict):
            obj = obj[0]
        else:
            raise GeminiBadJSON("요청은 객체인데 배열로 답함")
    if not isinstance(obj, dict):
        raise GeminiBadJSON("JSON 객체가 아님")
    if top and not top.group(2):
        # 객체 형식: 빈 값인 선택 키(unsuitable 등)는 빠질 수 있으니, 예시의 키가 하나라도 있으면 통과
        keys = set(re.findall(r'"(\w+)"\s*:', tpl))
        if keys and not keys & set(obj):
            raise GeminiBadJSON("형식 예시의 키가 하나도 없음")
    elif top:
        key = top.group(1)
        if key not in obj:
            raise GeminiBadJSON(f"'{key}' 키 없음")
        if isinstance(obj[key], list):
            # 목록 항목의 필수 키(형식 예시 첫 항목의 키들)
            inner = re.search(r"\[\s*\{(.*?)\}", tpl[top.end() - 1:], re.S)
            need = set(re.findall(r'"(\w+)"\s*:', inner.group(1))) if inner else set()
            items = obj[key]
            if need and items:
                good = [x for x in items if isinstance(x, dict) and need <= set(x)]
                if len(good) * 2 < len(items):
                    raise GeminiBadJSON(f"항목 {len(items)}개 중 {len(items) - len(good)}개가 필수 키 누락")
                obj[key] = good
    return json.dumps(obj, ensure_ascii=False)


def available() -> bool:
    from . import llm_guard

    return bool(config.GEMINI_API_KEY) and not llm_guard.provider_blocked("gemini")


def chat(prompt: str, system: str = "", max_tokens: int = 4000, json_mode: bool = False,
         timeout: int = 120, purpose: str = None, model: str = None, thinking: str = None) -> str:
    """한 번 묻고 텍스트를 돌려준다. 실패하면 예외."""
    from . import llm_guard

    model = model or config.GEMINI_MODEL
    gen = {"maxOutputTokens": max_tokens,
           "thinkingConfig": {"thinkingLevel": thinking or config.GEMINI_THINKING}}
    if json_mode:
        gen["responseMimeType"] = "application/json"
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": gen}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    try:
        r = requests.post(API.format(model=model),
                          headers={"x-goog-api-key": config.GEMINI_API_KEY,
                                   "Content-Type": "application/json"},
                          json=body, timeout=(20, timeout))
    except Exception as e:
        if purpose:
            usage_log.record("gemini", purpose, model, ok=False, note=str(e)[:80])
        raise
    r.encoding = "utf-8"
    if r.status_code != 200:
        if purpose:
            usage_log.record("gemini", purpose, model, ok=False, note=f"HTTP {r.status_code}")
        llm_guard.note_provider_error("gemini", r.status_code, r.text)
        raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:150]}")
    data = r.json()
    um = data.get("usageMetadata") or {}
    out_tok = int(um.get("candidatesTokenCount") or 0) + int(um.get("thoughtsTokenCount") or 0)
    if purpose:
        usage_log.record("gemini", purpose, model, True, int(um.get("promptTokenCount") or 0), out_tok)
    from . import spend
    spend.add("gemini", usage_log.gemini_cost(model, int(um.get("promptTokenCount") or 0), out_tok))
    cands = data.get("candidates") or []
    if not cands:
        reason = (data.get("promptFeedback") or {}).get("blockReason", "응답 없음")
        raise GeminiBlocked(f"Gemini 응답 거부: {reason}")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        raise GeminiBlocked(f"Gemini 빈 응답 ({cands[0].get('finishReason', '')})")
    llm_guard.note_provider_ok("gemini")
    if json_mode:
        text = normalize_json(text, (system or "") + "\n" + prompt)
    return text


def try_chat(prompt: str, **kw) -> str:
    """쓸 수 없거나 실패하면 빈 문자열 (대체 경로용)."""
    if not available():
        return ""
    try:
        return chat(prompt, **kw)
    except Exception:
        return ""
