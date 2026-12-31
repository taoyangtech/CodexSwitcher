# -*- coding: utf-8 -*-
"""
Codex Switcher 现代桌面客户端（app.py）
基于 Windows 原生 WebView2（pywebview）+ 原生 Win32 单实例锁与系统托盘。
"""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from dataclasses import asdict
from pathlib import Path
from typing import Any

from local_proxy import DEFAULT_PROXY_PORT, load_proxy_state, run_proxy_daemon

# 支持 `CodexSwitcher.exe --proxy-daemon <data_dir> [port]` 无界面轻量守护模式
if __name__ == "__main__" and len(sys.argv) >= 2 and sys.argv[1] == "--proxy-daemon":
    _d = Path(sys.argv[2]) if len(sys.argv) >= 3 else Path.home() / ".codex-switcher"
    _p = int(sys.argv[3]) if len(sys.argv) >= 4 else DEFAULT_PROXY_PORT
    run_proxy_daemon(_d, _p)
    sys.exit(0)

import webview

from switcher_core import (
    ACCOUNTS_DIR,
    APP_DIR,
    APP_VERSION,
    AppSettings,
    CATALOGS_DIR,
    CODEX_DIR,
    DATA_DIR,
    DEFAULT_ENABLED_MODELS,
    GITHUB_REPO,
    PROFILES_PATH,
    Profile,
    _dedupe_models,
    apply_profile,
    auto_heal_proxy_if_needed,
    check_for_updates,
    collect_usage_stats,
    download_installer_exe,
    ensure_proxy_daemon,
    export_backup_zip,
    fetch_all_official_quotas,
    fetch_all_relay_balances,
    fetch_official_quota,
    fetch_relay_balance,
    fetch_remote_models,
    find_codex_executable,
    get_builtin_model_pool,
    import_backup_zip,
    inspect_current_state,
    load_profiles,
    load_settings,
    probe_relay,
    register_official_auth_dict,
    restart_codex_desktop,
    save_profiles,
    stop_proxy_daemon,
)
from extensions_core import (
    delete_mcp_server,
    delete_skill,
    import_mcp_from_json,
    import_skill_from_path,
    list_mcp_servers,
    list_skills,
    read_skill_content,
    save_mcp_server,
    save_skill,
    toggle_mcp_server,
    toggle_skill,
)
from tray_win32 import (
    Win32TrayIcon,
    acquire_single_instance,
    apply_window_icon,
    focus_existing_window,
    set_app_user_model_id,
)

UI_HTML_PATH = APP_DIR / "ui" / "index.html"
ICON_PATH = APP_DIR / "assets" / "icon.ico"


