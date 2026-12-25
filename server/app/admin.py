"""Бэкенд веб-панели управления: настройки .env, пресеты промпта, дашборд колонки и устройства."""
import asyncio
import json
import os
import re
from pathlib import Path
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from . import agent, config

router = APIRouter()
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR.parent / ".env"
PROMPTS_PATH = BASE_DIR.parent / "prompts.json"
HTML_PATH = BASE_DIR / "static" / "admin.html"

EDITABLE_KEYS = [
    "LLM_BASE_URL", "LLM_MODEL", "REASONING_EFFORT", "MAX_OUTPUT_TOKENS",
    "FISH_MODEL", "FISH_VOICE", "FISH_LATENCY", "FISH_ENABLED",
    "DEFAULT_CITY", "TAVILY_API_KEY",
    "PORTRAIT_OWNER_NAME", "PORTRAIT_OWNER_DEPTH", "PORTRAIT_GUESTS_DEPTH",
    "BRIDGE_SSH_HOST", "BRIDGE_SSH_PORT", "BRIDGE_SSH_USER", "BRIDGE_SSH_KEY",
]

def _check_auth(request: Request):
    header = request.headers.get("authorization", "")
    key = header[7:].strip() if header.lower().startswith("bearer ") else header.strip()
    if not config.CLIENT_KEYS.get(key):
        raise HTTPException(status_code=401, detail="Неверный ключ доступа")

def _quote_val(val: str) -> str:
    val = str(val).replace("\r", " ").replace("\n", " ").strip()
    if any(ch in val for ch in (" ", "#", '"', "'")):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return val

def _load_prompts_store() -> dict:
    factory = agent.SYSTEM_PROMPT.strip()
    default_store = {
        "active": "default",
        "presets": {
            "default": {"name": "Заводской стандарт", "text": factory},
        },
    }
    if not PROMPTS_PATH.exists():
        PROMPTS_PATH.write_text(json.dumps(default_store, ensure_ascii=False, indent=2), encoding="utf-8")
        config.CUSTOM_SYSTEM_PROMPT = factory
        return default_store
    try:
        store = json.loads(PROMPTS_PATH.read_text(encoding="utf-8"))
        active_id = store.get("active", "default")
        presets = store.get("presets") or {}
        presets["default"] = {"name": "Заводской стандарт", "text": factory}
        if active_id in presets:
            config.CUSTOM_SYSTEM_PROMPT = presets[active_id]["text"]
        return {"active": active_id, "presets": presets}
    except Exception:
        return default_store

_load_prompts_store()

def _read_env_values() -> dict:
    data = {
        "BRIDGE_SSH_HOST": os.getenv("BRIDGE_SSH_HOST", ""),
        "BRIDGE_SSH_PORT": os.getenv("BRIDGE_SSH_PORT", "2222"),
        "BRIDGE_SSH_USER": os.getenv("BRIDGE_SSH_USER", "root"),
        "BRIDGE_SSH_KEY": os.getenv("BRIDGE_SSH_KEY", ""),
    }
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k, v_str = k.strip(), v.strip()
            if v_str.startswith('"') and v_str.endswith('"') and len(v_str) >= 2:
                v_clean = v_str[1:-1].replace('\\"', '"').replace('\\\\', '\\')
            elif v_str.startswith("'") and v_str.endswith("'") and len(v_str) >= 2:
                v_clean = v_str[1:-1]
            elif v_str.startswith("#"):
                v_clean = ""
            else:
                v_clean = v_str.split(" #", 1)[0].strip() if " #" in v_str else v_str
            if k in EDITABLE_KEYS:
                data[k] = v_clean
    return data

def _write_env_values(updates: dict):
    if "MAX_OUTPUT_TOKENS" in updates and str(updates["MAX_OUTPUT_TOKENS"]).strip():
        raw_tok = str(updates["MAX_OUTPUT_TOKENS"]).strip()
        if not raw_tok.isdigit() or not (64 <= int(raw_tok) <= 32768):
            raise HTTPException(status_code=400, detail="MAX_OUTPUT_TOKENS должен быть от 64 до 32768")

    for depth_key in ("PORTRAIT_OWNER_DEPTH", "PORTRAIT_GUESTS_DEPTH"):
        if depth_key in updates:
            val_d = str(updates[depth_key]).strip().lower()
            if val_d not in ("full", "light", "off"):
                raise HTTPException(status_code=400, detail=f"{depth_key}: допустимы full, light или off")

    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    updated_keys, new_lines = set(), []

    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k, rest = line.split("=", 1)
            key_clean = k.strip()
            if key_clean in updates and key_clean in EDITABLE_KEYS:
                comment = ""
                if "#" in rest and not rest.strip().startswith('"'):
                    comment = "  " + rest[rest.index("#"):]
                new_lines.append(f"{key_clean}={_quote_val(updates[key_clean])}{comment}")
                updated_keys.add(key_clean)
                continue
        new_lines.append(line)

    for k, v in updates.items():
        if k in EDITABLE_KEYS and k not in updated_keys:
            new_lines.append(f"{k}={_quote_val(v)}")

    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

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
        elif k == "TAVILY_API_KEY":
            config.TAVILY_API_KEY = val
        elif k == "PORTRAIT_OWNER_NAME":
            config.PORTRAIT_OWNER_NAME = val
        elif k == "PORTRAIT_OWNER_DEPTH":
            config.PORTRAIT_OWNER_DEPTH = val.lower()
        elif k == "PORTRAIT_GUESTS_DEPTH":
            config.PORTRAIT_GUESTS_DEPTH = val.lower()

