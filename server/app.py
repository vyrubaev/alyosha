import json
import os
import re
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

APP_NAME = "alice-proxy-lite"
MODEL_ID = os.getenv("MODEL_ALIAS", "local-llm")

LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat")
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "25"))
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "512"))

SEARCH_PROVIDER = os.getenv("SEARCH_PROVIDER", "searxng").lower()
SEARCH_URL = os.getenv("SEARCH_URL", "").rstrip("/")
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "")
SEARCH_TIMEOUT = float(os.getenv("SEARCH_TIMEOUT", "6"))

FISH_ENABLED = os.getenv("FISH_ENABLED", "1") != "0"
FISH_API_KEY = os.getenv("FISH_API_KEY", "")
FISH_TTS_URL = os.getenv("FISH_TTS_URL", "https://api.fish.audio/v1/tts")
FISH_MODEL = os.getenv("FISH_MODEL", "s2.1-pro-free")
FISH_VOICE = os.getenv("FISH_VOICE", "")
FISH_SAMPLE_RATE = int(os.getenv("FISH_SAMPLE_RATE", "48000"))
FISH_TIMEOUT = float(os.getenv("FISH_TIMEOUT", "25"))

HISTORY_TURNS = int(os.getenv("HISTORY_TURNS", "6"))
HISTORY_TTL_SEC = int(os.getenv("HISTORY_TTL_SEC", "900"))
TZ_OFFSET_HOURS = float(os.getenv("TZ_OFFSET_HOURS", "3"))

SYSTEM_PROMPT = (
    "Ты — голосовой помощник Алёша для умной колонки. Ответ озвучивается вслух через TTS: "
    "говори кратко, живо и по делу, без списков, таблиц, эмодзи и markdown-разметки. "
    "Если в контекст добавлены результаты поиска или текущая дата, опирайся только на них "
    "для свежих фактов, цен, курсов и событий. "
    "Не выдумывай имена, числа, даты и статусы. Если данных нет или не уверен — так и скажи короткой фразой. "
    "Не задавай уточняющих вопросов, если можно дать один законченный ответ."
)

_FRESH_RE = re.compile(
    r"(новост\w*|сводк\w*|что\s+нового|курс\s+\w+|погод\w*|сегодня|вчера|сейчас|"
    r"в\s+202[67]\w*|вышел|релиз|матч|счёт|цены?\s+на)",
    re.IGNORECASE,
)

_BUFFERS: dict[str, tuple[float, deque]] = {}
_HTTP: httpx.AsyncClient | None = None

app = FastAPI(title=APP_NAME)