class SwitcherApi:
    """暴露给前端 WebView JS 调用的本地原生桥接 API。"""

    def __init__(self) -> None:
        self.settings: AppSettings = load_settings()
        self.profiles: list[Profile] = load_profiles()
        self._login_proc: subprocess.Popen[str] | None = None
        self._force_exit: bool = False
        self._tray: Win32TrayIcon | None = None
        self._persist_lock = threading.Lock()
        self._apply_lock = threading.Lock()

        # 若全局开启了 Priority 转发且当前配置正指向本地转发端口，自动拉起保活
        if self.settings.global_force_priority_proxy:
            auto_heal_proxy_if_needed(CODEX_DIR, DATA_DIR)

    def _find(self, pid: str) -> Profile | None:
        for p in self.profiles:
            if p.id == pid:
                return p
        return None

    def _persist(self) -> None:
        with self._persist_lock:
            save_profiles(self.profiles, PROFILES_PATH, self.settings)

    def get_bootstrap(self) -> dict[str, Any]:
        self.settings = load_settings()
        self.profiles = load_profiles()
        live = inspect_current_state(self.profiles, CODEX_DIR)
        return {
            "version": APP_VERSION,
            "repo_url": f"https://github.com/{GITHUB_REPO}",
            "settings": asdict(self.settings),
            "profiles": [asdict(p) for p in self.profiles],
            "live": live,
            "builtin_models": get_builtin_model_pool(CODEX_DIR),
        }

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """更新全局设置；若切换 global_force_priority_proxy 则立刻实时同步当前中转线路。"""
        try:
            old_proxy = self.settings.global_force_priority_proxy
            if "global_force_priority_proxy" in patch:
                self.settings.global_force_priority_proxy = bool(patch["global_force_priority_proxy"])
            if "auto_restart_codex" in patch:
                self.settings.auto_restart_codex = bool(patch["auto_restart_codex"])
            if "minimize_to_tray" in patch:
                self.settings.minimize_to_tray = bool(patch["minimize_to_tray"])
            if "theme" in patch and str(patch["theme"]) in ("dark", "light"):
                self.settings.theme = str(patch["theme"])
            if "auto_monitor_interval_min" in patch:
                try:
                    val = int(patch["auto_monitor_interval_min"])
                    if val in (0, 2, 5, 10, 30):
                        self.settings.auto_monitor_interval_min = val
                except (TypeError, ValueError):
                    pass
            self._persist()

            msg = "全局设置已更新"
            if old_proxy != self.settings.global_force_priority_proxy:
                live = inspect_current_state(self.profiles, CODEX_DIR)
                active_p = self._find(live.get("active_profile_id", ""))
                if not self.settings.global_force_priority_proxy:
                    # 关闭全局转发：若当前正用中转站，立刻恢复直连并停掉本地转发进程
                    if active_p and active_p.mode != "official":
                        apply_profile(
                            active_p,
                            self.profiles,
                            CODEX_DIR,
                            ACCOUNTS_DIR,
                            CATALOGS_DIR,
                            global_force_proxy=False,
                            auto_restart=False,
                        )
                        msg = "已关闭全局 Priority 转发，当前中转站已恢复直连"
                    else:
                        stop_proxy_daemon(DATA_DIR, DEFAULT_PROXY_PORT)
                        msg = "已关闭全局 Priority 转发"
                else:
                    # 开启全局转发：若当前正用中转站且通道非 default，立刻接入转发
                    if active_p and active_p.mode != "official":
                        apply_profile(
                            active_p,
                            self.profiles,
                            CODEX_DIR,
                            ACCOUNTS_DIR,
                            CATALOGS_DIR,
                            global_force_proxy=True,
                            auto_restart=False,
                        )
                        msg = "已开启全局 Priority 转发（重启 Codex 生效）"
                    else:
                        msg = "已开启全局 Priority 转发（切到中转站时自动启用）"
            return {"ok": True, "settings": asdict(self.settings), "message": msg}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            pid = str(payload.get("id", ""))
            target = self._find(pid)
            if not target:
                return {"ok": False, "error": "未找到目标配置"}
            target.name = str(payload.get("name") or target.name).strip()
            if target.mode != "official":
                target.mode = str(payload.get("mode") or target.mode)
                target.base_url = str(payload.get("base_url") or "").strip()
                target.api_key = str(payload.get("api_key") or "").strip()
                target.supports_websockets = bool(payload.get("supports_websockets", True))

            default_model = str(payload.get("model") or "gpt-6.3-astra").strip()
            enabled_models = payload.get("enabled_models")
            if isinstance(enabled_models, list):
                cleaned = _dedupe_models([str(x) for x in enabled_models])
                if default_model and default_model not in cleaned:
                    cleaned.insert(0, default_model)
                target.enabled_models = cleaned or [default_model]
            else:
                target.enabled_models = _dedupe_models([default_model] + (target.enabled_models or []))

            avail = payload.get("available_models")
            if isinstance(avail, list):
                target.available_models = _dedupe_models([str(x) for x in avail])

            target.model = default_model or target.enabled_models[0]
            target.reasoning_effort = str(payload.get("reasoning_effort") or "high").strip()
            target.service_tier = str(payload.get("service_tier") or "fast").strip()

            # 折叠高级参数解析
            cw_raw = str(payload.get("context_window") or "").strip()
            target.context_window = int(cw_raw) if cw_raw.isdigit() and int(cw_raw) > 0 else None
            ac_raw = str(payload.get("auto_compact_limit") or "").strip()
            target.auto_compact_limit = int(ac_raw) if ac_raw.isdigit() and int(ac_raw) > 0 else None
            rs_raw = str(payload.get("reasoning_summary") or "").strip()
            target.reasoning_summary = rs_raw if rs_raw in ("", "auto", "detailed", "concise", "none") else ""

            target.notes = str(payload.get("notes") or "").strip()
            self._persist()
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def apply_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not self._apply_lock.acquire(blocking=False):
            return {"ok": False, "error": "正在切换配置中，请稍候片刻..."}
        try:
            saved = self.save_profile(payload)
            if not saved.get("ok"):
                return saved
            target = self._find(str(payload.get("id", "")))
            if not target:
                return {"ok": False, "error": "未找到目标配置"}
            res = apply_profile(
                target,
                self.profiles,
                CODEX_DIR,
                ACCOUNTS_DIR,
                CATALOGS_DIR,
                global_force_proxy=self.settings.global_force_priority_proxy,
                auto_restart=self.settings.auto_restart_codex,
            )
            return {
                "ok": True,
                "restarted": res.get("restarted", False),
                "restart_msg": res.get("restart_msg", ""),
                "logs": res.get("logs", []),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            self._apply_lock.release()

    def quick_apply(self, pid: str) -> dict[str, Any]:
        if not self._apply_lock.acquire(blocking=False):
            return {"ok": False, "error": "正在切换配置中，请稍候片刻..."}
        try:
            target = self._find(pid)
            if not target:
                return {"ok": False, "error": "未找到目标配置"}
            res = apply_profile(
                target,
                self.profiles,
                CODEX_DIR,
                ACCOUNTS_DIR,
                CATALOGS_DIR,
                global_force_proxy=self.settings.global_force_priority_proxy,
                auto_restart=self.settings.auto_restart_codex,
            )
            return {
                "ok": True,
                "name": target.name,
                "restarted": res.get("restarted", False),
                "logs": res.get("logs", []),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            self._apply_lock.release()

    def add_relay(self) -> dict[str, Any]:
        new_id = f"relay_{int(time.time()) % 100000}"
        p = Profile(
            id=new_id,
            name="新建中转站",
            mode="openai_compat",
            base_url="https://your-relay.example.com/v1",
            api_key="",
            model="gpt-6.3-astra",
            enabled_models=list(DEFAULT_ENABLED_MODELS),
            reasoning_effort="high",
            service_tier="fast",
            supports_websockets=True,
            notes="",
        )
        self.profiles.append(p)
        self._persist()
        return {"ok": True, "id": new_id}

    def start_official_browser_login(self, custom_name: str = "") -> dict[str, Any]:
        codex_exe = find_codex_executable()
        if not codex_exe:
            return {"ok": False, "error": "未在本机找到 codex.exe，请改用导入 auth.json"}

        tmp_home = DATA_DIR / ".login_tmp"
        if tmp_home.exists():
            shutil.rmtree(tmp_home, ignore_errors=True)
        tmp_home.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env["CODEX_HOME"] = str(tmp_home)

        cmd = (
            ["cmd", "/c", codex_exe, "login"]
            if codex_exe.lower().endswith((".cmd", ".bat"))
            else [codex_exe, "login"]
        )
        try:
            self._login_proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                self._login_proc.communicate(timeout=180)
            except subprocess.TimeoutExpired:
                self._login_proc.kill()
                return {"ok": False, "error": "登录超时（超过 3 分钟）"}
            rc = self._login_proc.returncode
        finally:
            self._login_proc = None

        auth_file = tmp_home / "auth.json"
        if not auth_file.exists():
            shutil.rmtree(tmp_home, ignore_errors=True)
            return {"ok": False, "error": "已取消或登录未完成" if rc != 0 else "未生成 auth.json，请重试"}

        try:
            auth_obj = json.loads(auth_file.read_text(encoding="utf-8"))
            self.profiles, new_p, msg = register_official_auth_dict(
                self.profiles, auth_obj, custom_name=custom_name
            )
            self._persist()
            return {"ok": True, "id": new_p.id, "message": msg}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            shutil.rmtree(tmp_home, ignore_errors=True)

    def cancel_official_browser_login(self) -> dict[str, Any]:
        proc = self._login_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        return {"ok": True}

    def import_official_auth_json(self, raw_json: str, custom_name: str = "") -> dict[str, Any]:
        try:
            auth_obj = json.loads(raw_json)
            self.profiles, new_p, msg = register_official_auth_dict(
                self.profiles, auth_obj, custom_name=custom_name
            )
            self._persist()
            return {"ok": True, "id": new_p.id, "message": msg}
        except json.JSONDecodeError:
            return {"ok": False, "error": "JSON 格式无效，请检查粘贴的内容"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_official_auth_file(self, custom_name: str = "") -> dict[str, Any]:
        try:
            win = webview.windows[0]
            paths = win.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=False,
                file_types=("JSON 凭据文件 (*.json)", "所有文件 (*.*)"),
            )
            if not paths:
                return {"ok": False, "cancelled": True}
            raw_text = Path(paths[0]).read_text(encoding="utf-8")
            return self.import_official_auth_json(raw_text, custom_name=custom_name)
        except Exception as exc:
            return {"ok": False, "error": f"读取文件失败：{exc}"}

    def import_live_official(self, custom_name: str = "") -> dict[str, Any]:
        auth_path = CODEX_DIR / "auth.json"
        if not auth_path.exists():
            return {"ok": False, "error": "未找到当前 Codex 的 auth.json"}
        try:
            return self.import_official_auth_json(auth_path.read_text(encoding="utf-8"), custom_name=custom_name)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def duplicate_profile(self, pid: str) -> dict[str, Any]:
        src = self._find(pid)
        if not src or src.mode == "official":
            return {"ok": False, "error": "仅支持复制中转站配置"}
        new_id = f"{src.id}_{int(time.time()) % 10000}"
        copy_p = Profile(
            id=new_id,
            name=f"{src.name} (副本)",
            mode=src.mode,
            base_url=src.base_url,
            api_key=src.api_key,
            model=src.model,
            enabled_models=list(src.enabled_models),
            available_models=list(src.available_models),
            reasoning_effort=src.reasoning_effort,
            service_tier=src.service_tier,
            supports_websockets=src.supports_websockets,
            context_window=src.context_window,
            auto_compact_limit=src.auto_compact_limit,
            reasoning_summary=src.reasoning_summary,
            notes=src.notes,
        )
        self.profiles.append(copy_p)
        self._persist()
        return {"ok": True, "id": new_id}

    def delete_profile(self, pid: str) -> dict[str, Any]:
        if len(self.profiles) <= 1:
            return {"ok": False, "error": "至少需要保留一个配置"}
        before = len(self.profiles)
        self.profiles = [p for p in self.profiles if p.id != pid]
        if len(self.profiles) == before:
            return {"ok": False, "error": "未找到要删除的配置"}
        self._persist()
        return {"ok": True}

    def refresh_all_quotas(self) -> dict[str, Any]:
        try:
            results = fetch_all_official_quotas(self.profiles, ACCOUNTS_DIR, CODEX_DIR)
            self._persist()
            ok_cnt = sum(1 for v in results.values() if v.get("ok"))
            return {"ok": True, "quotas": results, "message": f"已刷新 {ok_cnt}/{len(results)} 个官方账号额度"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def refresh_single_quota(self, pid: str) -> dict[str, Any]:
        target = self._find(pid)
        if not target:
            return {"ok": False, "error": "未找到账号"}
        try:
            q = fetch_official_quota(target, ACCOUNTS_DIR, CODEX_DIR)
            self._persist()
            return {"ok": bool(q.get("ok")), "quota": q, "error": q.get("error", "")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def refresh_all_balances(self) -> dict[str, Any]:
        try:
            results = fetch_all_relay_balances(self.profiles)
            self._persist()
            ok_cnt = sum(1 for v in results.values() if v.get("ok"))
            return {
                "ok": True,
                "balances": results,
                "message": f"已查询余额：{ok_cnt}/{len(results)} 个中转站支持标准余额接口",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def monitor_refresh_all(self) -> dict[str, Any]:
        """后台自动监控：静默并发刷新全部官方账号额度与全部中转站余额，返回轻量状态快照。"""
        try:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_q = pool.submit(fetch_all_official_quotas, self.profiles, ACCOUNTS_DIR, CODEX_DIR)
                f_b = pool.submit(fetch_all_relay_balances, self.profiles)
                quotas = f_q.result()
                balances = f_b.result()

            self._persist()
            live = inspect_current_state(self.profiles, CODEX_DIR)
            return {
                "ok": True,
                "quotas": quotas,
                "balances": balances,
                "profiles": [asdict(p) for p in self.profiles],
                "live": live,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def fetch_profile_models(self, payload: dict[str, Any]) -> dict[str, Any]:
        saved = self.save_profile(payload)
        if not saved.get("ok"):
            return saved
        target = self._find(str(payload.get("id", "")))
        if not target:
            return {"ok": False, "error": "未找到目标配置"}
        try:
            if target.mode == "official":
                pool = get_builtin_model_pool(CODEX_DIR)
                target.available_models = pool
                self._persist()
                return {"ok": True, "models": pool, "chat_models": pool, "count": len(pool)}
            res = fetch_remote_models(target.base_url, target.api_key)
            target.available_models = res["all_models"]
            self._persist()
            return {
                "ok": True,
                "models": res["all_models"],
                "chat_models": res["chat_models"],
                "count": res["count"],
            }
        except Exception as exc:
            return {"ok": False, "error": f"拉取模型失败：{exc}"}

    def probe_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        saved = self.save_profile(payload)
        if not saved.get("ok"):
            return saved
        target = self._find(str(payload.get("id", "")))
        if not target:
            return {"ok": False, "error": "未找到目标配置"}
        try:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_probe = pool.submit(
                    probe_relay,
                    base_url=target.base_url,
                    api_key=target.api_key,
                    model=target.model,
                    test_stream_speed=True,
                )
                f_bal = pool.submit(fetch_relay_balance, target)
                probe_res = f_probe.result()
                f_bal.result()

            target.last_probe = probe_res
            if probe_res.get("models_list"):
                target.available_models = _dedupe_models(probe_res["models_list"])
            self._persist()
            return {"ok": True, "probe": probe_res, "balance": target.last_balance}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_usage_stats(self) -> dict[str, Any]:
        try:
            return collect_usage_stats(CODEX_DIR, days=7)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ==================== MCP 与 Skills 扩展管理 ====================

    def get_extensions_overview(self) -> dict[str, Any]:
        try:
            return {
                "ok": True,
                "mcps": list_mcp_servers(CODEX_DIR),
                "skills": list_skills(CODEX_DIR),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def toggle_mcp(self, mcp_id: str, enabled: bool) -> dict[str, Any]:
        try:
            return toggle_mcp_server(mcp_id, bool(enabled), CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_mcp(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return save_mcp_server(payload, CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def import_mcp_json(self, raw_json: str) -> dict[str, Any]:
        try:
            return import_mcp_from_json(raw_json, CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_mcp(self, mcp_id: str) -> dict[str, Any]:
        try:
            return delete_mcp_server(mcp_id, CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def toggle_skill_state(self, folder: str, enabled: bool) -> dict[str, Any]:
        try:
            return toggle_skill(folder, bool(enabled), CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_skill_detail(self, folder: str, is_system: bool, enabled: bool) -> dict[str, Any]:
        try:
            return read_skill_content(folder, bool(is_system), bool(enabled), CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def save_skill_item(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return save_skill(payload, CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def delete_skill_item(self, folder: str, enabled: bool) -> dict[str, Any]:
        try:
            return delete_skill(folder, bool(enabled), CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_and_import_skill_dir(self) -> dict[str, Any]:
        try:
            win = webview.windows[0]
            paths = win.create_file_dialog(webview.FOLDER_DIALOG, allow_multiple=False)
            if not paths:
                return {"ok": False, "cancelled": True}
            return import_skill_from_path(Path(paths[0]), CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def pick_and_import_skill_file(self) -> dict[str, Any]:
        try:
            win = webview.windows[0]
            paths = win.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=False,
                file_types=("Skill Markdown (*.md)", "所有文件 (*.*)"),
            )
            if not paths:
                return {"ok": False, "cancelled": True}
            return import_skill_from_path(Path(paths[0]), CODEX_DIR)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_path_in_explorer(self, target_path: str) -> dict[str, Any]:
        try:
            p = Path(target_path)
            if not p.exists():
                return {"ok": False, "error": "路径不存在"}
            os.startfile(str(p))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def export_backup(self) -> dict[str, Any]:
        try:
            win = webview.windows[0]
            default_name = f"CodexSwitcher-backup-{datetime.datetime.now().strftime('%Y%m%d-%H%M')}.zip"
            dst = win.create_file_dialog(
                webview.SAVE_DIALOG,
                save_filename=default_name,
                file_types=("备份压缩包 (*.zip)",),
            )
            if not dst:
                return {"ok": False, "cancelled": True}
            target_path = Path(dst if isinstance(dst, str) else dst[0])
            if target_path.suffix.lower() != ".zip":
                target_path = target_path.with_suffix(".zip")
            res = export_backup_zip(target_path, PROFILES_PATH, ACCOUNTS_DIR)
            return {"ok": True, "message": f"已导出备份至：{target_path.name}"}
        except Exception as exc:
            return {"ok": False, "error": f"导出失败：{exc}"}

    def import_backup(self) -> dict[str, Any]:
        try:
            win = webview.windows[0]
            paths = win.create_file_dialog(
                webview.OPEN_DIALOG,
                allow_multiple=False,
                file_types=("备份压缩包 (*.zip)",),
            )
            if not paths:
                return {"ok": False, "cancelled": True}
            res = import_backup_zip(Path(paths[0]), PROFILES_PATH, ACCOUNTS_DIR)
            self.settings = load_settings()
            self.profiles = load_profiles()
            return res
        except Exception as exc:
            return {"ok": False, "error": f"导入失败：{exc}"}

    def restart_codex(self) -> dict[str, Any]:
        ok, msg = restart_codex_desktop()
        return {"ok": ok, "message": msg}

    def start_local_proxy(self) -> dict[str, Any]:
        st = load_proxy_state(DATA_DIR)
        if not st.get("upstream_base_url"):
            return {"ok": False, "message": "请先选中中转站并点击切换"}
        ok, msg = ensure_proxy_daemon(
            upstream_base_url=str(st["upstream_base_url"]),
            force_service_tier=str(st.get("force_service_tier") or "priority"),
            data_dir=DATA_DIR,
            port=int(st.get("port") or DEFAULT_PROXY_PORT),
        )
        return {"ok": ok, "message": msg}

    def check_update(self) -> dict[str, Any]:
        return check_for_updates(APP_VERSION)

    def open_url(self, url: str) -> dict[str, Any]:
        if url.startswith(("https://", "http://")):
            webbrowser.open(url)
            return {"ok": True}
        return {"ok": False, "error": "无效链接"}

    def download_and_run_update(self, setup_url: str, setup_name: str) -> dict[str, Any]:
        try:
            exe_path = download_installer_exe(setup_url, setup_name)
            subprocess.Popen(
                [str(exe_path)],
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
            self._force_exit = True

            def _delayed_exit() -> None:
                time.sleep(0.8)
                self._do_real_exit()

            threading.Thread(target=_delayed_exit, daemon=True).start()
            return {"ok": True, "path": str(exe_path), "message": "安装包已启动，正在退出当前窗口以完成升级"}
        except Exception as exc:
            return {"ok": False, "error": f"下载失败：{exc}"}

    def git_pull_update(self) -> dict[str, Any]:
        if getattr(sys, "frozen", False):
            return {"ok": False, "error": "当前为安装版，请使用「下载并安装」"}
        repo_dir = Path(__file__).resolve().parent
        if not (repo_dir / ".git").exists():
            return {"ok": False, "error": "当前目录不是 Git 仓库"}
        try:
            p = subprocess.run(
                ["git", "pull", "--ff-only", "origin", "main"],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if p.returncode != 0:
                return {"ok": False, "error": (p.stderr or p.stdout).strip()[:200]}
            return {"ok": True, "message": "源码已更新到最新，请重新打开软件生效"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_codex_dir(self) -> dict[str, Any]:
        CODEX_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(CODEX_DIR))
        return {"ok": True}

    def quit_app(self) -> dict[str, Any]:
        self._force_exit = True
        threading.Thread(target=self._do_real_exit, daemon=True).start()
        return {"ok": True}

    def _do_real_exit(self) -> None:
        if self._tray:
            self._tray.stop()
        try:
            if webview.windows:
                webview.windows[0].destroy()
        except Exception:
            pass
        os._exit(0)


def main() -> None:
    try:
        # 独立 AppUserModelID：防止源码运行时任务栏与标题栏回退为默认 Python 图标
        set_app_user_model_id("taoyangtech.CodexSwitcher")

        # 单实例防多开：若已有运行中的窗口，直接置顶唤起并退出
        if not acquire_single_instance(title_prefix="Codex Switcher"):
            return

        api = SwitcherApi()
        html_content = UI_HTML_PATH.read_text(encoding="utf-8")
        window = webview.create_window(
            title=f"Codex Switcher v{APP_VERSION}",
            html=html_content,
            js_api=api,
            width=1280,
            height=840,
            min_size=(1060, 700),
            background_color="#09090b" if api.settings.theme != "light" else "#f8fafc",
        )

        # 点窗口右上角 × 时，若启用了「最小化到托盘」，则隐藏至托盘不退出
        def _on_closing() -> bool:
            if not api._force_exit and api.settings.minimize_to_tray:
                try:
                    window.hide()
                except Exception:
                    pass
                return False
            if api._tray:
                api._tray.stop()
            return True

        window.events.closing += _on_closing

        def _apply_native_icon() -> None:
            # 双保险设置窗口左上角 16x16 图标与任务栏 32x32 图标（兼容源码运行与打包运行）
            for delay in (0.05, 0.25, 0.8):
                time.sleep(delay)
                try:
                    if ICON_PATH.exists():
                        try:
                            import System.Drawing  # type: ignore
                            if getattr(window, "native", None) is not None:
                                window.native.Icon = System.Drawing.Icon(str(ICON_PATH))
                        except Exception:
                            pass
                        if apply_window_icon(ICON_PATH, "Codex Switcher"):
                            break
                except Exception:
                    pass

        window.events.shown += lambda: threading.Thread(target=_apply_native_icon, daemon=True).start()

        def _show_win() -> None:
            try:
                window.show()
                window.restore()
            except Exception:
                pass
            focus_existing_window("Codex Switcher")

        def _tray_snapshot() -> dict[str, Any]:
            live = inspect_current_state(api.profiles, CODEX_DIR)
            return {
                "profiles": [asdict(p) for p in api.profiles],
                "active_id": live.get("active_profile_id", ""),
            }

        def _tray_switch(pid: str) -> None:
            api.quick_apply(pid)
            try:
                window.evaluate_js("refreshAll(true)")
            except Exception:
                pass

        tray = Win32TrayIcon(
            icon_path=ICON_PATH,
            tooltip=f"Codex Switcher v{APP_VERSION}",
            on_show=_show_win,
            on_switch_profile=_tray_switch,
            on_restart_codex=lambda: restart_codex_desktop(),
            on_quit=api._do_real_exit,
            get_menu_snapshot=_tray_snapshot,
        )
        api._tray = tray
        tray.start()

        webview.start(debug=False)
    except Exception:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        raise


if __name__ == "__main__":
    main()
