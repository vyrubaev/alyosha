"""Веб-панель управления настройками сервера (.env) и проверки голоса."""
import os
import re
from pathlib import Path
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from . import config

router = APIRouter()
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"

EDITABLE_KEYS = [
    "LLM_BASE_URL",
    "LLM_MODEL",
    "REASONING_EFFORT",
    "MAX_OUTPUT_TOKENS",
    "FISH_MODEL",
    "FISH_VOICE",
    "FISH_LATENCY",
    "FISH_ENABLED",
    "DEFAULT_CITY",
    "PORTRAIT_OWNER_NAME",
    "PORTRAIT_OWNER_DEPTH",
    "PORTRAIT_GUESTS_DEPTH",
]


def _check_auth(request: Request):
    header = request.headers.get("authorization", "")
    key = header[7:].strip() if header.lower().startswith("bearer ") else header.strip()
    if not config.CLIENT_KEYS.get(key):
        raise HTTPException(status_code=401, detail="Неверный ключ доступа")


def _read_env_values() -> dict:
    data = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            # убираем inline-комментарий, если есть
            if " #" in v:
                v = v.split(" #", 1)[0]
            v = v.strip().strip('"').strip("'")
            if k in EDITABLE_KEYS:
                data[k] = v
    return data


def _quote_val(val: str) -> str:
    if " " in val or "#" in val:
        return f'"{val}"'
    return val


def _write_env_values(updates: dict):
    for k, v in updates.items():
        if k not in EDITABLE_KEYS:
            continue
        val = str(v).strip()
        if k == "MAX_OUTPUT_TOKENS":
            if not val.isdigit() or not (64 <= int(val) <= 32768):
                raise HTTPException(status_code=400, detail="MAX_OUTPUT_TOKENS должен быть целым числом от 64 до 32768")
        if k in ("PORTRAIT_OWNER_DEPTH", "PORTRAIT_GUESTS_DEPTH"):
            if val.lower() not in ("full", "light", "off"):
                raise HTTPException(status_code=400, detail=f"{k} должен быть одним из: full, light, off")

    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    updated_keys = set()
    new_lines = []

    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k, rest = line.split("=", 1)
            key_clean = k.strip()
            if key_clean in updates and key_clean in EDITABLE_KEYS:
                comment = ""
                if "#" in rest:
                    idx = rest.index("#")
                    comment = "  " + rest[idx:]
                val = _quote_val(str(updates[key_clean]).replace("\n", " ").strip())
                new_lines.append(f"{key_clean}={val}{comment}")
                updated_keys.add(key_clean)
                continue
        new_lines.append(line)

    for k, v in updates.items():
        if k in EDITABLE_KEYS and k not in updated_keys:
            val = _quote_val(str(v).replace("\n", " ").strip())
            new_lines.append(f"{k}={val}")

    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    # Применяем изменения в памяти текущего процесса без перезапуска
    for k, v in updates.items():
        if k not in EDITABLE_KEYS:
            continue
        val = str(v).strip()
        os.environ[k] = val
        if k == "LLM_BASE_URL":
            config.LLM_BASE_URL = val.rstrip("/")
        elif k == "LLM_MODEL":
            config.LLM_MODEL = val
        elif k == "REASONING_EFFORT":
            config.REASONING_EFFORT = val
        elif k == "MAX_OUTPUT_TOKENS" and val.isdigit():
            config.MAX_OUTPUT_TOKENS = int(val)
        elif k == "FISH_MODEL":
            config.FISH_MODEL = val
        elif k == "FISH_VOICE":
            config.FISH_VOICE = val
        elif k == "FISH_LATENCY":
            config.FISH_LATENCY = val
        elif k == "FISH_ENABLED":
            config.FISH_ENABLED = val != "0"
        elif k == "DEFAULT_CITY":
            config.DEFAULT_CITY = val
        elif k == "PORTRAIT_OWNER_NAME":
            config.PORTRAIT_OWNER_NAME = val
        elif k == "PORTRAIT_OWNER_DEPTH":
            config.PORTRAIT_OWNER_DEPTH = val.lower()
        elif k == "PORTRAIT_GUESTS_DEPTH":
            config.PORTRAIT_GUESTS_DEPTH = val.lower()