def _parse_clients(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            k, name = item.split(":", 1)
            out[k.strip()] = name.strip() or "client"
        else:
            out[item] = "client"
    return out


CLIENT_KEYS = _parse_clients(os.getenv("CLIENT_KEYS", ""))


def _auth(request: Request) -> str:
    hdr = request.headers.get("authorization", "")
    key = hdr[7:].strip() if hdr.lower().startswith("bearer ") else hdr.strip()
    client = CLIENT_KEYS.get(key)
    if not client:
        raise HTTPException(status_code=401, detail="invalid api key")
    return client


def _now_str() -> str:
    tz = timezone(timedelta(hours=TZ_OFFSET_HOURS))
    now = datetime.now(timezone.utc).astimezone(tz)
    return now.strftime("%Y-%m-%d %H:%M") + f" (UTC{TZ_OFFSET_HOURS:+.0f})"


def _buffer_get(key: str) -> list[dict[str, str]]:
    now = time.monotonic()
    stale = [k for k, (ts, _) in _BUFFERS.items() if now - ts > HISTORY_TTL_SEC]
    for k in stale:
        _BUFFERS.pop(k, None)
    entry = _BUFFERS.get(key)
    if not entry:
        return []
    return [{"role": r, "content": c} for r, c in entry[1]]


def _buffer_append(key: str, user_text: str, assistant_text: str) -> None:
    if HISTORY_TURNS <= 0:
        return
    now = time.monotonic()
    entry = _BUFFERS.get(key)
    dq = deque(maxlen=HISTORY_TURNS * 2) if entry is None else entry[1]
    if user_text:
        dq.append(("user", user_text[:1000]))
    if assistant_text:
        dq.append(("assistant", assistant_text[:1000]))
    _BUFFERS[key] = (now, dq)


async def _client() -> httpx.AsyncClient:
    global _HTTP
    if _HTTP is None:
        _HTTP = httpx.AsyncClient(follow_redirects=True)
    return _HTTP


async def _web_search(query: str) -> str:
    provider = (SEARCH_PROVIDER or "").strip().lower()
    if provider == "off":
        return ""
    http = await _client()
    try:
        if provider == "tavily" and TAVILY_API_KEY:
            r = await http.post(
                "https://api.tavily.com/search",
                json={
                    "api_key": TAVILY_API_KEY.strip(),
                    "query": query,
                    "max_results": 5,
                    "topic": "news",
                },
                timeout=SEARCH_TIMEOUT,
            )
            r.raise_for_status()
            items = r.json().get("results") or []
            return "\n".join(
                f"- {x.get('title','')} ({x.get('url','')}): {x.get('content','')[:260]}"
                for x in items[:5]
            )
        if SEARCH_URL:
            r = await http.get(
                SEARCH_URL,
                params={"q": query, "format": "json", "language": "ru"},
                timeout=SEARCH_TIMEOUT,
            )
            r.raise_for_status()
            items = r.json().get("results") or []
            return "\n".join(
                f"- {x.get('title','')}: {x.get('content','')[:260]}" for x in items[:5]
            )
    except Exception as exc:
        print(f"[web_search] error ({provider}): {exc!r}", flush=True)
        return ""
    return ""


@app.on_event("shutdown")
async def _shutdown():
    global _HTTP
    if _HTTP is not None:
        await _HTTP.aclose()
        _HTTP = None


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "model": MODEL_ID, "buffers": len(_BUFFERS)}


@app.get("/v1/models")
async def models(request: Request):
    _auth(request)
    return {"object": "list", "data": [{"id": MODEL_ID, "object": "model", "owned_by": "local"}]}


