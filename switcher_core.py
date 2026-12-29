# -*- coding: utf-8 -*-
"""
Codex 极速中转切换器核心引擎（switcher_core.py）

功能：
1. 管理「多官方 ChatGPT 账号」与「自定义中转加速站」，绝不修改任何用户 MCP 配置。
2. 只读导入 Codex++（~/.codex-session-delete/gateway.json）中的全部官方账号（跳过中转站）。
3. 支持官方账号实时额度查询（5 小时窗口 & 7 天周窗口剩余百分比、重置时间、并发批量刷新、401 自动续期 Token）。
4. 支持模型多选与一键拉取远程模型，自动生成 Codex 原生兼容的 model_catalog_json 文件，让客户端模型下拉框直接显示你勾选的全部模型。
5. 中转站原生兼容模式（model_provider="openai" + openai_base_url + apikey）保留全部旧会话，自动启用 WebSocket 长连接 + prewarm + fast/priority 加速。
"""

from __future__ import annotations

import base64
import copy
import datetime
import glob
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Callable


def _resolve_resource_dir() -> Path:
    """资源目录（兼容 PyInstaller 打包后的 sys._MEIPASS 与源码目录）。"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS"))
    return Path(__file__).resolve().parent


def _resolve_data_dir() -> Path:
    """
    用户数据目录：
    1. 支持环境变量 CODEX_SWITCHER_DATA_DIR 覆盖；
    2. 打包为安装版（sys.frozen）时存入 %APPDATA%\\CodexSwitcher（避免写入只读 Program Files）；
    3. 源码直接运行时，若同级目录已存在 profiles.json 则继续使用同级目录，否则默认存入 %APPDATA%\\CodexSwitcher。
    """
    env_dir = os.environ.get("CODEX_SWITCHER_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    src_dir = Path(__file__).resolve().parent
    if not getattr(sys, "frozen", False) and (src_dir / "profiles.json").exists():
        return src_dir
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "CodexSwitcher"
    return Path.home() / ".codex-switcher"


# 应用版本号与仓库信息（单一数据源）
APP_VERSION = "1.2.0"
GITHUB_REPO = "taoyangtech/CodexSwitcher"

# 路径常量
CODEX_DIR = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
CODEXPP_GATEWAY_PATH = Path.home() / ".codex-session-delete" / "gateway.json"
APP_DIR = _resolve_resource_dir()
DATA_DIR = _resolve_data_dir()
PROFILES_PATH = DATA_DIR / "profiles.json"
ACCOUNTS_DIR = DATA_DIR / "accounts"
CATALOGS_DIR = DATA_DIR / "catalogs"
BACKUP_DIR = DATA_DIR / "backups"

from local_proxy import (
    DEFAULT_PROXY_HOST,
    DEFAULT_PROXY_PORT,
    load_proxy_state,
    save_proxy_state,
)

# OpenAI Codex 官方 OAuth 续期客户端 ID
CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"

VALID_MODES = ("official", "openai_compat", "custom_provider")
VALID_EFFORTS = ("low", "medium", "high", "xhigh")
VALID_TIERS = ("fast", "default", "flex")

DEFAULT_ENABLED_MODELS = [
    "gpt-6.3-astra",
    "gpt-6.2-astra",
    "gpt-6.2-sol",
    "gpt-6.1-sol",
    "gpt-6-astra",
    "gpt-6-sol",
]


@dataclass
class Profile:
    """单个官方账号或中转站配置档案。"""
    id: str
    name: str
    mode: str = "openai_compat"           # official | openai_compat | custom_provider
    base_url: str = ""
    api_key: str = ""
    model: str = "gpt-6.3-astra"
    enabled_models: list[str] = field(default_factory=lambda: list(DEFAULT_ENABLED_MODELS))
    available_models: list[str] = field(default_factory=list)
    reasoning_effort: str = "high"        # low | medium | high | xhigh
    service_tier: str = "fast"            # fast | default | flex
    supports_websockets: bool = True
    force_priority_proxy: bool = False    # 启用本地 WebSocket/HTTP 转发以绕过桌面端 ApiKey 覆盖 default
    notes: str = ""
    # 官方账号专属元信息
    email: str = ""
    plan: str = ""
    account_id: str = ""
    auth_file: str = ""
    # 缓存数据
    last_probe: dict[str, Any] = field(default_factory=dict)
    last_quota: dict[str, Any] = field(default_factory=dict)

    def normalized_provider_id(self) -> str:
        """生成合法且不与内置保留名冲突的 custom_provider ID。"""
        raw = re.sub(r"[^a-zA-Z0-9_-]+", "_", self.id.strip().lower()).strip("_")
        if not raw or raw in {"openai", "azure", "oss"}:
            raw = f"relay_{raw or 'custom'}"
        return raw


def _parse_official_name(raw_name: str) -> tuple[str, str]:
    text = (raw_name or "").strip()
    if "·" in text:
        left, right = [part.strip() for part in text.split("·", 1)]
        return left, right
    if "@" in text:
        return "ChatGPT", text
    return text or "ChatGPT", ""


def _extract_account_id_from_auth(auth_obj: dict[str, Any]) -> str:
    tokens = auth_obj.get("tokens")
    if isinstance(tokens, dict) and tokens.get("account_id"):
        return str(tokens["account_id"])
    return ""


def _safe_filename(raw_id: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_id.strip())
    return clean or f"acc_{int(time.time())}"


def _dedupe_models(models: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in models:
        s = str(m).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


# ==================== 模型元数据与多选目录生成 ====================

def _load_template_models_map(codex_dir: Path = CODEX_DIR) -> dict[str, dict[str, Any]]:
    """从本地 Codex 缓存加载官方完整模型元数据模板表（slug -> model_dict）。"""
    mapping: dict[str, dict[str, Any]] = {}
    candidates = [
        codex_dir / "models_cache.json",
        codex_dir / "model-catalogs" / "codex-plus-gateway.json",
        codex_dir / "codex-models.json",
    ]
    for path in candidates:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for item in data.get("models", []):
                if isinstance(item, dict) and item.get("slug"):
                    slug = str(item["slug"])
                    if slug not in mapping and "/" not in slug:
                        mapping[slug] = item
        except Exception:
            continue
    return mapping


def get_builtin_model_pool(codex_dir: Path = CODEX_DIR) -> list[str]:
    """获取本机 Codex 已知的官方模型候选清单。"""
    tmap = _load_template_models_map(codex_dir)
    preferred = [m for m in DEFAULT_ENABLED_MODELS if m in tmap]
    others = [
        slug
        for slug in tmap.keys()
        if slug not in preferred and slug not in ("gpt-reserve", "codex-auto-review")
    ]
    pool = _dedupe_models(preferred + others + DEFAULT_ENABLED_MODELS)
    return pool


def fetch_remote_models(base_url: str, api_key: str) -> dict[str, Any]:
    """向中转站拉取 /v1/models 可用模型列表，对话编码模型排在前面。"""
    base = base_url.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
    if not api_key.strip():
        raise ValueError("API Key 不能为空")

    req = urllib.request.Request(
        f"{base}/models",
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "User-Agent": "codex-cli/0.180.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    raw_ids = [str(m.get("id", "")).strip() for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]
    raw_ids = _dedupe_models(raw_ids)

    # 将对话/代码模型排在前，纯绘图/嵌入模型排在后
    def sort_key(mid: str) -> tuple[int, str]:
        low = mid.lower()
        is_non_chat = any(k in low for k in ("image", "embedding", "whisper", "tts", "dall-e", "moderation"))
        if mid == "gpt-6.3-astra":
            return (0, mid)
        if not is_non_chat and ("astra" in low or "sol" in low or "gpt" in low or "codex" in low):
            return (1, mid)
        if not is_non_chat:
            return (2, mid)
        return (3, mid)

    sorted_ids = sorted(raw_ids, key=sort_key)
    chat_models = [
        m for m in sorted_ids
        if not any(k in m.lower() for k in ("image", "embedding", "whisper", "tts", "dall-e", "moderation"))
    ]
    return {
        "ok": True,
        "all_models": sorted_ids,
        "chat_models": chat_models or sorted_ids,
        "count": len(sorted_ids),
    }


def build_model_catalog_file(
    profile: Profile,
    codex_dir: Path = CODEX_DIR,
    catalogs_dir: Path = CATALOGS_DIR,
) -> Path | None:
    """
    根据用户多选的 profile.enabled_models 生成 Codex 原生兼容的 model_catalog_json。
    确保默认主模型排第一位，所有勾选模型 visibility="list"，未见过的自定义模型安全继承标准模板。
    """
    selected = _dedupe_models(profile.enabled_models or [])
    default_model = profile.model.strip() or "gpt-6.3-astra"
    if not selected:
        return None
    if default_model in selected:
        selected.remove(default_model)
    ordered_slugs = [default_model] + selected

    tmap = _load_template_models_map(codex_dir)
    fallback_tpl = tmap.get("gpt-6.3-astra") or (next(iter(tmap.values())) if tmap else None)
    if fallback_tpl is None:
        # 全新电脑尚无 models_cache.json 时的完整兼容兜底模板（含 Codex 内核全部必填字段）
        fallback_tpl = {
            "slug": "gpt-6.3-astra",
            "display_name": "GPT-6.3-Astra",
            "description": "Custom configured model",
            "base_instructions": "",
            "default_reasoning_level": "high",
            "supported_reasoning_levels": [
                {"effort": "low", "description": "Fast responses with lighter reasoning"},
                {"effort": "medium", "description": "Balances speed and reasoning depth"},
                {"effort": "high", "description": "Greater reasoning depth for complex problems"},
                {"effort": "xhigh", "description": "Extra high reasoning depth"},
            ],
            "shell_type": "unified_exec",
            "visibility": "list",
            "supported_in_api": True,
            "priority": 1,
            "additional_speed_tiers": ["fast"],
            "service_tiers": [
                {"id": "priority", "name": "Fast", "description": "2x speed, increased usage"}
            ],
            "supports_reasoning_summaries": True,
            "default_reasoning_summary": "none",
            "support_verbosity": True,
            "default_verbosity": "low",
            "apply_patch_tool_type": "freeform",
            "web_search_tool_type": "text_and_image",
            "truncation_policy": {"mode": "tokens", "limit": 10000},
            "supports_image_detail_original": True,
            "context_window": 272000,
            "effective_context_window_percent": 95,
            "experimental_supported_tools": [],
            "input_modalities": ["text", "image"],
            "supports_parallel_tool_calls": True,
        }

    catalog_models: list[dict[str, Any]] = []
    for idx, slug in enumerate(ordered_slugs, start=1):
        if slug in tmap:
            entry = copy.deepcopy(tmap[slug])
        else:
            entry = copy.deepcopy(fallback_tpl)
            entry["slug"] = slug
            entry["display_name"] = slug
            entry["description"] = f"Custom model: {slug}"
        entry["visibility"] = "list"
        entry["supported_in_api"] = True
        entry["priority"] = idx
        catalog_models.append(entry)

    catalogs_dir.mkdir(parents=True, exist_ok=True)
    out_path = catalogs_dir / f"{_safe_filename(profile.id)}.models.json"
    tmp_path = out_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps({"models": catalog_models}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp_path.replace(out_path)
    return out_path


# ==================== 官方账号实时额度查询与自动续期 ====================

def _format_reset_time(reset_at: int | None, reset_after_seconds: int | None) -> str:
    """将重置时间戳格式化为友好中文（如 '今日 14:42 (4h 50m)' 或 '01-04 09:42 (6天 23h)'）。"""
    parts: list[str] = []
    if reset_at:
        dt = datetime.datetime.fromtimestamp(int(reset_at))
        now = datetime.datetime.now()
        if dt.date() == now.date():
            parts.append(f"今日 {dt.strftime('%H:%M')}")
        elif dt.date() == (now.date() + datetime.timedelta(days=1)):
            parts.append(f"明日 {dt.strftime('%H:%M')}")
        else:
            parts.append(dt.strftime("%m-%d %H:%M"))

    if reset_after_seconds is not None and reset_after_seconds >= 0:
        secs = int(reset_after_seconds)
        days, rem = divmod(secs, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        if days > 0:
            parts.append(f"{days}天{hours}h后")
        elif hours > 0:
            parts.append(f"{hours}h{mins}m后")
        else:
            parts.append(f"{mins}m后")
    return " · ".join(parts) if parts else "未知"


def _refresh_official_oauth_token(auth_obj: dict[str, Any]) -> dict[str, Any] | None:
    """当 access_token 过期（401）时，使用 refresh_token 自动静默续期。"""
    tokens = auth_obj.get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("refresh_token"):
        return None

    body = json.dumps({
        "client_id": CODEX_OAUTH_CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "scope": "openid profile email",
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://auth.openai.com/oauth/token",
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
        if res.get("access_token"):
            updated = copy.deepcopy(auth_obj)
            updated["tokens"]["access_token"] = res["access_token"]
            if res.get("id_token"):
                updated["tokens"]["id_token"] = res["id_token"]
            if res.get("refresh_token"):
                updated["tokens"]["refresh_token"] = res["refresh_token"]
            updated["last_refresh"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return updated
    except Exception:
        return None
    return None


def _parse_window_quota(win: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(win, dict):
        return None
    used = float(win.get("used_percent", 0) or 0)
    rem = max(0.0, min(100.0, round(100.0 - used, 1)))
    reset_at = win.get("reset_at")
    reset_after = win.get("reset_after_seconds")
    return {
        "used_percent": round(used, 1),
        "remaining_percent": rem,
        "window_seconds": win.get("limit_window_seconds"),
        "reset_at": reset_at,
        "reset_after_seconds": reset_after,
        "reset_label": _format_reset_time(reset_at, reset_after),
    }


def fetch_official_quota(
    profile: Profile,
    accounts_dir: Path = ACCOUNTS_DIR,
    codex_dir: Path = CODEX_DIR,
) -> dict[str, Any]:
    """查询单个官方 ChatGPT 账号的实时 5 小时 / 7 天额度，遇到 401 自动续期 Token。"""
    if profile.mode != "official":
        return {"ok": False, "error": "仅官方账号支持 ChatGPT 额度查询"}

    auth_file = (accounts_dir / profile.auth_file) if profile.auth_file else None
    if not auth_file or not auth_file.exists():
        return {"ok": False, "error": "缺少本地凭据文件"}

    auth_obj = json.loads(auth_file.read_text(encoding="utf-8"))
    tokens = auth_obj.get("tokens") or {}
    access_token = tokens.get("access_token", "")
    account_id = tokens.get("account_id") or profile.account_id
    if not access_token:
        return {"ok": False, "error": "凭据中无 access_token"}

    def call_usage(tok: str) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {tok}",
            "User-Agent": "codex-cli/0.180.0",
            "Accept": "application/json",
        }
        if account_id:
            headers["ChatGPT-Account-Id"] = account_id
        req = urllib.request.Request("https://chatgpt.com/backend-api/wham/usage", headers=headers)
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    raw: dict[str, Any] | None = None
    refreshed = False
    try:
        raw = call_usage(access_token)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            new_auth = _refresh_official_oauth_token(auth_obj)
            if new_auth:
                auth_file.write_text(json.dumps(new_auth, ensure_ascii=False, indent=2), encoding="utf-8")
                # 若当前运行中的 auth.json 正是该账号，一并刷新
                live_auth_path = codex_dir / "auth.json"
                if live_auth_path.exists():
                    try:
                        live_obj = json.loads(live_auth_path.read_text(encoding="utf-8"))
                        if _extract_account_id_from_auth(live_obj) == account_id:
                            live_auth_path.write_text(
                                json.dumps(new_auth, ensure_ascii=False, indent=2), encoding="utf-8"
                            )
                    except Exception:
                        pass
                refreshed = True
                try:
                    raw = call_usage(new_auth["tokens"]["access_token"])
                except Exception as retry_exc:
                    return {"ok": False, "error": f"Token 续期后仍查询失败: {retry_exc}"}
            else:
                return {"ok": False, "error": "登录已过期（401），需重新登录此账号"}
        else:
            return {"ok": False, "error": f"额度接口返回 HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": False, "error": f"网络查询失败: {exc}"}

    rl = raw.get("rate_limit") or {}
    cred = raw.get("credits") or {}
    plan_raw = str(raw.get("plan_type") or "").strip()
    if plan_raw:
        profile.plan = f"ChatGPT {plan_raw.capitalize()}"
    if raw.get("email") and not profile.email:
        profile.email = str(raw["email"])

    quota = {
        "ok": True,
        "fetched_at": datetime.datetime.now().strftime("%H:%M:%S"),
        "plan_type": plan_raw or profile.plan,
        "email": raw.get("email") or profile.email,
        "allowed": bool(rl.get("allowed", True)),
        "limit_reached": bool(rl.get("limit_reached", False)),
        "primary": _parse_window_quota(rl.get("primary_window")),
        "secondary": _parse_window_quota(rl.get("secondary_window")),
        "credits_balance": str(cred.get("balance", "0")),
        "has_credits": bool(cred.get("has_credits", False)),
        "unlimited": bool(cred.get("unlimited", False)),
        "token_refreshed": refreshed,
        "error": "",
    }
    profile.last_quota = quota
    return quota


def fetch_all_official_quotas(
    profiles: list[Profile],
    accounts_dir: Path = ACCOUNTS_DIR,
    codex_dir: Path = CODEX_DIR,
) -> dict[str, dict[str, Any]]:
    """并发查询全部官方账号的实时额度（总耗时约 1 秒）。"""
    officials = [p for p in profiles if p.mode == "official"]
    results: dict[str, dict[str, Any]] = {}
    if not officials:
        return results

    with ThreadPoolExecutor(max_workers=min(6, len(officials))) as pool:
        future_map = {
            pool.submit(fetch_official_quota, p, accounts_dir, codex_dir): p for p in officials
        }
        for fut in as_completed(future_map):
            p = future_map[fut]
            try:
                q = fut.result()
            except Exception as exc:
                q = {"ok": False, "error": str(exc)}
            p.last_quota = q
            results[p.id] = q
    return results


# ==================== Codex++ 官方账号导入 ====================

def import_official_accounts_from_codexpp(
    profiles: list[Profile],
    gateway_path: Path = CODEXPP_GATEWAY_PATH,
    accounts_dir: Path = ACCOUNTS_DIR,
) -> tuple[list[Profile], dict[str, Any]]:
    """只读解析 Codex++ 的 gateway.json，仅迁移其中的官方 ChatGPT 账号，跳过中转站。"""
    if not gateway_path.exists():
        return profiles, {"ok": False, "imported": 0, "updated": 0, "message": f"未找到 Codex++ 配置文件: {gateway_path}"}

    gw = json.loads(gateway_path.read_text(encoding="utf-8"))
    accounts_dir.mkdir(parents=True, exist_ok=True)

    by_account_id = {p.account_id: p for p in profiles if p.mode == "official" and p.account_id}
    by_id = {p.id: p for p in profiles}

    imported = 0
    updated = 0
    found_names: list[str] = []

    for entry in gw.get("providers", []):
        if not isinstance(entry, dict):
            continue
        src = str(entry.get("source", ""))
        relay = entry.get("relay")
        if not isinstance(relay, dict):
            continue

        is_official = relay.get("relayMode") == "official" or src.startswith("login:chatgpt")
        if not is_official:
            continue

        auth_raw = relay.get("authContents", "")
        if not auth_raw:
            continue
        try:
            auth_obj = json.loads(auth_raw)
        except Exception:
            continue
        if auth_obj.get("auth_mode") == "apikey":
            continue

        acc_id = _extract_account_id_from_auth(auth_obj)
        raw_id = str(relay.get("id") or f"chatgpt_{imported + updated + 1}").strip()
        raw_name = str(relay.get("name") or raw_id).strip()
        plan, email = _parse_official_name(raw_name)
        display_name = email or raw_name

        existing = (by_account_id.get(acc_id) if acc_id else None) or by_id.get(raw_id)
        if existing and existing.mode == "official":
            auth_fname = existing.auth_file or f"{_safe_filename(existing.id)}.auth.json"
            (accounts_dir / auth_fname).write_text(
                json.dumps(auth_obj, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            existing.auth_file = auth_fname
            existing.account_id = acc_id or existing.account_id
            existing.email = email or existing.email
            existing.plan = plan or existing.plan
            if not existing.enabled_models:
                existing.enabled_models = list(DEFAULT_ENABLED_MODELS)
            updated += 1
            found_names.append(existing.name)
        else:
            pid = raw_id if raw_id not in by_id else f"{raw_id}_{int(time.time()) % 1000}"
            auth_fname = f"{_safe_filename(pid)}.auth.json"
            (accounts_dir / auth_fname).write_text(
                json.dumps(auth_obj, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            new_p = Profile(
                id=pid,
                name=display_name,
                mode="official",
                base_url="",
                api_key="",
                model="gpt-6.3-astra",
                enabled_models=list(DEFAULT_ENABLED_MODELS),
                reasoning_effort="high",
                service_tier="fast",
                supports_websockets=True,
                notes=f"从 Codex++ 导入的官方账号（{plan}）",
                email=email,
                plan=plan,
                account_id=acc_id,
                auth_file=auth_fname,
            )
            profiles.append(new_p)
            if acc_id:
                by_account_id[acc_id] = new_p
            by_id[pid] = new_p
            imported += 1
            found_names.append(display_name)

    officials = [p for p in profiles if p.mode == "official"]
    relays = [p for p in profiles if p.mode != "official"]
    ordered = officials + relays

    return ordered, {
        "ok": True,
        "imported": imported,
        "updated": updated,
        "total_official": len(officials),
        "names": found_names,
        "message": f"同步完成：新增 {imported} 个、更新 {updated} 个官方账号（已跳过中转配置）。",
    }


def default_profiles() -> list[Profile]:
    """
    新用户首次启动的干净默认档案（不含任何私人密钥或固定域名）：
    - 若本机 ~/.codex/auth.json 当前已登录官方 ChatGPT 账号，则自动收编为首个官方账号；
    - 附带一个空白中转站示例模板方便上手配置。
    """
    profiles: list[Profile] = []

    live_auth = CODEX_DIR / "auth.json"
    if live_auth.exists():
        try:
            auth_obj = json.loads(live_auth.read_text(encoding="utf-8"))
            if isinstance(auth_obj, dict) and auth_obj.get("auth_mode") != "apikey" and (auth_obj.get("tokens") or {}).get("access_token"):
                profiles, _, _ = register_official_auth_dict(profiles, auth_obj)
        except Exception:
            pass

    profiles.append(
        Profile(
            id="relay_demo",
            name="示例高速中转",
            mode="openai_compat",
            base_url="https://your-relay.example.com/v1",
            api_key="",
            model="gpt-6.3-astra",
            enabled_models=list(DEFAULT_ENABLED_MODELS),
            reasoning_effort="high",
            service_tier="fast",
            supports_websockets=True,
            notes="填入中转站 Base URL 与 API Key 后即可一键切换或测速",
        )
    )
    return profiles


def load_profiles(profiles_path: Path = PROFILES_PATH) -> list[Profile]:
    if not profiles_path.exists():
        profiles = default_profiles()
        save_profiles(profiles, profiles_path)
        return profiles

    raw = json.loads(profiles_path.read_text(encoding="utf-8"))
    items = raw.get("profiles", raw) if isinstance(raw, dict) else raw
    valid_keys = set(Profile.__dataclass_fields__.keys())
    result: list[Profile] = []
    for item in items:
        filtered = {k: v for k, v in item.items() if k in valid_keys}
        p = Profile(**filtered)
        if not p.enabled_models:
            p.enabled_models = _dedupe_models([p.model or "gpt-6.3-astra"] + DEFAULT_ENABLED_MODELS)
        result.append(p)
    return result


def save_profiles(profiles: list[Profile], profiles_path: Path = PROFILES_PATH) -> None:
    profiles_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 3,
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "profiles": [asdict(p) for p in profiles],
    }
    tmp_path = profiles_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(profiles_path)


# ==================== TOML 无损修改与状态检查 ====================

def _toml_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _split_toml_sections(text: str) -> tuple[list[str], list[tuple[str, str, list[str]]]]:
    lines = text.splitlines()
    top_lines: list[str] = []
    sections: list[tuple[str, str, list[str]]] = []

    current_header: str | None = None
    current_name = ""
    current_body: list[str] = []
    header_re = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")

    for line in lines:
        m = header_re.match(line)
        if m:
            if current_header is not None:
                sections.append((current_header, current_name, current_body))
            current_header = line
            current_name = m.group(1).strip()
            current_body = []
        else:
            if current_header is None:
                top_lines.append(line)
            else:
                current_body.append(line)

    if current_header is not None:
        sections.append((current_header, current_name, current_body))
    return top_lines, sections


def _set_or_remove_kv(lines: list[str], key: str, value_literal: str | None) -> list[str]:
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
    out: list[str] = []
    replaced = False

    for line in lines:
        if key_re.match(line):
            if value_literal is not None and not replaced:
                out.append(f"{key} = {value_literal}")
                replaced = True
            continue
        out.append(line)

    if value_literal is not None and not replaced:
        insert_idx = len(out)
        while insert_idx > 0 and out[insert_idx - 1].strip() == "":
            insert_idx -= 1
        out.insert(insert_idx, f"{key} = {value_literal}")
    return out


def _backup_file(src: Path, tag: str, backup_dir: Path = BACKUP_DIR, keep_last: int = 25) -> Path | None:
    if not src.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = backup_dir / f"{src.name}.{ts}.{tag}.bak"
    shutil.copy2(src, dst)

    same_kind = sorted(
        backup_dir.glob(f"{src.name}.*.bak"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in same_kind[keep_last:]:
        try:
            old.unlink()
        except OSError:
            pass
    return dst


def sync_live_official_token_back(
    profiles: list[Profile],
    codex_dir: Path = CODEX_DIR,
    accounts_dir: Path = ACCOUNTS_DIR,
) -> tuple[bool, str]:
    auth_path = codex_dir / "auth.json"
    if not auth_path.exists():
        return False, ""
    try:
        cur = json.loads(auth_path.read_text(encoding="utf-8"))
    except Exception:
        return False, ""
    if cur.get("auth_mode") == "apikey" or not cur.get("tokens"):
        return False, ""

    shutil.copy2(auth_path, codex_dir / "auth.json.official.bak")
    acc_id = _extract_account_id_from_auth(cur)
    if acc_id:
        accounts_dir.mkdir(parents=True, exist_ok=True)
        for p in profiles:
            if p.mode == "official" and p.account_id == acc_id and p.auth_file:
                (accounts_dir / p.auth_file).write_text(
                    json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                return True, f"已自动同步最新官方 Token 回账号库（{p.name}）"
    return True, "已自动更新本地官方登录态备份 auth.json.official.bak"


def inspect_current_state(
    profiles: list[Profile] | None = None,
    codex_dir: Path = CODEX_DIR,
) -> dict[str, Any]:
    cfg_path = codex_dir / "config.toml"
    auth_path = codex_dir / "auth.json"
    bak_path = codex_dir / "auth.json.official.bak"

    state: dict[str, Any] = {
        "config_exists": cfg_path.exists(),
        "auth_exists": auth_path.exists(),
        "official_backup_exists": bak_path.exists(),
        "model": "",
        "model_catalog_json": "",
        "catalog_models_count": 0,
        "model_provider": "openai",
        "openai_base_url": "",
        "service_tier": "",
        "reasoning_effort": "",
        "fast_mode": False,
        "supports_websockets": True,
        "wire_api": "responses",
        "auth_mode": "unknown",
        "current_account_id": "",
        "active_profile_id": "",
        "active_label": "未识别",
        "effective_base_url": "官方直连 (OpenAI)",
        "proxy_active": False,
        "proxy_health": {},
        "warnings": [],
    }

    if cfg_path.exists():
        try:
            cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            state["model"] = cfg.get("model", "")
            cat_path = str(cfg.get("model_catalog_json") or "")
            state["model_catalog_json"] = cat_path
            if cat_path and Path(cat_path).exists():
                try:
                    cat_data = json.loads(Path(cat_path).read_text(encoding="utf-8"))
                    state["catalog_models_count"] = len(cat_data.get("models", []))
                except Exception:
                    pass
            provider = cfg.get("model_provider", "openai") or "openai"
            state["model_provider"] = provider
            state["openai_base_url"] = cfg.get("openai_base_url", "")
            state["service_tier"] = cfg.get("service_tier", "")
            state["reasoning_effort"] = cfg.get("model_reasoning_effort", "")
            state["fast_mode"] = bool(cfg.get("features", {}).get("fast_mode", False))

            if provider == "openai":
                state["supports_websockets"] = True
                state["wire_api"] = "responses (原生)"
                state["effective_base_url"] = (
                    state["openai_base_url"] if state["openai_base_url"] else "官方直连 (ChatGPT)"
                )
            else:
                pinfo = cfg.get("model_providers", {}).get(provider, {})
                state["effective_base_url"] = pinfo.get("base_url", "(未配置)")
                state["supports_websockets"] = bool(pinfo.get("supports_websockets", False))
                state["wire_api"] = pinfo.get("wire_api", "(未配置)")
        except Exception as exc:
            state["warnings"].append(f"config.toml 解析异常: {exc}")

    current_api_key = ""
    if auth_path.exists():
        try:
            auth = json.loads(auth_path.read_text(encoding="utf-8"))
            state["auth_mode"] = auth.get("auth_mode", "unknown")
            state["current_account_id"] = _extract_account_id_from_auth(auth)
            current_api_key = str(auth.get("OPENAI_API_KEY") or "").strip()
        except Exception as exc:
            state["warnings"].append(f"auth.json 解析异常: {exc}")

    # 检测是否启用了本地 Priority 加速转发
    proxy_prefix = f"http://{DEFAULT_PROXY_HOST}:{DEFAULT_PROXY_PORT}"
    pstate = load_proxy_state(DATA_DIR)
    resolved_compare_url = state["effective_base_url"]
    if str(state["effective_base_url"]).startswith(proxy_prefix):
        state["proxy_active"] = True
        health = get_proxy_health(DEFAULT_PROXY_PORT)
        state["proxy_health"] = health
        upstream_url = str(pstate.get("upstream_base_url") or health.get("upstream") or "")
        if upstream_url:
            resolved_compare_url = upstream_url
            state["effective_base_url"] = f"{upstream_url} (本地强制 Priority 转发)"
        if not health.get("running"):
            state["warnings"].append("本地 Priority 转发服务未运行（可能是重启了电脑），请点击右侧「启动转发」或重新应用当前配置。")

    if profiles:
        # 1. 官方账号精确按 account_id 匹配
        if (
            state["model_provider"] == "openai"
            and not state["openai_base_url"]
            and state["auth_mode"] != "apikey"
        ):
            for p in profiles:
                if p.mode == "official" and p.account_id and state["current_account_id"] == p.account_id:
                    state["active_profile_id"] = p.id
                    state["active_label"] = p.name
                    break

        # 2. 原生兼容中转站按 (URL + API Key + 转发状态 + catalog ID) 评分精准匹配，解决同站多 Key 误判
        elif state["model_provider"] == "openai" and state["auth_mode"] == "apikey":
            best_p: Profile | None = None
            best_score = -1
            cat_stem = Path(state["model_catalog_json"]).name if state["model_catalog_json"] else ""
            for p in profiles:
                if p.mode != "openai_compat":
                    continue
                if resolved_compare_url.rstrip("/") != p.base_url.strip().rstrip("/"):
                    continue
                score = 1
                if current_api_key and p.api_key.strip() == current_api_key:
                    score += 10
                if bool(p.force_priority_proxy) == bool(state["proxy_active"]):
                    score += 3
                if cat_stem and cat_stem == f"{_safe_filename(p.id)}.models.json":
                    score += 2
                if score > best_score:
                    best_score = score
                    best_p = p
            if best_p is not None:
                state["active_profile_id"] = best_p.id
                state["active_label"] = best_p.name

        # 3. 独立自定义 Provider 按 provider ID 匹配
        else:
            for p in profiles:
                if p.mode == "custom_provider" and state["model_provider"] == p.normalized_provider_id():
                    state["active_profile_id"] = p.id
                    state["active_label"] = p.name
                    break

    if not state["config_exists"] and not state["auth_exists"]:
        state["active_label"] = "尚未初始化 Codex 配置"
        state["effective_base_url"] = "请选择或添加一个账号 / 中转站后点击一键切换"
        state["auth_mode"] = "未登录"
        return state

    if state["active_label"] == "未识别":
        if state["model_provider"] == "openai" and not state["openai_base_url"]:
            state["active_label"] = "官方账号"
        else:
            state["active_label"] = state["effective_base_url"]

    if state["model_provider"] == "openai" and state["openai_base_url"] and state["auth_mode"] != "apikey":
        state["warnings"].append(
            f"状态漂移：config.toml 指向中转站 ({state['openai_base_url']})，但 auth.json 是 {state['auth_mode']} 官方登录态，请点击左侧目标一键同步。"
        )
    if state["model_provider"] == "openai" and not state["openai_base_url"] and state["auth_mode"] == "apikey":
        state["warnings"].append(
            "状态提示：当前未设置中转地址，但 auth.json 为 apikey 模式，请点击左侧官方账号切换。"
        )
    if state["model_provider"] != "openai" and not state["supports_websockets"]:
        state["warnings"].append("当前自定义 Provider 未开启 WebSocket 长连接，操控电脑或多步任务会卡顿。")
    if state["service_tier"] not in ("fast", "priority"):
        state["warnings"].append(f"当前速度通道为 {state['service_tier'] or '默认'}，切换为 fast 可提速约 80%。")

    return state


def apply_profile(
    profile: Profile,
    all_profiles: list[Profile] | None = None,
    codex_dir: Path = CODEX_DIR,
    accounts_dir: Path = ACCOUNTS_DIR,
    catalogs_dir: Path = CATALOGS_DIR,
) -> dict[str, Any]:
    """将指定官方账号或中转站原子化应用到 config.toml 与 auth.json（完整保留 MCP 与项目配置）。"""
    cfg_path = codex_dir / "config.toml"
    auth_path = codex_dir / "auth.json"
    official_bak = codex_dir / "auth.json.official.bak"

    if profile.mode not in VALID_MODES:
        raise ValueError(f"不支持的切换模式: {profile.mode}")
    if profile.mode in ("openai_compat", "custom_provider"):
        if not profile.base_url.strip().startswith(("http://", "https://")):
            raise ValueError("中转站 Base URL 必须以 http:// 或 https:// 开头")
        if not profile.api_key.strip():
            raise ValueError("中转站 API Key 不能为空")

    logs: list[str] = []

    cfg_bak = _backup_file(cfg_path, f"before_{_safe_filename(profile.id)}")
    if cfg_bak:
        logs.append(f"已备份原配置 -> backups/{cfg_bak.name}")
    _backup_file(auth_path, f"before_{_safe_filename(profile.id)}")

    synced, sync_msg = sync_live_official_token_back(all_profiles or [], codex_dir, accounts_dir)
    if synced and sync_msg:
        logs.append(sync_msg)

    raw_text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    top_lines, sections = _split_toml_sections(raw_text)

    effort = profile.reasoning_effort if profile.reasoning_effort in VALID_EFFORTS else "high"
    tier = profile.service_tier if profile.service_tier in VALID_TIERS else "fast"
    model = profile.model.strip() or "gpt-6.3-astra"

    # 生成多选模型目录文件（若用户勾选了模型列表）
    catalog_path = build_model_catalog_file(profile, codex_dir=codex_dir, catalogs_dir=catalogs_dir)

    top_lines = _set_or_remove_kv(top_lines, "model", _toml_quote(model))
    top_lines = _set_or_remove_kv(top_lines, "model_reasoning_effort", _toml_quote(effort))
    top_lines = _set_or_remove_kv(top_lines, "service_tier", _toml_quote(tier))
    if catalog_path:
        top_lines = _set_or_remove_kv(top_lines, "model_catalog_json", _toml_quote(str(catalog_path)))
        logs.append(f"已生成多模型目录 ({len(profile.enabled_models)} 个模型) -> {catalog_path.name}")
    else:
        top_lines = _set_or_remove_kv(top_lines, "model_catalog_json", None)

    # 判断是否启用本地 Priority 透明加速转发
    use_local_proxy = (
        profile.mode in ("openai_compat", "custom_provider")
        and bool(profile.force_priority_proxy)
        and tier != "default"
    )
    wire_target_url = profile.base_url.strip().rstrip("/")
    if use_local_proxy:
        force_wire_tier = "priority" if tier == "fast" else tier
        ok_p, msg_p = ensure_proxy_daemon(
            upstream_base_url=wire_target_url,
            force_service_tier=force_wire_tier,
            data_dir=DATA_DIR,
            port=DEFAULT_PROXY_PORT,
        )
        if not ok_p:
            raise RuntimeError(f"启动本地加速转发失败：{msg_p}")
        wire_target_url = f"http://{DEFAULT_PROXY_HOST}:{DEFAULT_PROXY_PORT}/v1"
        logs.append(f"已启用本地 WebSocket/HTTP 透明转发（强制注入 service_tier={force_wire_tier}）")
    else:
        stop_proxy_daemon(DATA_DIR, DEFAULT_PROXY_PORT)

    if profile.mode == "official":
        top_lines = _set_or_remove_kv(top_lines, "model_provider", _toml_quote("openai"))
        top_lines = _set_or_remove_kv(top_lines, "openai_base_url", None)
        sections = [s for s in sections if not s[1].startswith("model_providers.")]
    elif profile.mode == "openai_compat":
        top_lines = _set_or_remove_kv(top_lines, "model_provider", _toml_quote("openai"))
        top_lines = _set_or_remove_kv(
            top_lines, "openai_base_url", _toml_quote(wire_target_url)
        )
        sections = [s for s in sections if not s[1].startswith("model_providers.")]
    elif profile.mode == "custom_provider":
        pid = profile.normalized_provider_id()
        top_lines = _set_or_remove_kv(top_lines, "model_provider", _toml_quote(pid))
        top_lines = _set_or_remove_kv(top_lines, "openai_base_url", None)
        sections = [s for s in sections if s[1] != f"model_providers.{pid}"]

    features_found = False
    new_sections: list[tuple[str, str, list[str]]] = []
    for header, name, body in sections:
        if name == "features":
            features_found = True
            body = _set_or_remove_kv(body, "fast_mode", "true")
            body = _set_or_remove_kv(body, "responses_websockets", None)
            body = _set_or_remove_kv(body, "responses_websockets_v2", None)
        new_sections.append((header, name, body))
    sections = new_sections

    if not features_found:
        sections.insert(0, ("[features]", "features", ["fast_mode = true", ""]))

    if profile.mode == "custom_provider":
        pid = profile.normalized_provider_id()
        ws_lit = "true" if profile.supports_websockets else "false"
        prov_body = [
            f"name = {_toml_quote(profile.name)}",
            f"base_url = {_toml_quote(wire_target_url)}",
            f"experimental_bearer_token = {_toml_quote(profile.api_key.strip())}",
            'wire_api = "responses"',
            "requires_openai_auth = false",
            f"supports_websockets = {ws_lit}",
            "",
        ]
        insert_pos = 1 if sections and sections[0][1] == "features" else 0
        sections.insert(insert_pos, (f"[model_providers.{pid}]", f"model_providers.{pid}", prov_body))

    assembled: list[str] = []
    while top_lines and top_lines[-1].strip() == "":
        top_lines.pop()
    assembled.extend(top_lines)
    if top_lines and sections:
        assembled.append("")

    for idx, (header, _, body) in enumerate(sections):
        assembled.append(header)
        assembled.extend(body)
        if idx < len(sections) - 1 and (not body or body[-1].strip() != ""):
            assembled.append("")

    final_toml = "\n".join(assembled).rstrip() + "\n"
    parsed_check = tomllib.loads(final_toml)
    if parsed_check.get("service_tier") != tier:
        raise RuntimeError("校验失败：service_tier 未正确写入顶层")

    codex_dir.mkdir(parents=True, exist_ok=True)
    tmp_cfg = cfg_path.with_suffix(".toml.tmp")
    tmp_cfg.write_text(final_toml, encoding="utf-8")
    tmp_cfg.replace(cfg_path)
    logs.append("已更新 config.toml 并通过 tomllib 校验（MCP 与项目配置原样保留）")

    if profile.mode == "official":
        target_auth = (accounts_dir / profile.auth_file) if profile.auth_file else None
        if target_auth and target_auth.exists():
            shutil.copy2(target_auth, auth_path)
            logs.append(f"已写入官方账号凭据：{profile.name}")
        elif official_bak.exists():
            shutil.copy2(official_bak, auth_path)
            logs.append("已从 auth.json.official.bak 恢复官方账号凭据")
        else:
            raise FileNotFoundError(f"未找到账号「{profile.name}」的凭据文件，请先点击「同步 Codex++」。")
    elif profile.mode == "openai_compat":
        auth_payload = {
            "auth_mode": "apikey",
            "OPENAI_API_KEY": profile.api_key.strip(),
        }
        tmp_auth = auth_path.with_suffix(".json.tmp")
        tmp_auth.write_text(json.dumps(auth_payload, indent=2), encoding="utf-8")
        tmp_auth.replace(auth_path)
        logs.append("已切换 auth.json 为 apikey 模式（无缝兼容旧 openai 会话 + 原生 WebSocket）")
    else:
        logs.append("独立 Provider 模式：使用 experimental_bearer_token，未改动 auth.json")

    return {"ok": True, "profile_id": profile.id, "mode": profile.mode, "logs": logs}


def probe_relay(
    base_url: str,
    api_key: str,
    model: str = "gpt-6.3-astra",
    test_stream_speed: bool = True,
    on_progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """对中转站进行连通性、WebSocket 101 长连接、priority 透传与真实流式速率体检。"""
    def emit(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    base = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError("无效的 Base URL")

    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
        "User-Agent": "codex-cli/0.180.0",
    }

    result: dict[str, Any] = {
        "tested_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "models_ok": False,
        "models_latency_ms": None,
        "models_count": 0,
        "models_list": [],
        "cf_ray": "",
        "websocket_ok": False,
        "websocket_ms": None,
        "websocket_status": "",
        "priority_supported": None,
        "ttft_s": None,
        "stream_tps": None,
        "error": "",
    }

    emit("1/3 正在检测接口连通性与边缘节点...")
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(f"{base}/models", headers=headers)
        with urllib.request.urlopen(req, timeout=12) as resp:
            result["models_latency_ms"] = round((time.perf_counter() - t0) * 1000)
            result["cf_ray"] = resp.headers.get("CF-RAY", "")
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            ids = [str(m.get("id", "")).strip() for m in body.get("data", []) if isinstance(m, dict) and m.get("id")]
            result["models_list"] = _dedupe_models(ids)
            result["models_count"] = len(result["models_list"])
            result["models_ok"] = True
    except Exception as exc:
        result["error"] = f"/models 检测失败: {exc}"

    emit("2/3 正在检测 WebSocket 长连接握手 (101)...")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ws_path = (parsed.path.rstrip("/") or "") + "/responses"
    t_ws = time.perf_counter()
    try:
        # 自动尊重系统 HTTP 代理（如 127.0.0.1:2080），避免直连 Cloudflare TLS 握手偶发超时
        proxies = urllib.request.getproxies()
        proxy_raw = proxies.get(parsed.scheme) or proxies.get("https") or proxies.get("http")
        raw_sock = None
        if proxy_raw and parsed.scheme == "https" and host not in ("127.0.0.1", "localhost", "::1"):
            if "://" not in proxy_raw:
                proxy_raw = "http://" + proxy_raw
            pp = urllib.parse.urlparse(proxy_raw)
            if pp.scheme in ("http", "https") and pp.hostname:
                try:
                    ps = socket.create_connection((pp.hostname, pp.port or 8080), timeout=10)
                    ps.settimeout(10)
                    ps.sendall(
                        f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\nProxy-Connection: Keep-Alive\r\n\r\n".encode("ascii")
                    )
                    phead = b""
                    while b"\r\n\r\n" not in phead:
                        ch = ps.recv(1024)
                        if not ch:
                            break
                        phead += ch
                    if b" 200 " in phead.split(b"\r\n", 1)[0]:
                        raw_sock = ps
                    else:
                        ps.close()
                except Exception:
                    raw_sock = None

        if raw_sock is None:
            raw_sock = socket.create_connection((host, port), timeout=10)

        try:
            if parsed.scheme == "https":
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            else:
                sock = raw_sock
            sock.settimeout(10)
            ws_req = (
                f"GET {ws_path} HTTP/1.1\r\n"
                f"Host: {parsed.netloc}\r\n"
                f"Authorization: Bearer {api_key.strip()}\r\n"
                "User-Agent: codex-cli/0.180.0\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "OpenAI-Beta: responses_websockets=2026-02-06\r\n\r\n"
            )
            sock.sendall(ws_req.encode("utf-8"))
            resp_head = sock.recv(1024).decode("utf-8", errors="replace")
            first_line = resp_head.splitlines()[0].strip() if resp_head else "EMPTY"
            result["websocket_ms"] = round((time.perf_counter() - t_ws) * 1000)
            result["websocket_status"] = first_line
            result["websocket_ok"] = " 101 " in first_line
            sock.close()
        except Exception:
            raw_sock.close()
            raise
    except Exception as exc:
        result["websocket_status"] = f"失败: {exc}"

    if test_stream_speed:
        emit(f"3/3 正在实测 {model} 的 priority 通道与输出速度...")
        payload = {
            "model": model.strip() or "gpt-6.3-astra",
            "input": "Count from 1 to 25 separated by spaces. Output numbers only.",
            "reasoning": {"effort": "low"},
            "service_tier": "priority",
            "stream": True,
        }
        req_s = urllib.request.Request(
            f"{base}/responses",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
        )
        ts0 = time.perf_counter()
        t_first_delta: float | None = None
        returned_tier: str | None = None
        usage: dict[str, Any] | None = None
        try:
            with urllib.request.urlopen(req_s, timeout=30) as resp:
                for raw_line in resp:
                    now = time.perf_counter()
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    try:
                        ev = json.loads(line[6:])
                    except Exception:
                        continue
                    if "delta" in ev.get("type", "") and t_first_delta is None:
                        t_first_delta = now - ts0
                    r = ev.get("response")
                    if isinstance(r, dict):
                        if r.get("service_tier"):
                            returned_tier = r.get("service_tier")
                        if r.get("usage"):
                            usage = r.get("usage")
            total_s = time.perf_counter() - ts0
            result["ttft_s"] = round(t_first_delta if t_first_delta is not None else total_s, 2)
            result["priority_supported"] = returned_tier == "priority"
            out_tok = (usage or {}).get("output_tokens", 0)
            reas_tok = (usage or {}).get("output_tokens_details", {}).get("reasoning_tokens", 0)
            vis_tok = max(out_tok - reas_tok, out_tok)
            gen_s = (total_s - t_first_delta) if (t_first_delta and total_s > t_first_delta) else total_s
            if vis_tok > 0 and gen_s > 0:
                result["stream_tps"] = round(vis_tok / gen_s, 1)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:180]
            result["error"] = f"流式测速 HTTP {exc.code}: {err_body}"
        except Exception as exc:
            result["error"] = f"流式测速异常: {exc}"

    return result


def find_codex_executable() -> str | None:
    """
    自动查找本机最新的 OpenAI Codex CLI 可执行文件路径：
    1. 优先通过普通权限 Get-AppxPackage 定位 Microsoft Store 商店版 Codex 桌面端内置 codex.exe；
    2. 其次查找系统 PATH 中的 codex（如 npm 全局安装版）。
    """
    try:
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-AppxPackage OpenAI.Codex | Select-Object -First 1).InstallLocation",
            ],
            text=True,
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        if out:
            candidate = Path(out) / "app" / "resources" / "codex.exe"
            if candidate.exists():
                return str(candidate)
    except Exception:
        pass

    which_hit = shutil.which("codex")
    if which_hit:
        return which_hit

    store_hits = sorted(
        glob.glob(r"C:\Program Files\WindowsApps\OpenAI.Codex_*\app\resources\codex.exe"),
        reverse=True,
    )
    for hit in store_hits:
        if Path(hit).exists():
            return hit
    return None


def _extract_email_from_jwt(auth_obj: dict[str, Any]) -> str:
    """尝试从 id_token JWT payload 中本地解析邮箱（无需联网）。"""
    id_tok = (auth_obj.get("tokens") or {}).get("id_token")
    if not isinstance(id_tok, str) or id_tok.count(".") < 2:
        return ""
    try:
        payload_b64 = id_tok.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8", errors="replace"))
        if payload.get("email"):
            return str(payload["email"])
        prof = payload.get("https://api.openai.com/profile") or {}
        if isinstance(prof, dict) and prof.get("email"):
            return str(prof["email"])
    except Exception:
        pass
    return ""


def register_official_auth_dict(
    profiles: list[Profile],
    auth_obj: dict[str, Any],
    custom_name: str = "",
    accounts_dir: Path = ACCOUNTS_DIR,
    codex_dir: Path = CODEX_DIR,
) -> tuple[list[Profile], Profile, str]:
    """
    将一个合法的 ChatGPT OAuth auth.json 字典注册/更新到官方账号列表并自动拉取实时额度。
    返回 (更新后的 profiles, 目标 Profile, 提示消息)。
    """
    if not isinstance(auth_obj, dict):
        raise ValueError("凭据格式错误：需要 JSON 对象")
    if auth_obj.get("auth_mode") == "apikey":
        raise ValueError("这是 API Key 凭据，请在「中转站」分类添加")
    tokens = auth_obj.get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        raise ValueError("无效的官方 auth.json：缺少 tokens.access_token")

    acc_id = _extract_account_id_from_auth(auth_obj)
    email = _extract_email_from_jwt(auth_obj)
    accounts_dir.mkdir(parents=True, exist_ok=True)

    # 按 account_id 去重
    existing = next((p for p in profiles if p.mode == "official" and acc_id and p.account_id == acc_id), None)
    if existing:
        auth_fname = existing.auth_file or f"{_safe_filename(existing.id)}.auth.json"
        (accounts_dir / auth_fname).write_text(json.dumps(auth_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        existing.auth_file = auth_fname
        if custom_name.strip():
            existing.name = custom_name.strip()
        elif email and not existing.email:
            existing.email = email
        fetch_official_quota(existing, accounts_dir, codex_dir)
        return profiles, existing, f"已更新官方账号：{existing.name}"

    existing_ids = {p.id for p in profiles}
    idx = sum(1 for p in profiles if p.mode == "official") + 1
    pid = f"chatgpt-{idx}"
    while pid in existing_ids:
        idx += 1
        pid = f"chatgpt-{idx}"

    auth_fname = f"{_safe_filename(pid)}.auth.json"
    (accounts_dir / auth_fname).write_text(json.dumps(auth_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    new_p = Profile(
        id=pid,
        name=custom_name.strip() or email or pid,
        mode="official",
        model="gpt-6.3-astra",
        enabled_models=list(DEFAULT_ENABLED_MODELS),
        reasoning_effort="high",
        service_tier="fast",
        supports_websockets=True,
        email=email,
        plan="ChatGPT Plus",
        account_id=acc_id,
        auth_file=auth_fname,
    )
    q = fetch_official_quota(new_p, accounts_dir, codex_dir)
    if q.get("ok"):
        if not custom_name.strip() and q.get("email"):
            new_p.name = str(q["email"])
            new_p.email = str(q["email"])

    officials = [p for p in profiles if p.mode == "official"] + [new_p]
    relays = [p for p in profiles if p.mode != "official"]
    return officials + relays, new_p, f"已添加官方账号：{new_p.name}"


# ==================== 本地 Priority 透明转发守护进程管理 ====================

def get_proxy_health(port: int = DEFAULT_PROXY_PORT) -> dict[str, Any]:
    """查询本机透明加速转发服务的实时运行状态与改写计数。"""
    url = f"http://{DEFAULT_PROXY_HOST}:{port}/__switcher_health"
    try:
        # 使用无代理 opener 直连本机回环，防止被系统代理劫持 127.0.0.1
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=0.6) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            data["running"] = bool(data.get("ok"))
            return data
    except Exception:
        return {"running": False, "rewritten_count": 0, "ws_sessions": 0, "http_requests": 0}


def ensure_proxy_daemon(
    upstream_base_url: str,
    force_service_tier: str = "priority",
    data_dir: Path = DATA_DIR,
    port: int = DEFAULT_PROXY_PORT,
) -> tuple[bool, str]:
    """写入最新上游配置并确保独立无窗口后台转发守护进程处于运行状态。"""
    save_proxy_state(
        data_dir,
        {
            "enabled": True,
            "port": port,
            "upstream_base_url": upstream_base_url.strip().rstrip("/"),
            "force_service_tier": force_service_tier,
        },
    )

    health = get_proxy_health(port)
    if health.get("running"):
        return True, f"本地转发已在运行（PID {health.get('pid')}），已热切换上游配置。"

    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--proxy-daemon", str(data_dir), str(port)]
    else:
        py_exe = shutil.which("pythonw") or sys.executable
        cmd = [py_exe, str(APP_DIR / "local_proxy.py"), str(data_dir), str(port)]

    creation_flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creation_flags,
        )
    except Exception as exc:
        return False, str(exc)

    for _ in range(30):
        time.sleep(0.1)
        h = get_proxy_health(port)
        if h.get("running"):
            return True, f"已启动本地 Priority 加速转发（127.0.0.1:{port}，PID {h.get('pid')}）"

    return False, f"等待 127.0.0.1:{port} 就绪超时"


def stop_proxy_daemon(data_dir: Path = DATA_DIR, port: int = DEFAULT_PROXY_PORT) -> tuple[bool, str]:
    """优雅关闭闲置的本地转发守护进程。"""
    st = load_proxy_state(data_dir)
    st["enabled"] = False
    save_proxy_state(data_dir, st)

    if not get_proxy_health(port).get("running"):
        return True, "本地转发未运行"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://{DEFAULT_PROXY_HOST}:{port}/__switcher_shutdown",
            data=b"{}",
            method="POST",
        )
        with opener.open(req, timeout=1.0):
            pass
        return True, "已停止本地转发服务"
    except Exception as exc:
        return False, str(exc)


def auto_heal_proxy_if_needed(codex_dir: Path = CODEX_DIR, data_dir: Path = DATA_DIR) -> None:
    """软件启动时若检测到 config.toml 正指向本地转发端口但服务未运行（如重启电脑后），自动拉起。"""
    pstate = load_proxy_state(data_dir)
    if not pstate.get("enabled") or not pstate.get("upstream_base_url"):
        return
    port = int(pstate.get("port") or DEFAULT_PROXY_PORT)
    cfg_path = codex_dir / "config.toml"
    if not cfg_path.exists():
        return
    try:
        txt = cfg_path.read_text(encoding="utf-8", errors="ignore")
        if f"{DEFAULT_PROXY_HOST}:{port}" in txt and not get_proxy_health(port).get("running"):
            ensure_proxy_daemon(
                upstream_base_url=str(pstate["upstream_base_url"]),
                force_service_tier=str(pstate.get("force_service_tier") or "priority"),
                data_dir=data_dir,
                port=port,
            )
    except Exception:
        pass


# ==================== 自动检测更新与安装包下载（零 API 限流） ====================

def _parse_semver(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(ver or ""))
    return tuple(int(x) for x in nums[:4]) if nums else (0,)


def check_for_updates(
    current_version: str = APP_VERSION,
    repo: str = GITHUB_REPO,
    timeout: int = 12,
) -> dict[str, Any]:
    """
    通过 GitHub 公开 releases/latest 302 重定向检测最新版本，
    完全规避匿名 api.github.com 60次/小时 的 403 限流，自动兼容系统代理。
    """
    latest_url = f"https://github.com/{repo}/releases/latest"
    headers = {"User-Agent": f"CodexSwitcher/{current_version}", "Accept": "text/html"}

    def _open(url: str, use_sys_proxy: bool = True) -> tuple[str, str]:
        req = urllib.request.Request(url, headers=headers)
        opener = (
            urllib.request.build_opener()
            if use_sys_proxy
            else urllib.request.build_opener(urllib.request.ProxyHandler({}))
        )
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            body = resp.read().decode("utf-8", errors="replace")
            return final_url, body

    final_url = ""
    html = ""
    last_err = ""
    for use_proxy in (True, False):
        try:
            final_url, html = _open(latest_url, use_sys_proxy=use_proxy)
            last_err = ""
            break
        except Exception as exc:
            last_err = str(exc)

    if last_err:
        return {
            "ok": False,
            "current_version": current_version,
            "has_update": False,
            "error": f"检查更新失败：{last_err}",
        }

    m_tag = re.search(r"/releases/tag/([^/?#]+)", final_url)
    if not m_tag:
        return {
            "ok": False,
            "current_version": current_version,
            "has_update": False,
            "error": "仓库尚无已发布的 Release 版本",
        }

    tag = urllib.parse.unquote(m_tag.group(1)).strip()
    latest_ver = tag.lstrip("vV")
    has_update = _parse_semver(latest_ver) > _parse_semver(current_version)

    # 提取 Release 正文中的更新说明（纯文本分行）
    notes_lines: list[str] = []
    m_body = re.search(r'class="markdown-body[^"]*"[^>]*>(.*?)</div>', html, re.S)
    if m_body:
        raw_body = m_body.group(1)
        # 优先提取 <li> 条目
        li_items = re.findall(r"<li[^>]*>(.*?)</li>", raw_body, re.S)
        for li in li_items:
            txt = re.sub(r"<[^>]+>", "", li)
            txt = re.sub(r"\s+", " ", txt).strip()
            if txt and not txt.startswith(("标准安装版", "免安装绿色版", "校验文件")):
                notes_lines.append(txt)
        if not notes_lines:
            plain = re.sub(r"<[^>]+>", " ", raw_body)
            plain = re.sub(r"\s+", " ", plain).strip()
            if plain:
                notes_lines.append(plain[:240])

    setup_name = f"CodexSwitcher-v{latest_ver}-win-x64-setup.exe"
    setup_url = f"https://github.com/{repo}/releases/download/{tag}/{setup_name}"

    return {
        "ok": True,
        "current_version": current_version,
        "latest_version": latest_ver,
        "tag": tag,
        "has_update": has_update,
        "release_url": final_url,
        "setup_url": setup_url,
        "setup_name": setup_name,
        "notes": notes_lines[:10],
        "is_frozen": bool(getattr(sys, "frozen", False)),
    }


def download_installer_exe(setup_url: str, setup_name: str) -> Path:
    """下载最新 Windows x64 安装包到用户临时目录，返回本地路径。"""
    import tempfile

    dl_dir = Path(tempfile.gettempdir()) / "CodexSwitcherUpdate"
    dl_dir.mkdir(parents=True, exist_ok=True)
    dst = dl_dir / setup_name
    tmp = dst.with_suffix(".exe.part")

    req = urllib.request.Request(setup_url, headers={"User-Agent": f"CodexSwitcher/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        with open(tmp, "wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
    tmp.replace(dst)
    return dst


def restart_codex_desktop(app_id: str = "OpenAI.Codex_2p2nqsd0c76g0!App") -> tuple[bool, str]:
    try:
        pkg_check = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-AppxPackage OpenAI.Codex | Select-Object -First 1).PackageFamilyName",
            ],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        family = (pkg_check.stdout or "").strip()
        if not family:
            return False, "未检测到 Microsoft Store 版 Codex 桌面端；若使用 Codex CLI，重新打开终端即可生效。"

        resolved_app_id = f"{family}!App"
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-Process | Where-Object { $_.Path -like '*OpenAI.Codex*' } | Stop-Process -Force -ErrorAction SilentlyContinue",
            ],
            capture_output=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        time.sleep(0.8)
        subprocess.Popen(
            ["explorer.exe", f"shell:AppsFolder\\{resolved_app_id}"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True, "已重启 Codex 桌面版，新配置即刻生效。"
    except Exception as exc:
        return False, f"自动重启失败，请手动重启 Codex：{exc}"
