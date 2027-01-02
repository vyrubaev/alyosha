import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
HTML_PATH = BASE_DIR / "admin.html"
PROMPTS_PATH = BASE_DIR / "prompts.json"
LLM_PROFILES_PATH = BASE_DIR / "llm_profiles.json"
VOICES_PATH = BASE_DIR / "voices.json"

ALLOWED_ENV_KEYS = {
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_API_KEY",
    "MAX_OUTPUT_TOKENS",
    "SEARCH_PROVIDER",
    "TAVILY_API_KEY",
    "FISH_MODEL",
    "FISH_VOICE",
    "FISH_ENABLED",
    "FISH_API_KEY",
    "BRIDGE_SSH_HOST",
    "BRIDGE_SSH_PORT",
    "BRIDGE_SSH_USER",
    "BRIDGE_SSH_KEY",
}


class SettingsPayload(BaseModel):
    settings: dict[str, Any]


class PromptPayload(BaseModel):
    action: str = "save"
    id: str = "default"
    name: str = ""
    text: str = ""


class SpeakerDevicesPayload(BaseModel):
    raw_config: str | None = None
    devices: list[str] | None = None
    default_route: str | None = None
    listen_after_reply: bool | None = None
    restart_bridge: bool = False


def _read_env_map() -> dict[str, str]:
    out: dict[str, str] = {}
    if not ENV_PATH.exists():
        return out
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _write_env_updates(updates: dict[str, str]) -> None:
    if ENV_PATH.exists():
        shutil.copy2(ENV_PATH, ENV_PATH.with_suffix(".env.bak"))
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    else:
        lines = []

    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in line:
            k = line.split("=", 1)[0].strip()
            if k in updates:
                val = str(updates[k]).replace("\n", " ").strip()
                new_lines.append(f"{k}={val}")
                seen.add(k)
                continue
        new_lines.append(line)

    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={str(v).replace(chr(10), ' ').strip()}")

    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _load_prompts(factory_default: str) -> dict[str, Any]:
    if PROMPTS_PATH.exists():
        try:
            data = json.loads(PROMPTS_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    else:
        data = {}
    presets = data.get("presets") if isinstance(data.get("presets"), dict) else {}
    if "default" not in presets:
        presets["default"] = {"name": "По умолчанию", "text": factory_default}
    active = data.get("active") if data.get("active") in presets else "default"
    return {"active": active, "presets": presets, "factory_default": factory_default}


def _save_prompts(data: dict[str, Any]) -> None:
    PROMPTS_PATH.write_text(
        json.dumps({"active": data["active"], "presets": data["presets"]}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


async def _ssh_speaker(env: dict[str, str], remote_cmd: str, timeout: float = 8.0) -> tuple[int, str, str]:
    host = env.get("BRIDGE_SSH_HOST", "").strip()
    if not host:
        return 1, "", "BRIDGE_SSH_HOST не задан"
    port = env.get("BRIDGE_SSH_PORT", "22").strip() or "22"
    user = env.get("BRIDGE_SSH_USER", "root").strip() or "root"
    key = env.get("BRIDGE_SSH_KEY", "").strip()

    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=4", "-p", port]
    if key:
        cmd += ["-i", key]
    cmd += [f"{user}@{host}", remote_cmd]

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 1, "", "SSH timeout"
    return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


class LlmProfileItem(BaseModel):
    name: str
    base_url: str
    model: str
    api_key: str | None = None


class LlmProfileUpsertPayload(BaseModel):
    id: str
    profile: LlmProfileItem


class VoiceItem(BaseModel):
    name: str
    voice_id: str
    model: str | None = None


class VoiceUpsertPayload(BaseModel):
    id: str
    voice: VoiceItem


def _load_json_store(path: Path, default_active: str, collection_key: str) -> dict[str, Any]:
    if not path.exists():
        return {"active": default_active, collection_key: {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"active": default_active, collection_key: {}}
    if not isinstance(data, dict):
        return {"active": default_active, collection_key: {}}
    items = data.get(collection_key)
    if not isinstance(items, dict):
        items = {}
    return {"active": str(data.get("active") or default_active), collection_key: items}


def _save_json_store(path: Path, payload: dict[str, Any], secure: bool = False) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600 if secure else 0o644)
    os.replace(tmp, path)


def _sanitize_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ_-]+", "_", (raw or "").strip()).strip("_")
    if not cleaned:
        raise HTTPException(status_code=400, detail="Invalid id")
    return cleaned[:48]


def create_admin_router(auth_dep, apply_runtime_settings, apply_runtime_prompt, get_factory_prompt, get_runtime_prompt=None) -> APIRouter:
    router = APIRouter()

    @router.get("/admin", response_class=HTMLResponse)
    async def admin_page():
        if not HTML_PATH.exists():
            raise HTTPException(status_code=404, detail="admin.html not found")
        return HTMLResponse(HTML_PATH.read_text(encoding="utf-8"))

    @router.get("/admin/api/settings", dependencies=[Depends(auth_dep)])
    async def get_settings():
        env = _read_env_map()
        secret_keys = {"TAVILY_API_KEY", "LLM_API_KEY", "FISH_API_KEY"}
        safe = {k: env.get(k, os.getenv(k, "")) for k in ALLOWED_ENV_KEYS if k not in secret_keys}
        for sk in secret_keys:
            safe[sk] = ""
        safe["has_tavily_key"] = bool(env.get("TAVILY_API_KEY") or os.getenv("TAVILY_API_KEY"))
        safe["has_llm_key"] = bool(env.get("LLM_API_KEY") or os.getenv("LLM_API_KEY"))
        safe["has_fish_key"] = bool(env.get("FISH_API_KEY") or os.getenv("FISH_API_KEY"))
        return {"settings": safe}

    @router.post("/admin/api/settings", dependencies=[Depends(auth_dep)])
    async def post_settings(payload: SettingsPayload):
        updates: dict[str, str] = {}
        for k, v in (payload.settings or {}).items():
            if k not in ALLOWED_ENV_KEYS:
                continue
            if k in {"TAVILY_API_KEY", "LLM_API_KEY", "FISH_API_KEY"} and not str(v or "").strip():
                continue
            updates[k] = str(v).strip()
        _write_env_updates(updates)
        for k, v in updates.items():
            os.environ[k] = v
        apply_runtime_settings(updates)
        return {"status": "ok", "updated": sorted(updates.keys())}

    @router.get("/admin/api/prompts", dependencies=[Depends(auth_dep)])
    async def get_prompts():
        data = _load_prompts(get_factory_prompt())
        runtime_text = get_runtime_prompt() if callable(get_runtime_prompt) else ""
        data["runtime_preview"] = runtime_text[:1500]
        data["runtime_len"] = len(runtime_text)
        return data

    @router.post("/admin/api/prompts", dependencies=[Depends(auth_dep)])
    async def post_prompts(payload: PromptPayload):
        data = _load_prompts(get_factory_prompt())
        presets = data["presets"]
        action = (payload.action or "save").strip()
        pid = re.sub(r"[^a-zA-Z0-9_-]", "_", (payload.id or "preset").strip()) or "preset"

        if action == "create":
            slug = re.sub(r"[^a-z0-9_-]+", "-", (payload.name or "preset").lower()).strip("-") or "preset"
            pid = f"{slug}-{len(presets) + 1}"
            presets[pid] = {"name": payload.name.strip() or pid, "text": payload.text}
            data["active"] = pid
        elif action == "delete":
            if pid == "default":
                raise HTTPException(status_code=400, detail="Нельзя удалить пресет по умолчанию")
            presets.pop(pid, None)
            if data["active"] == pid:
                data["active"] = "default"
        elif action == "activate":
            if pid in presets:
                data["active"] = pid
        else:
            if pid not in presets:
                presets[pid] = {"name": payload.name.strip() or pid, "text": payload.text}
            else:
                if pid != "default" and payload.name.strip():
                    presets[pid]["name"] = payload.name.strip()
                presets[pid]["text"] = payload.text
            data["active"] = pid

        _save_prompts(data)
        active_text = presets[data["active"]]["text"]
        apply_runtime_prompt(active_text)
        return _load_prompts(get_factory_prompt())

    @router.get("/admin/api/speaker", dependencies=[Depends(auth_dep)])
    async def get_speaker():
        env = _read_env_map()
        host = env.get("BRIDGE_SSH_HOST", "").strip()
        rc, out, err = await _ssh_speaker(
            env,
            "cat /data/opt/quasar-bridge/config.json 2>/dev/null || echo '{}'; echo '---META---'; uptime -p 2>/dev/null || true; free -m 2>/dev/null || true; df -h /data 2>/dev/null || true",
        )
        if rc != 0:
            return {"online": False, "host": host or "—", "error": err.strip() or "SSH недоступен"}

        raw_cfg, _, meta = out.partition("---META---")
        raw_cfg = raw_cfg.strip()
        try:
            cfg = json.loads(raw_cfg or "{}")
        except Exception:
            cfg = {}

        mem = None
        m_mem = re.search(r"Mem:\s+(\d+)\s+(\d+)\s+(\d+)\s+\d+\s+\d+\s+(\d+)", meta)
        if m_mem:
            total, used, free, avail = map(int, m_mem.groups())
            mem = {"total": total, "used": used, "free": free, "avail": avail}

        disk = None
        m_disk = re.search(r"\S+\s+(\S+)\s+(\S+)\s+(\S+)\s+(\d+)%", meta)
        if m_disk:
            total, used, free, pct = m_disk.groups()
            disk = {"total": total, "used": used, "free": free, "pct": int(pct)}

        uptime = next((ln.strip() for ln in meta.splitlines() if ln.strip().startswith("up ")), "")
        return {
            "online": True,
            "host": host,
            "uptime": uptime,
            "bridge_status": "healthy",
            "mem": mem,
            "disk": disk,
            "default_route": cfg.get("default_route", "llm"),
            "listen_after_reply": cfg.get("listen_after_reply", True),
            "devices": cfg.get("devices", []),
            "raw_config": json.dumps(cfg, ensure_ascii=False, indent=2),
        }

    @router.post("/admin/api/speaker/devices", dependencies=[Depends(auth_dep)])
    async def post_speaker_devices(payload: SpeakerDevicesPayload):
        env = _read_env_map()
        rc, out, err = await _ssh_speaker(env, "cat /data/opt/quasar-bridge/config.json 2>/dev/null || echo '{}'")
        if rc != 0:
            raise HTTPException(status_code=502, detail=err.strip() or "SSH недоступен")
        try:
            cfg = json.loads(out.strip() or "{}")
        except Exception:
            cfg = {}

        if payload.raw_config is not None:
            try:
                cfg = json.loads(payload.raw_config)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Некорректный JSON: {exc}")
        else:
            if payload.devices is not None:
                cfg["devices"] = payload.devices
            if payload.default_route is not None:
                cfg["default_route"] = payload.default_route
            if payload.listen_after_reply is not None:
                cfg["listen_after_reply"] = payload.listen_after_reply

        encoded = json.dumps(cfg, ensure_ascii=False, indent=2)
        rc2, _, err2 = await _ssh_speaker(
            env,
            f"cat <<'JSON' > /data/opt/quasar-bridge/config.json\n{encoded}\nJSON",
        )
        if rc2 != 0:
            raise HTTPException(status_code=502, detail=err2.strip() or "Не удалось записать config.json")

        restarted = False
        restart_info = ""
        if payload.restart_bridge:
            restart_cmd = (
                "if [ -x /etc/init.d/quasar-bridge ]; then /etc/init.d/quasar-bridge restart; "
                "elif [ -x /data/opt/quasar-bridge/restart.sh ]; then /data/opt/quasar-bridge/restart.sh; "
                "else PID=$(pidof quasar-bridge 2>/dev/null || true); "
                "[ -n \"$PID\" ] && kill -TERM $PID || true; fi"
            )
            rc3, out3, err3 = await _ssh_speaker(env, restart_cmd, timeout=12.0)
            restarted = rc3 == 0
            restart_info = (out3 or err3).strip()
            if not restarted:
                raise HTTPException(
                    status_code=502,
                    detail=f"config.json сохранён, но рестарт моста не удался: {restart_info or 'SSH error'}",
                )

        return {"status": "ok", "restarted": restarted, "restart_info": restart_info}


    @router.get("/admin/api/llm-profiles", dependencies=[Depends(auth_dep)])
    async def get_llm_profiles():
        store = _load_json_store(LLM_PROFILES_PATH, "", "profiles")
        safe_profiles: dict[str, dict[str, Any]] = {}
        for pid, prof in store["profiles"].items():
            if not isinstance(prof, dict):
                continue
            safe_profiles[pid] = {
                "name": str(prof.get("name") or pid),
                "base_url": str(prof.get("base_url") or ""),
                "model": str(prof.get("model") or ""),
                "has_key": bool(prof.get("api_key")),
            }
        return {"active": store["active"], "profiles": safe_profiles}

    @router.post("/admin/api/llm-profiles", dependencies=[Depends(auth_dep)])
    async def upsert_llm_profile(payload: LlmProfileUpsertPayload):
        pid = _sanitize_id(payload.id)
        store = _load_json_store(LLM_PROFILES_PATH, "", "profiles")
        existing = store["profiles"].get(pid) if isinstance(store["profiles"].get(pid), dict) else {}
        new_key = (payload.profile.api_key or "").strip()
        api_key = new_key if new_key else str(existing.get("api_key") or "")
        store["profiles"][pid] = {
            "name": payload.profile.name.strip() or pid,
            "base_url": payload.profile.base_url.strip().rstrip("/"),
            "model": payload.profile.model.strip(),
            "api_key": api_key,
        }
        if not store["active"]:
            store["active"] = pid
        _save_json_store(LLM_PROFILES_PATH, store, secure=True)
        return {"status": "ok", "id": pid}

    @router.post("/admin/api/llm-profiles/{profile_id}/activate", dependencies=[Depends(auth_dep)])
    async def activate_llm_profile(profile_id: str):
        pid = _sanitize_id(profile_id)
        store = _load_json_store(LLM_PROFILES_PATH, "", "profiles")
        prof = store["profiles"].get(pid)
        if not isinstance(prof, dict):
            raise HTTPException(status_code=404, detail="Profile not found")
        updates: dict[str, str] = {
            "LLM_BASE_URL": str(prof.get("base_url") or "").rstrip("/"),
            "LLM_MODEL": str(prof.get("model") or ""),
        }
        api_key = str(prof.get("api_key") or "").strip()
        if api_key:
            updates["LLM_API_KEY"] = api_key
        _write_env_updates(updates)
        for k, v in updates.items():
            os.environ[k] = v
        apply_runtime_settings(updates)
        store["active"] = pid
        _save_json_store(LLM_PROFILES_PATH, store, secure=True)
        return {"status": "ok", "active": pid, "updated": sorted(updates.keys())}

    @router.delete("/admin/api/llm-profiles/{profile_id}", dependencies=[Depends(auth_dep)])
    async def delete_llm_profile(profile_id: str):
        pid = _sanitize_id(profile_id)
        store = _load_json_store(LLM_PROFILES_PATH, "", "profiles")
        if pid not in store["profiles"]:
            raise HTTPException(status_code=404, detail="Profile not found")
        del store["profiles"][pid]
        if store["active"] == pid:
            store["active"] = next(iter(store["profiles"].keys()), "")
        _save_json_store(LLM_PROFILES_PATH, store, secure=True)
        return {"status": "ok", "active": store["active"]}

    @router.get("/admin/api/voices", dependencies=[Depends(auth_dep)])
    async def get_voices():
        return _load_json_store(VOICES_PATH, "", "voices")

    @router.post("/admin/api/voices", dependencies=[Depends(auth_dep)])
    async def upsert_voice(payload: VoiceUpsertPayload):
        vid = _sanitize_id(payload.id)
        store = _load_json_store(VOICES_PATH, "", "voices")
        entry: dict[str, Any] = {
            "name": payload.voice.name.strip() or vid,
            "voice_id": payload.voice.voice_id.strip(),
        }
        if payload.voice.model and payload.voice.model.strip():
            entry["model"] = payload.voice.model.strip()
        store["voices"][vid] = entry
        if not store["active"]:
            store["active"] = vid
        _save_json_store(VOICES_PATH, store, secure=False)
        return {"status": "ok", "id": vid}

    @router.post("/admin/api/voices/{voice_id}/activate", dependencies=[Depends(auth_dep)])
    async def activate_voice(voice_id: str):
        vid = _sanitize_id(voice_id)
        store = _load_json_store(VOICES_PATH, "", "voices")
        voice = store["voices"].get(vid)
        if not isinstance(voice, dict):
            raise HTTPException(status_code=404, detail="Voice not found")
        updates: dict[str, str] = {"FISH_VOICE": str(voice.get("voice_id") or "")}
        if voice.get("model"):
            updates["FISH_MODEL"] = str(voice["model"])
        _write_env_updates(updates)
        for k, v in updates.items():
            os.environ[k] = v
        apply_runtime_settings(updates)
        store["active"] = vid
        _save_json_store(VOICES_PATH, store, secure=False)
        return {"status": "ok", "active": vid, "updated": sorted(updates.keys())}

    @router.delete("/admin/api/voices/{voice_id}", dependencies=[Depends(auth_dep)])
    async def delete_voice(voice_id: str):
        vid = _sanitize_id(voice_id)
        store = _load_json_store(VOICES_PATH, "", "voices")
        if vid not in store["voices"]:
            raise HTTPException(status_code=404, detail="Voice not found")
        del store["voices"][vid]
        if store["active"] == vid:
            store["active"] = next(iter(store["voices"].keys()), "")
        _save_json_store(VOICES_PATH, store, secure=False)
        return {"status": "ok", "active": store["active"]}

    return router
