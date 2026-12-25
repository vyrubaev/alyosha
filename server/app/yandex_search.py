"""Универсальный веб-поиск: Tavily API -> Yandex Search API -> бесплатный DuckDuckGo HTML fallback.
Дополнительно подгружает текст верхних страниц выдачи (не только сниппеты)."""
import asyncio
import base64
import html as _html
import re as _re
import time
import urllib.parse as _urlparse
import xml.etree.ElementTree as ET

import httpx

from . import config, http_client

_lock = asyncio.Lock()
_last_ts = 0.0
_UA = http_client.USER_AGENT


async def _throttle() -> None:
    """Не чаще YANDEX_RPS запросов в секунду на весь сервис."""
    global _last_ts
    min_interval = 1.0 / max(config.YANDEX_RPS, 0.1)
    async with _lock:
        now = time.monotonic()
        wait = min_interval - (now - _last_ts)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_ts = time.monotonic()


def _text(el) -> str:
    return "".join(el.itertext()).strip() if el is not None else ""


def _parse_yandex(xml_bytes: bytes, limit: int) -> list:
    results = []
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return results
    for doc in root.iter("doc"):
        url = (doc.findtext("url") or "").strip()
        title = _text(doc.find("title"))
        passages = doc.find("passages")
        if passages is not None:
            snippet = " ".join(_text(p) for p in passages.findall("passage")).strip()
        else:
            snippet = _text(doc.find("headline"))
        if url and (title or snippet):
            results.append({"title": title, "url": url, "snippet": snippet})
            if len(results) >= limit:
                break
    return results


def _html_to_text(raw: str, limit: int) -> str:
    raw = _re.sub(r"(?is)<(script|style|noscript|template|svg)[^>]*>.*?</\1>", " ", raw)
    raw = _re.sub(r"(?is)<br\s*/?>", "\n", raw)
    raw = _re.sub(r"(?is)</(p|div|li|h[1-6]|tr|section|article)>", "\n", raw)
    raw = _re.sub(r"(?is)<[^>]+>", " ", raw)
    txt = _html.unescape(raw)
    txt = _re.sub(r"[ \t\f\v]+", " ", txt)
    txt = _re.sub(r"\n[ \t]*\n\s*", "\n", txt)
    return txt.strip()[:limit]


async def _fetch_page(client: httpx.AsyncClient, url: str, limit: int) -> str:
    try:
        r = await client.get(
            url, timeout=config.FETCH_TIMEOUT, headers={"User-Agent": _UA},
            follow_redirects=True,
        )
    except Exception:
        return ""
    if r.status_code != 200:
        return ""
    ctype = r.headers.get("content-type", "")
    if "html" in ctype or "text" in ctype or not ctype:
        return _html_to_text(r.text, limit)
    return ""


async def _search_tavily(client: httpx.AsyncClient, query: str, limit: int) -> dict:
    body = {
        "api_key": config.TAVILY_API_KEY,
        "query": query,
        "max_results": limit,
        "include_answer": False,
        "include_raw_content": False,
    }
    try:
        resp = await client.post("https://api.tavily" + ".com/search", json=body, timeout=config.SEARCH_TIMEOUT)
    except Exception as exc:
        return {"error": f"tavily failed: {exc}", "results": []}
    if resp.status_code != 200:
        return {"error": f"tavily http {resp.status_code}", "results": []}
    items = resp.json().get("results") or []
    results = []
    if resp.json().get("answer"):
        results.append({"title": "Краткий ответ", "url": "", "snippet": str(resp.json()["answer"]).strip()})
    for it in items[:limit]:
        txt_c = (it.get("content") or "").strip()
        results.append({
            "title": (it.get("title") or "").strip(),
            "url": (it.get("url") or "").strip(),
            "snippet": txt_c[:400],
            "content": txt_c[:config.FETCH_MAX_CHARS],
        })
    return {"results": results, "from_tavily": True}


async def _search_ddg(client: httpx.AsyncClient, query: str, limit: int) -> dict:
    """Бесплатный поиск через DuckDuckGo HTML без API-ключей."""
    try:
        resp = await client.post(
            "https://html.duckduckgo" + ".com/html/",
            data={"q": query},
            headers={
                "User-Agent": _UA,
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=config.SEARCH_TIMEOUT,
            follow_redirects=True,
        )
    except Exception as exc:
        return {"error": f"ddg failed: {exc}", "results": []}
    if resp.status_code != 200:
        return {"error": f"ddg http {resp.status_code}", "results": []}

    html_doc = resp.text
    blocks = _re.findall(r'(?is)<div class="result results_links[^"]*".*?</div>\s*</div>', html_doc)
    results = []
    for b in blocks:
        m_link = _re.search(r'(?is)<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', b)
        if not m_link:
            continue
        raw_url, raw_title = m_link.group(1), m_link.group(2)
        if "uddg=" in raw_url:
            qs = _urlparse.parse_qs(_urlparse.urlparse(raw_url).query)
            raw_url = qs.get("uddg", [raw_url])[0]
        title = _html.unescape(_re.sub(r"<[^>]+>", "", raw_title)).strip()
        m_snip = _re.search(r'(?is)<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', b)
        snippet = _html.unescape(_re.sub(r"<[^>]+>", "", m_snip.group(1))).strip() if m_snip else ""
        if raw_url.startswith("http") and title:
            results.append({"title": title, "url": raw_url, "snippet": snippet})
            if len(results) >= limit:
                break
    return {"results": results}


async def search(query: str, limit: int | None = None) -> dict:
    """Вернёт {'results': [{title,url,snippet,content?}]} или {'error', 'results': []}."""
    limit = limit or config.SEARCH_RESULTS
    if not query.strip():
        return {"error": "empty query", "results": []}

    client = http_client.get_client()

    res = {"results": []}
    if getattr(config, "TAVILY_API_KEY", ""):
        res = await _search_tavily(client, query, limit)
    if not res.get("results") and config.YANDEX_SEARCH_KEY and config.YANDEX_FOLDER_ID:
        body = {
            "query": {"searchType": config.YANDEX_SEARCH_TYPE, "queryText": query},
            "folderId": config.YANDEX_FOLDER_ID,
            "responseFormat": "FORMAT_XML",
        }
        headers = {
            "Authorization": f"Api-Key {config.YANDEX_SEARCH_KEY}",
            "Content-Type": "application/json",
        }
        await _throttle()
        try:
            resp = await client.post(config.YANDEX_SEARCH_URL, json=body, headers=headers, timeout=config.SEARCH_TIMEOUT)
        except Exception as exc:
            return {"error": f"request failed: {exc}", "results": []}
        if resp.status_code != 200:
            return {"error": f"http {resp.status_code}: {resp.text[:200]}", "results": []}
        raw = resp.json().get("rawData")
        if not raw:
            return {"error": "no rawData in response", "results": []}
        res = {"results": _parse_yandex(base64.b64decode(raw), limit)}
    if not res.get("results"):
        ddg_res = await _search_ddg(client, query, limit)
        if ddg_res.get("results"):
            res = ddg_res

    results = res.get("results") or []
    if config.FETCH_PAGES > 0 and results and not res.get("from_tavily"):
        tasks = [
            _fetch_page(client, r["url"], config.FETCH_MAX_CHARS)
            for r in results[: config.FETCH_PAGES]
        ]
        texts = await asyncio.gather(*tasks, return_exceptions=True)
        for r, t in zip(results, texts):
            if isinstance(t, str) and t:
                r["content"] = t

    return {"results": results} if results else res