@app.post("/tts")
async def tts(request: Request):
    _auth(request)
    if not FISH_ENABLED or not FISH_API_KEY:
        raise HTTPException(status_code=503, detail="fish tts disabled")
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="empty text")

    payload = {
        "text": text,
        "format": "opus",
        "sample_rate": FISH_SAMPLE_RATE,
        "mp3_bitrate": 128,
        "opus_bitrate": 48000,
        "normalize": True,
    }
    ref_id = body.get("voice") if "voice" in body else FISH_VOICE
    if ref_id:
        payload["reference_id"] = ref_id

    headers = {
        "Authorization": f"Bearer {FISH_API_KEY}",
        "Content-Type": "application/json",
        "model": body.get("model") or FISH_MODEL,
    }
    http = await _client()
    try:
        req = http.build_request("POST", FISH_TTS_URL, json=payload, headers=headers, timeout=FISH_TIMEOUT)
        resp = await http.send(req, stream=True)
        if resp.status_code >= 400:
            detail = (await resp.aread()).decode("utf-8", "ignore")[:300]
            await resp.aclose()
            return JSONResponse(status_code=502, content={"error": "fish_tts", "detail": detail})
    except Exception as exc:
        return JSONResponse(status_code=502, content={"error": "fish_tts", "detail": str(exc)[:300]})

    async def stream_audio():
        try:
            async for chunk in resp.aiter_bytes():
                if chunk:
                    yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(stream_audio(), media_type="audio/ogg")


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    client = _auth(request)
    body = await request.json()
    messages = body.get("messages") or []
    stream = bool(body.get("stream"))

    session_id = request.headers.get("x-session-id") or ""
    buf_key = f"{client}:{session_id}" if session_id else client

    last_user = next(
        ((m.get("content") or "").strip() for m in reversed(messages) if m.get("role") == "user"),
        "",
    )
    if not last_user:
        raise HTTPException(status_code=400, detail="empty user message")

    if last_user.lower() in ("сброс контекста", "забудь диалог", "новый разговор"):
        _BUFFERS.pop(buf_key, None)
        answer = "Ок, контекст очистил."
    else:
        sys_parts = [SYSTEM_PROMPT, f"Текущая дата и время: {_now_str()}."]
        if _FRESH_RE.search(last_user):
            q = last_user if "202" in last_user else f"{last_user} {_now_str()[:10]}"
            results = await _web_search(q)
            if results:
                sys_parts.append(
                    "Результаты поиска (опирайся ТОЛЬКО на них, не подмешивай старые события из памяти):\n"
                    + results
                )
            else:
                sys_parts.append(
                    "Поиск не вернул свежих результатов — честно скажи, что актуальных данных нет. "
                    "Запрещено пересказывать события прошлых лет как свежие новости."
                )

        convo = [{"role": "system", "content": "\n\n".join(sys_parts)}]
        convo.extend(_buffer_get(buf_key))
        convo.append({"role": "user", "content": last_user})

        http = await _client()
        r = await http.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": LLM_MODEL,
                "messages": convo,
                "max_tokens": MAX_TOKENS,
                "temperature": 0.4,
            },
            timeout=LLM_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        answer = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        answer = answer.strip() or "Не удалось сформулировать ответ."
        _buffer_append(buf_key, last_user, answer)

    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    if stream:
        def sse(obj: dict) -> str:
            return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

        async def gen():
            base = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": MODEL_ID}
            yield sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
            for i in range(0, len(answer), 32):
                yield sse({**base, "choices": [{"index": 0, "delta": {"content": answer[i : i + 32]}, "finish_reason": None}]})
            yield sse({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    return JSONResponse(
        {
            "id": cid,
            "object": "chat.completion",
            "created": created,
            "model": MODEL_ID,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
        }
    )

# --- ADMIN ROUTES ---
from admin_routes import create_admin_router

_FACTORY_SYSTEM_PROMPT = SYSTEM_PROMPT

def _apply_runtime_settings(updates: dict[str, str]) -> None:
    global LLM_BASE_URL, LLM_MODEL, SEARCH_PROVIDER, TAVILY_API_KEY, FISH_MODEL, FISH_VOICE, FISH_ENABLED
    if "LLM_BASE_URL" in updates:
        LLM_BASE_URL = updates["LLM_BASE_URL"].rstrip("/")
    if "LLM_MODEL" in updates:
        LLM_MODEL = updates["LLM_MODEL"]
    if "SEARCH_PROVIDER" in updates:
        SEARCH_PROVIDER = updates["SEARCH_PROVIDER"].strip().lower()
    if "TAVILY_API_KEY" in updates:
        TAVILY_API_KEY = updates["TAVILY_API_KEY"]
    if "FISH_MODEL" in updates:
        FISH_MODEL = updates["FISH_MODEL"]
    if "FISH_VOICE" in updates:
        FISH_VOICE = updates["FISH_VOICE"]
    if "FISH_ENABLED" in updates:
        FISH_ENABLED = updates["FISH_ENABLED"].strip().lower() in ("1", "true", "yes", "on")

def _apply_runtime_prompt(text: str) -> None:
    global SYSTEM_PROMPT
    SYSTEM_PROMPT = text

def _load_active_prompt_on_startup() -> None:
    from pathlib import Path
    prompts_file = Path(__file__).resolve().parent / "prompts.json"
    if not prompts_file.exists():
        return
    try:
        import json
        data = json.loads(prompts_file.read_text(encoding="utf-8"))
        active = data.get("active")
        presets = data.get("presets") or {}
        if active in presets and isinstance(presets[active], dict):
            text = (presets[active].get("text") or "").strip()
            if text:
                _apply_runtime_prompt(text)
    except Exception as exc:
        print(f"[prompts] startup load error: {exc!r}", flush=True)

_load_active_prompt_on_startup()

app.include_router(
    create_admin_router(
        auth_dep=_auth,
        apply_runtime_settings=_apply_runtime_settings,
        apply_runtime_prompt=_apply_runtime_prompt,
        get_factory_prompt=lambda: _FACTORY_SYSTEM_PROMPT,
        get_runtime_prompt=lambda: SYSTEM_PROMPT,
    )
)
