"""Gemini Developer API (Google AI Studio) — REST 호출 한 곳.

Haiku 5.5 다음의 대체 경로로 쓴다 (Haiku → Gemini → Kimi).
- SDK 없이 requests로 generateContent를 부른다 (기존 Kimi·EXAONE 호출과 같은 방식).
- Google 검색 그라운딩은 쓰지 않는다: 그라운딩 결과를 보여 줄 때 검색 제안 표시 등 약관 조건이 있어
  자동 발행 글에는 맞지 않는다. 검색은 기존 Kimi Search Pro가 맡는다.
- 크레딧·키 오류는 llm_guard에 'gemini'로 기록해 상태 표시줄에 보이고, 쿨다운 동안 건너뛴다.
"""

from __future__ import annotations

import requests

from . import config, usage_log

API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiBlocked(RuntimeError):
    """Gemini가 안전 필터 등으로 답을 내지 않음."""


def available() -> bool:
    from . import llm_guard

    return bool(config.GEMINI_API_KEY) and not llm_guard.provider_blocked("gemini")


def chat(prompt: str, system: str = "", max_tokens: int = 4000, json_mode: bool = False,
         timeout: int = 120, purpose: str = None, model: str = None) -> str:
    """한 번 묻고 텍스트를 돌려준다. 실패하면 예외."""
    from . import llm_guard

    model = model or config.GEMINI_MODEL
    gen = {"maxOutputTokens": max_tokens,
           "thinkingConfig": {"thinkingLevel": config.GEMINI_THINKING}}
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
    cands = data.get("candidates") or []
    if not cands:
        reason = (data.get("promptFeedback") or {}).get("blockReason", "응답 없음")
        raise GeminiBlocked(f"Gemini 응답 거부: {reason}")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        raise GeminiBlocked(f"Gemini 빈 응답 ({cands[0].get('finishReason', '')})")
    llm_guard.note_provider_ok("gemini")
    return text


def try_chat(prompt: str, **kw) -> str:
    """쓸 수 없거나 실패하면 빈 문자열 (대체 경로용)."""
    if not available():
        return ""
    try:
        return chat(prompt, **kw)
    except Exception:
        return ""
