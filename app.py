# -*- coding: utf-8 -*-
"""
Codex Switcher 现代桌面客户端（app.py）
基于 Windows 原生 WebView2（pywebview），支持官方账号浏览器 OAuth 添加/导入、实时额度与多模型勾选。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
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
    CATALOGS_DIR,
    CODEX_DIR,
    DATA_DIR,
    DEFAULT_ENABLED_MODELS,
    Profile,
    _dedupe_models,
    apply_profile,
    auto_heal_proxy_if_needed,
    check_for_updates,
    download_installer_exe,
    ensure_proxy_daemon,
    fetch_all_official_quotas,
    fetch_official_quota,
    fetch_remote_models,
    find_codex_executable,
    get_builtin_model_pool,
    get_proxy_health,
    inspect_current_state,
    load_profiles,
    probe_relay,
    register_official_auth_dict,
    restart_codex_desktop,
    save_profiles,
    stop_proxy_daemon,
)

UI_HTML_PATH = APP_DIR / "ui" / "index.html"


class SwitcherApi:
    """暴露给前端 WebView JS 调用的本地原生桥接 API。"""

    def __init__(self) -> None:
        auto_heal_proxy_if_needed(CODEX_DIR, DATA_DIR)
        self.profiles: list[Profile] = load_profiles()
        self._login_proc: subprocess.Popen[str] | None = None

    def _find(self, pid: str) -> Profile | None:
        for p in self.profiles:
            if p.id == pid:
                return p
        return None

    def get_bootstrap(self) -> dict[str, Any]:
        self.profiles = load_profiles()
        live = inspect_current_state(self.profiles, CODEX_DIR)
        return {
            "version": APP_VERSION,
            "profiles": [asdict(p) for p in self.profiles],
            "live": live,
            "builtin_models": get_builtin_model_pool(CODEX_DIR),
        }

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
                target.force_priority_proxy = bool(payload.get("force_priority_proxy", False))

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
            target.notes = str(payload.get("notes") or "").strip()
            save_profiles(self.profiles)
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def apply_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        saved = self.save_profile(payload)
        if not saved.get("ok"):
            return saved
        target = self._find(str(payload.get("id", "")))
        if not target:
            return {"ok": False, "error": "未找到目标配置"}
        try:
            res = apply_profile(target, self.profiles, CODEX_DIR, ACCOUNTS_DIR, CATALOGS_DIR)
            return {"ok": True, "logs": res.get("logs", [])}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def quick_apply(self, pid: str) -> dict[str, Any]:
        target = self._find(pid)
        if not target:
            return {"ok": False, "error": "未找到目标配置"}
        try:
            res = apply_profile(target, self.profiles, CODEX_DIR, ACCOUNTS_DIR, CATALOGS_DIR)
            return {"ok": True, "name": target.name, "logs": res.get("logs", [])}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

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
        save_profiles(self.profiles)
        return {"ok": True, "id": new_id}

    def start_official_browser_login(self, custom_name: str = "") -> dict[str, Any]:
        """在隔离的临时 CODEX_HOME 中调用官方 codex.exe login 完成浏览器 OAuth 登录并入库。"""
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
                out, err = self._login_proc.communicate(timeout=180)
            except subprocess.TimeoutExpired:
                self._login_proc.kill()
                return {"ok": False, "error": "登录超时（超过 3 分钟）"}
            rc = self._login_proc.returncode
        finally:
            self._login_proc = None

        auth_file = tmp_home / "auth.json"
        if not auth_file.exists():
            shutil.rmtree(tmp_home, ignore_errors=True)
            if rc != 0:
                return {"ok": False, "error": "已取消或登录未完成"}
            return {"ok": False, "error": "未生成 auth.json，请重试"}

        try:
            auth_obj = json.loads(auth_file.read_text(encoding="utf-8"))
            self.profiles, new_p, msg = register_official_auth_dict(
                self.profiles, auth_obj, custom_name=custom_name
            )
            save_profiles(self.profiles)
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
            save_profiles(self.profiles)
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
            raw_text = auth_path.read_text(encoding="utf-8")
            return self.import_official_auth_json(raw_text, custom_name=custom_name)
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
            force_priority_proxy=src.force_priority_proxy,
            notes=src.notes,
        )
        self.profiles.append(copy_p)
        save_profiles(self.profiles)
        return {"ok": True, "id": new_id}

    def delete_profile(self, pid: str) -> dict[str, Any]:
        if len(self.profiles) <= 1:
            return {"ok": False, "error": "至少需要保留一个配置"}
        before = len(self.profiles)
        self.profiles = [p for p in self.profiles if p.id != pid]
        if len(self.profiles) == before:
            return {"ok": False, "error": "未找到要删除的配置"}
        save_profiles(self.profiles)
        return {"ok": True}

    def refresh_all_quotas(self) -> dict[str, Any]:
        try:
            results = fetch_all_official_quotas(self.profiles, ACCOUNTS_DIR, CODEX_DIR)
            save_profiles(self.profiles)
            ok_cnt = sum(1 for v in results.values() if v.get("ok"))
            return {
                "ok": True,
                "quotas": results,
                "message": f"已刷新 {ok_cnt}/{len(results)} 个官方账号额度",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def refresh_single_quota(self, pid: str) -> dict[str, Any]:
        target = self._find(pid)
        if not target:
            return {"ok": False, "error": "未找到账号"}
        try:
            q = fetch_official_quota(target, ACCOUNTS_DIR, CODEX_DIR)
            save_profiles(self.profiles)
            return {"ok": bool(q.get("ok")), "quota": q, "error": q.get("error", "")}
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
                save_profiles(self.profiles)
                return {"ok": True, "models": pool, "chat_models": pool, "count": len(pool)}
            res = fetch_remote_models(target.base_url, target.api_key)
            target.available_models = res["all_models"]
            save_profiles(self.profiles)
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
            probe_res = probe_relay(
                base_url=target.base_url,
                api_key=target.api_key,
                model=target.model,
                test_stream_speed=True,
            )
            target.last_probe = probe_res
            if probe_res.get("models_list"):
                target.available_models = _dedupe_models(probe_res["models_list"])
            save_profiles(self.profiles)
            return {"ok": True, "probe": probe_res}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def restart_codex(self) -> dict[str, Any]:
        ok, msg = restart_codex_desktop()
        return {"ok": ok, "message": msg}

    def start_local_proxy(self) -> dict[str, Any]:
        st = load_proxy_state(DATA_DIR)
        if not st.get("upstream_base_url"):
            return {"ok": False, "message": "未找到已配置的中转上游，请先选中中转站并点击一键切换"}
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
        """下载最新 x64 Setup.exe 并启动安装向导，随后退出当前窗口。"""
        try:
            exe_path = download_installer_exe(setup_url, setup_name)
            subprocess.Popen(
                [str(exe_path)],
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
            # 延迟短暂时间让前端收到返回后再关闭主窗口，避免文件占用
            import threading

            def _delayed_exit() -> None:
                time.sleep(0.8)
                try:
                    if webview.windows:
                        webview.windows[0].destroy()
                except Exception:
                    os._exit(0)

            threading.Thread(target=_delayed_exit, daemon=True).start()
            return {"ok": True, "path": str(exe_path), "message": "安装包已启动，正在退出当前窗口以完成升级"}
        except Exception as exc:
            return {"ok": False, "error": f"下载失败：{exc}"}

    def git_pull_update(self) -> dict[str, Any]:
        """源码运行模式下，一键通过 git pull 拉取最新代码。"""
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


def main() -> None:
    try:
        api = SwitcherApi()
        html_content = UI_HTML_PATH.read_text(encoding="utf-8")
        webview.create_window(
            title=f"Codex Switcher v{APP_VERSION}",
            html=html_content,
            js_api=api,
            width=1200,
            height=800,
            min_size=(1000, 680),
            background_color="#070a11",
        )
        webview.start(debug=False)
    except Exception:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        raise


if __name__ == "__main__":
    main()