async def _run_speaker_ssh(remote_cmd: str, stdin_bytes: bytes | None = None) -> tuple[int, str, str]:
    env = _read_env_values()
    host = env.get("BRIDGE_SSH_HOST", "").strip()
    port = env.get("BRIDGE_SSH_PORT", "2222").strip() or "2222"
    user = env.get("BRIDGE_SSH_USER", "root").strip() or "root"
    key = env.get("BRIDGE_SSH_KEY", "").strip()

    if not host or not key:
        return 255, "", "Не заданы BRIDGE_SSH_HOST или BRIDGE_SSH_KEY"
    key_path = Path(key)
    if not key_path.exists():
        return 255, "", f"Файл ключа не найден: {key}"

    cmd = [
        "ssh", "-i", str(key_path),
        "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=4",
        "-p", str(port), f"{user}@{host}", remote_cmd,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(input=stdin_bytes), timeout=8.0)
    return proc.returncode or 0, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")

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
    if "FISH_ENABLED" in updates:
        val_f = "1" if str(updates["FISH_ENABLED"]).strip() != "0" else "0"
        try:
            await _run_speaker_ssh(
                f"grep -q '^QUASAR_FISH_TTS=' /data/opt/quasar-bridge/runtime.env && "
                f"sed -i 's|^QUASAR_FISH_TTS=.*|QUASAR_FISH_TTS={val_f}|' /data/opt/quasar-bridge/runtime.env || "
                f"echo 'QUASAR_FISH_TTS={val_f}' >> /data/opt/quasar-bridge/runtime.env; "
                f"sh /data/opt/quasar-bridge/app/control.sh restart"
            )
        except Exception:
            pass
    return JSONResponse({"status": "ok", "settings": _read_env_values()})

@router.get("/admin/api/prompts")
async def get_prompts(request: Request):
    _check_auth(request)
    store = _load_prompts_store()
    return JSONResponse({**store, "factory_default": agent.SYSTEM_PROMPT.strip()})

@router.post("/admin/api/prompts")
async def save_prompt_preset(request: Request):
    _check_auth(request)
    body = await request.json()
    action = body.get("action", "save")
    store = _load_prompts_store()
    presets = store["presets"]
    pid = str(body.get("id") or "").strip()

    if action == "delete":
        if pid == "default":
            raise HTTPException(status_code=400, detail="Заводской пресет нельзя удалить")
        if pid and pid in presets:
            del presets[pid]
            if store["active"] == pid:
                store["active"] = "default"
    elif action == "activate":
        if pid in presets:
            store["active"] = pid
    else:
        name = str(body.get("name") or "Новый пресет").strip()
        text = str(body.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="Текст промпта не может быть пустым")
        if pid == "default" or not pid or action == "create":
            if pid == "default" and name == "Заводской стандарт":
                name = f"Мой пресет #{len(presets)}"
            pid = f"preset_{len(presets) + 1}_{os.urandom(2).hex()}"
        presets[pid] = {"name": name, "text": text}
        store["active"] = pid

    active_id = store["active"]
    if active_id in presets:
        config.CUSTOM_SYSTEM_PROMPT = presets[active_id]["text"]

    PROMPTS_PATH.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    return JSONResponse({"status": "ok", **store, "factory_default": agent.SYSTEM_PROMPT.strip()})