@router.get("/admin/api/settings")
async def get_settings(request: Request):
    _check_auth(request)
    return JSONResponse({"settings": _read_env_values()})


@router.post("/admin/api/settings")
async def save_settings(request: Request):
    _check_auth(request)
    body = await request.json()
    updates = body.get("settings") or {}
    _write_env_values(updates)
    return JSONResponse({"status": "ok", "settings": _read_env_values()})


ADMIN_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Алёша — Панель управления</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 20px; }
  .wrap { max-width: 720px; margin: 0 auto; }
  h1 { font-size: 22px; margin-bottom: 6px; color: #38bdf8; }
  .sub { color: #94a3b8; font-size: 14px; margin-bottom: 24px; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 18px; margin-bottom: 18px; }
  .card h2 { font-size: 16px; margin: 0 0 14px 0; color: #f8fafc; border-bottom: 1px solid #334155; padding-bottom: 8px; }
  .row { margin-bottom: 12px; }
  label { display: block; font-size: 13px; color: #cbd5e1; margin-bottom: 4px; }
  input, select { width: 100%; box-sizing: border-box; background: #0f172a; border: 1px solid #475569; color: #f8fafc; padding: 9px 12px; border-radius: 8px; font-size: 14px; }
  input:focus, select:focus { outline: none; border-color: #38bdf8; }
  .btn { background: #0284c7; color: #fff; border: none; padding: 10px 18px; border-radius: 8px; font-size: 14px; font-weight: 600; cursor: pointer; }
  .btn:hover { background: #0369a1; }
  .btn-sec { background: #334155; margin-left: 8px; }
  .btn-sec:hover { background: #475569; }
  .status { margin-top: 12px; font-size: 14px; min-height: 20px; }
  .ok { color: #4ade80; }
  .err { color: #f87171; }
  .flex { display: flex; gap: 8px; align-items: center; }
</style>
</head>
<body>
<div class="wrap">
  <h1>🎙️ Алёша — Панель управления</h1>
  <div class="sub">Настройка нейросети (LLM), голоса Fish Audio и памяти ассистента</div>

  <div class="card" id="authCard">
    <h2>Авторизация</h2>
    <div class="row">
      <label>Ключ доступа (CLIENT_KEY из .env)</label>
      <div class="flex">
        <input type="password" id="apiKey" placeholder="Введите ваш ключ...">
        <button class="btn" onclick="login()">Войти</button>
      </div>
    </div>
    <div class="status" id="authStatus"></div>
  </div>

  <div id="mainPanel" style="display:none;">
    <div class="card">
      <h2>🧠 Мозг (OpenAI-совместимый LLM)</h2>
      <div class="row"><label>Base URL (LLM_BASE_URL)</label><input id="LLM_BASE_URL"></div>
      <div class="row"><label>Модель (LLM_MODEL)</label><input id="LLM_MODEL"></div>
      <div class="row"><label>Макс. токенов ответа (MAX_OUTPUT_TOKENS)</label><input type="number" id="MAX_OUTPUT_TOKENS"></div>
      <div class="row"><label>Reasoning Effort (пусто = выкл)</label><input id="REASONING_EFFORT"></div>
    </div>

    <div class="card">
      <h2>🗣️ Второй голос (Fish Audio TTS)</h2>
      <div class="row">
        <label>Озвучка вторым голосом (FISH_ENABLED)</label>
        <select id="FISH_ENABLED">
          <option value="1">Включена (говорит Fish Audio)</option>
          <option value="0">Выключена (отвечает родная Алиса)</option>
        </select>
      </div>
      <div class="row"><label>ID голоса из библиотеки Fish (FISH_VOICE)</label><input id="FISH_VOICE" placeholder="Оставьте пустым для голоса по умолчанию"></div>
      <div class="row">
        <label>Модель синтеза (FISH_MODEL)</label>
        <select id="FISH_MODEL">
          <option value="s2.1-pro-free">s2.1-pro-free (Бесплатная и быстрая)</option>
          <option value="s3-pro">s3-pro (Платная, максимальное качество)</option>
        </select>
      </div>
      <div class="row">
        <label>Проверка голоса прямо в браузере</label>
        <div class="flex">
          <input id="testText" value="Привет! Я Алёша, твой второй голосовой помощник.">
          <button class="btn btn-sec" onclick="testVoice()">▶ Прослушать</button>
        </div>
        <audio id="player" controls style="width:100%; margin-top:10px; display:none;"></audio>
      </div>
    </div>

    <div class="card">
      <h2>🧩 Память и контекст</h2>
      <div class="row"><label>Город по умолчанию (DEFAULT_CITY)</label><input id="DEFAULT_CITY" placeholder="Например: Тбилиси"></div>
      <div class="row"><label>Имя хозяина колонки (PORTRAIT_OWNER_NAME)</label><input id="PORTRAIT_OWNER_NAME" placeholder="Например: Виктор"></div>
      <div class="row">
        <label>Глубина памяти о хозяине (PORTRAIT_OWNER_DEPTH)</label>
        <select id="PORTRAIT_OWNER_DEPTH">
          <option value="full">full (Подробно)</option>
          <option value="light">light (Поверхностно)</option>
          <option value="off">off (Не запоминать)</option>
        </select>
      </div>
      <div class="row">
        <label>Глубина памяти о гостях (PORTRAIT_GUESTS_DEPTH)</label>
        <select id="PORTRAIT_GUESTS_DEPTH">
          <option value="full">full (Подробно)</option>
          <option value="light">light (Поверхностно)</option>
          <option value="off">off (Не запоминать)</option>
        </select>
      </div>
    </div>

    <button class="btn" onclick="saveSettings()">💾 Сохранить и применить</button>
    <div class="status" id="saveStatus"></div>
  </div>
</div>

<script>
const KEYS = ["LLM_BASE_URL","LLM_MODEL","REASONING_EFFORT","MAX_OUTPUT_TOKENS","FISH_MODEL","FISH_VOICE","FISH_ENABLED","DEFAULT_CITY","PORTRAIT_OWNER_NAME","PORTRAIT_OWNER_DEPTH","PORTRAIT_GUESTS_DEPTH"];

function getKey() { return localStorage.getItem("alyosha_key") || ""; }

async function login() {
  const k = document.getElementById("apiKey").value.trim();
  if (!k) return;
  localStorage.setItem("alyosha_key", k);
  await loadSettings();
}

async function loadSettings() {
  const k = getKey();
  if (!k) return;
  document.getElementById("apiKey").value = k;
  const res = await fetch("/admin/api/settings", { headers: { "Authorization": "Bearer " + k } });
  if (!res.ok) {
    document.getElementById("authStatus").innerHTML = '<span class="err">Неверный ключ доступа</span>';
    return;
  }
  const data = await res.json();
  const s = data.settings || {};
  KEYS.forEach(id => {
    const el = document.getElementById(id);
if (el && s[id] !== undefined) el.value = s[id];
});
document.getElementById("authCard").style.display = "none";
document.getElementById("mainPanel").style.display = "block";
}
async function saveSettings() {
const st = document.getElementById("saveStatus");
st.textContent = "Сохраняю...";
const payload = {};
KEYS.forEach(id => {
const el = document.getElementById(id);
if (el) payload[id] = el.value;
});
const res = await fetch("/admin/api/settings", {
method: "POST",
headers: { "Authorization": "Bearer " + getKey(), "Content-Type": "application/json" },
body: JSON.stringify({ settings: payload })
});
if (res.ok) {
st.innerHTML = '✓ Настройки сохранены и применены мгновенно!';
} else {
st.innerHTML = 'Ошибка сохранения';
}
}
async function testVoice() {
const txt = document.getElementById("testText").value.trim();
const voice = document.getElementById("FISH_VOICE").value.trim();
const model = document.getElementById("FISH_MODEL").value;
if (!txt) return;
const res = await fetch("/tts", {
method: "POST",
headers: { "Authorization": "Bearer " + getKey(), "Content-Type": "application/json" },
body: JSON.stringify({ text: txt, voice: voice, model: model })
});
if (!res.ok) { alert("Ошибка синтеза голоса"); return; }
const blob = await res.blob();
const player = document.getElementById("player");
player.src = URL.createObjectURL(blob);
player.style.display = "block";
player.play();
}
loadSettings();
</script>
</body>
</html>
"""
@router.get("/admin", response_class=HTMLResponse)
async def admin_page():
    return HTMLResponse(ADMIN_HTML)