@router.get("/admin/api/speaker")
async def get_speaker_info(request: Request):
    _check_auth(request)
    env = _read_env_values()
    probe = (
        "echo '---MEM---'; free -m | awk '/Mem:/ {print $2\" \"$3\" \"$4}'; "
        "echo '---DISK---'; df -h /bkupgrade | awk 'NR==2 {print $2\" \"$3\" \"$4\" \"$5}'; "
        "echo '---UPTIME---'; uptime; "
        "echo '---BRIDGE---'; sh /data/opt/quasar-bridge/app/control.sh status 2>&1; "
        "echo '---CFG---'; cat /data/opt/quasar-bridge/config.json"
    )
    try:
        rc, out, err = await _run_speaker_ssh(probe)
    except Exception as e:
        return JSONResponse({"online": False, "host": env.get("BRIDGE_SSH_HOST"), "error": str(e)})

    if rc != 0 and "---CFG---" not in out:
        return JSONResponse({"online": False, "host": env.get("BRIDGE_SSH_HOST"), "error": err.strip() or "Нет связи"})

    sec, cur = {}, None
    for line in out.splitlines():
        if line.startswith("---") and line.endswith("---"):
            cur = line.strip("-")
            sec[cur] = []
        elif cur:
            sec[cur].append(line)

    mem_p = (" ".join(sec.get("MEM", []))).split()
    if len(mem_p) >= 3 and mem_p[0].isdigit():
        t_m, u_m, f_m = int(mem_p[0]), int(mem_p[1]), int(mem_p[2])
        avail_m = max(f_m, t_m - u_m)
        mem_info = {"total": t_m, "used": u_m, "free": f_m, "avail": avail_m, "cache": max(0, avail_m - f_m)}
    else:
        mem_info = None
    disk_p = (" ".join(sec.get("DISK", []))).split()
    disk_info = {"total": disk_p[0], "used": disk_p[1], "free": disk_p[2], "pct": int(disk_p[3].rstrip("%"))} if len(disk_p) >= 4 and disk_p[3].rstrip("%").isdigit() else None
    up_raw = " ".join(sec.get("UPTIME", [])).strip()
    up_m = re.search(r"up\s+([^,]+)", up_raw)
    devices, def_route, listen_after, raw_cfg = [], "llm", True, ""
    try:
        raw_cfg = "\n".join(sec.get("CFG", [])).strip()
        cfg_json = json.loads(raw_cfg)
        def_route = cfg_json.get("routing", {}).get("default_route", "llm")
        listen_after = bool(cfg_json.get("listen_after_reply", True))
        for rule in cfg_json.get("routing", {}).get("rules", []):
            if rule.get("name") == "home_devices":
                groups = rule.get("match", {}).get("contains_all_groups")
                if groups and isinstance(groups[0], list):
                    devices = groups[0]
                break
    except Exception:
        pass

    return JSONResponse({
        "online": True, "host": env.get("BRIDGE_SSH_HOST"),
        "mem": mem_info, "disk": disk_info,
        "uptime": up_m.group(1) if up_m else up_raw,
        "bridge_status": " ".join(sec.get("BRIDGE", [])).strip(),
        "devices": devices,
        "default_route": def_route,
        "listen_after_reply": listen_after,
        "raw_config": raw_cfg,
    })

@router.post("/admin/api/speaker/devices")
async def save_speaker_devices(request: Request):
    _check_auth(request)
    body = await request.json()

    if "raw_config" in body and body["raw_config"] is not None:
        try:
            cfg_json = json.loads(str(body["raw_config"]))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Ошибка синтаксиса JSON: {e}")
    else:
        rc, out, err = await _run_speaker_ssh("cat /data/opt/quasar-bridge/config.json")
        if rc != 0:
            raise HTTPException(status_code=502, detail=f"Ошибка чтения: {err}")
        try:
            cfg_json = json.loads(out)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

        if "devices" in body:
            cleaned = [str(x).strip().lower() for x in (body.get("devices") or []) if str(x).strip()]
            if not cleaned:
                raise HTTPException(status_code=400, detail="Список устройств пуст")
            for rule in cfg_json.get("routing", {}).get("rules", []):
                if rule.get("name") == "home_devices":
                    rule["match"]["contains_all_groups"][0] = cleaned
                    break

        if "default_route" in body and body["default_route"] in ("llm", "yandex"):
            routing = cfg_json.setdefault("routing", {})
            routing["default_route"] = body["default_route"]
            rules = routing.setdefault("rules", [])
            has_alyosha = any(r.get("name") == "alyosha_wake" for r in rules)
            if not has_alyosha:
                rules.insert(0, {
                    "name": "alyosha_wake",
                    "route": "llm",
                    "match": {"regex": "^\\s*(?:алиса[,\\s]+)?(?:позови\\s+ал[её]шу|ал[её]ша)(?:[,\\s:!?.]|$)"}
                })

        if "listen_after_reply" in body:
            cfg_json["listen_after_reply"] = bool(body["listen_after_reply"])

    payload = (json.dumps(cfg_json, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    rc2, out2, err2 = await _run_speaker_ssh(
        "cat > /data/opt/quasar-bridge/config.json.tmp && mv /data/opt/quasar-bridge/config.json.tmp /data/opt/quasar-bridge/config.json && sh /data/opt/quasar-bridge/app/control.sh restart",
        stdin_bytes=payload,
    )
    if rc2 != 0:
        raise HTTPException(status_code=502, detail=f"Ошибка записи: {err2 or out2}")
    return JSONResponse({"status": "ok"})

@router.get("/admin", response_class=HTMLResponse)
async def admin_page():
    if not HTML_PATH.exists():
        return HTMLResponse("Файл static/admin.html не найден", status_code=500)
    return HTMLResponse(HTML_PATH.read_text(encoding="utf-8"))
