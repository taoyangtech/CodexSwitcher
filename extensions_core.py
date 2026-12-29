# -*- coding: utf-8 -*-
"""
Codex MCP 服务与 Skills 技能无损管理引擎（extensions_core.py）

功能：
1. MCP 管理：无损读写 ~/.codex/config.toml 中的 [mcp_servers.<id>] 及其子表
   （.env / .http_headers），支持启停开关（enabled）、表单增改、标准 mcpServers JSON 一键导入、
   安全删除，写入前自动备份并用 tomllib 强校验，绝不破坏其他配置节。
2. Skills 管理：扫描 ~/.codex/skills/（含 .system 系统内置技能）与停用目录
   ~/.codex/skills_disabled/，支持 YAML frontmatter 解析、无损启停移动、新建/编辑 SKILL.md、
   导入本地技能目录或文件、打开目录与删除用户技能（保护系统内置技能）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any

from switcher_core import (
    BACKUP_DIR,
    CODEX_DIR,
    _backup_file,
    _set_or_remove_kv,
    _split_toml_sections,
    _toml_quote,
)

SKILLS_DISABLED_DIRNAME = "skills_disabled"


# ==================== TOML 序列化辅助 ====================

def _toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return str(val)
    if isinstance(val, str):
        return _toml_quote(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(x) for x in val) + "]"
    return _toml_quote(str(val))


def _toml_key(k: str) -> str:
    if re.match(r"^[A-Za-z0-9_-]+$", k):
        return k
    return _toml_quote(k)


def _normalize_mcp_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw or "").strip()).strip("_")
    if not cleaned:
        raise ValueError("MCP 服务 ID 不能为空，且仅支持字母、数字、下划线与连字符")
    return cleaned


def _assemble_toml(top_lines: list[str], sections: list[tuple[str, str, list[str]]]) -> str:
    assembled: list[str] = []
    t_copy = list(top_lines)
    while t_copy and t_copy[-1].strip() == "":
        t_copy.pop()
    assembled.extend(t_copy)
    if t_copy and sections:
        assembled.append("")

    for idx, (header, _, body) in enumerate(sections):
        assembled.append(header)
        assembled.extend(body)
        if idx < len(sections) - 1 and (not body or body[-1].strip() != ""):
            assembled.append("")
    return "\n".join(assembled).rstrip() + "\n"


def _write_validated_toml(cfg_path: Path, final_toml: str, backup_tag: str) -> None:
    tomllib.loads(final_toml)  # 强校验合法性，失败则绝不覆盖原文件
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    if cfg_path.exists():
        _backup_file(cfg_path, backup_tag, BACKUP_DIR)
    tmp = cfg_path.with_suffix(".toml.tmp")
    tmp.write_text(final_toml, encoding="utf-8")
    tmp.replace(cfg_path)


def _is_system_mcp(mcp_id: str, cfg: dict[str, Any]) -> bool:
    cmd = str(cfg.get("command") or "").lower()
    if mcp_id == "node_repl" and ("openai.codex" in cmd or "cua_node" in cmd):
        return True
    return "windowsapps\\openai.codex" in cmd


# ==================== MCP 服务管理 ====================

def list_mcp_servers(codex_dir: Path = CODEX_DIR) -> list[dict[str, Any]]:
    """读取 ~/.codex/config.toml 中全部 [mcp_servers.*] 配置。"""
    cfg_path = codex_dir / "config.toml"
    if not cfg_path.exists():
        return []
    try:
        parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    mcps = parsed.get("mcp_servers")
    if not isinstance(mcps, dict):
        return []

    items: list[dict[str, Any]] = []
    for mcp_id, raw in mcps.items():
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url") or "").strip()
        command = str(raw.get("command") or "").strip()
        transport = "http" if (url and not command) else "stdio"
        args = [str(x) for x in (raw.get("args") or [])] if isinstance(raw.get("args"), list) else []
        env_raw = raw.get("env") if isinstance(raw.get("env"), dict) else {}
        env = {str(k): str(v) for k, v in env_raw.items()}
        headers_raw = raw.get("http_headers") if isinstance(raw.get("http_headers"), dict) else {}
        http_headers = {str(k): str(v) for k, v in headers_raw.items()}
        enabled = bool(raw.get("enabled", True))
        timeout = raw.get("startup_timeout_sec")
        is_sys = _is_system_mcp(str(mcp_id), raw)

        summary = url if transport == "http" else " ".join([command] + args).strip()
        items.append({
            "id": str(mcp_id),
            "transport": transport,
            "enabled": enabled,
            "is_system": is_sys,
            "command": command,
            "args": args,
            "url": url,
            "env": env,
            "http_headers": http_headers,
            "startup_timeout_sec": int(timeout) if isinstance(timeout, (int, float)) else None,
            "summary": summary or "(未配置命令或地址)",
        })

    # 用户 MCP 排在前，系统内置排在后
    items.sort(key=lambda x: (1 if x["is_system"] else 0, x["id"].lower()))
    return items


def toggle_mcp_server(mcp_id: str, enabled: bool, codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """无损切换指定 MCP 服务的 enabled 状态，绝不触碰其余字段或子表。"""
    cfg_path = codex_dir / "config.toml"
    if not cfg_path.exists():
        raise FileNotFoundError("未找到 ~/.codex/config.toml")

    raw_text = cfg_path.read_text(encoding="utf-8")
    top_lines, sections = _split_toml_sections(raw_text)
    target_sec = f"mcp_servers.{mcp_id}"
    found = False
    new_sections: list[tuple[str, str, list[str]]] = []

    for header, name, body in sections:
        if name == target_sec:
            found = True
            body = _set_or_remove_kv(body, "enabled", "true" if enabled else "false")
        new_sections.append((header, name, body))

    if not found:
        raise ValueError(f"未在 config.toml 中找到 MCP 服务：{mcp_id}")

    final_toml = _assemble_toml(top_lines, new_sections)
    _write_validated_toml(cfg_path, final_toml, f"mcp_toggle_{mcp_id}")
    return {"ok": True, "id": mcp_id, "enabled": enabled}


def save_mcp_server(payload: dict[str, Any], codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """新增或更新单个 MCP 服务（支持 stdio 命令模式与 http 远程模式）。"""
    mcp_id = _normalize_mcp_id(payload.get("id", ""))
    orig_id = str(payload.get("original_id") or "").strip()
    transport = str(payload.get("transport") or "stdio").strip().lower()
    enabled = bool(payload.get("enabled", True))
    command = str(payload.get("command") or "").strip()
    url = str(payload.get("url") or "").strip()

    raw_args = payload.get("args")
    if isinstance(raw_args, list):
        args = [str(x) for x in raw_args if str(x) != ""]
    else:
        args = [x for x in re.split(r"[\r\n]+", str(raw_args or "")) if x.strip()]

    raw_env = payload.get("env")
    env: dict[str, str] = {}
    if isinstance(raw_env, dict):
        for k, v in raw_env.items():
            ks = str(k).strip()
            if ks:
                env[ks] = str(v)

    raw_headers = payload.get("http_headers")
    headers: dict[str, str] = {}
    if isinstance(raw_headers, dict):
        for k, v in raw_headers.items():
            ks = str(k).strip()
            if ks:
                headers[ks] = str(v)

    timeout_raw = str(payload.get("startup_timeout_sec") or "").strip()
    timeout_sec = int(timeout_raw) if timeout_raw.isdigit() and int(timeout_raw) > 0 else None

    if transport == "http":
        if not url.startswith(("http://", "https://")):
            raise ValueError("HTTP MCP 地址必须以 http:// 或 https:// 开头")
    else:
        transport = "stdio"
        if not command:
            raise ValueError("STDIO MCP 必须填写启动命令（如 npx / uvx / python / node）")

    cfg_path = codex_dir / "config.toml"
    raw_text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    top_lines, sections = _split_toml_sections(raw_text)

    # 清除旧节（支持改名覆盖，同时清理关联的 .env / .http_headers 子节）
    drop_ids = {mcp_id}
    if orig_id and orig_id != mcp_id:
        drop_ids.add(orig_id)

    def _is_dropped(sec_name: str) -> bool:
        for did in drop_ids:
            if sec_name == f"mcp_servers.{did}" or sec_name.startswith(f"mcp_servers.{did}."):
                return True
        return False

    kept_sections = [s for s in sections if not _is_dropped(s[1])]

    # 组装新的 [mcp_servers.<id>] 节
    body: list[str] = []
    if transport == "http":
        body.append(f"url = {_toml_quote(url)}")
    else:
        body.append(f"command = {_toml_quote(command)}")
        body.append(f"args = {_toml_value(args)}")
    if timeout_sec is not None:
        body.append(f"startup_timeout_sec = {timeout_sec}")
    body.append(f"enabled = {'true' if enabled else 'false'}")
    body.append("")

    kept_sections.append((f"[mcp_servers.{mcp_id}]", f"mcp_servers.{mcp_id}", body))

    if env:
        env_body = [f"{_toml_key(k)} = {_toml_quote(v)}" for k, v in env.items()] + [""]
        kept_sections.append((f"[mcp_servers.{mcp_id}.env]", f"mcp_servers.{mcp_id}.env", env_body))

    if headers and transport == "http":
        hd_body = [f"{_toml_key(k)} = {_toml_quote(v)}" for k, v in headers.items()] + [""]
        kept_sections.append((f"[mcp_servers.{mcp_id}.http_headers]", f"mcp_servers.{mcp_id}.http_headers", hd_body))

    final_toml = _assemble_toml(top_lines, kept_sections)
    _write_validated_toml(cfg_path, final_toml, f"mcp_save_{mcp_id}")
    return {"ok": True, "id": mcp_id, "message": f"已保存 MCP 服务：{mcp_id}"}


def import_mcp_from_json(raw_json: str, codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """
    支持直接粘贴标准 Claude / Cursor / Codex 的 mcpServers JSON 一键批量导入：
    1. {"mcpServers": {"github": {"command": "npx", "args": [...], "env": {...}}}}
    2. {"github": {"command": "npx", ...}}
    """
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON 格式无效：{exc}")

    if not isinstance(data, dict) or not data:
        raise ValueError("JSON 必须为非空对象")

    servers_map = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else data
    if not isinstance(servers_map, dict) or not servers_map:
        raise ValueError("未在 JSON 中找到有效的 MCP 服务定义")

    imported: list[str] = []
    for raw_id, spec in servers_map.items():
        if not isinstance(spec, dict):
            continue
        url = str(spec.get("url") or spec.get("serverUrl") or "").strip()
        cmd = str(spec.get("command") or "").strip()
        if not url and not cmd:
            continue
        transport = "http" if (url and not cmd) else "stdio"
        headers = spec.get("headers") if isinstance(spec.get("headers"), dict) else spec.get("http_headers")
        payload = {
            "id": str(raw_id),
            "transport": transport,
            "command": cmd,
            "args": spec.get("args") if isinstance(spec.get("args"), list) else [],
            "url": url,
            "env": spec.get("env") if isinstance(spec.get("env"), dict) else {},
            "http_headers": headers if isinstance(headers, dict) else {},
            "enabled": not bool(spec.get("disabled", False)),
            "startup_timeout_sec": spec.get("startup_timeout_sec") or spec.get("timeout"),
        }
        res = save_mcp_server(payload, codex_dir)
        imported.append(res["id"])

    if not imported:
        raise ValueError("JSON 中未解析到包含 command 或 url 的 MCP 服务")
    return {"ok": True, "imported": imported, "message": f"成功导入 {len(imported)} 个 MCP：{', '.join(imported)}"}


def delete_mcp_server(mcp_id: str, codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """安全删除指定 MCP 服务及其 .env / .http_headers 子节。"""
    cfg_path = codex_dir / "config.toml"
    if not cfg_path.exists():
        raise FileNotFoundError("未找到 ~/.codex/config.toml")

    raw_text = cfg_path.read_text(encoding="utf-8")
    top_lines, sections = _split_toml_sections(raw_text)

    kept = [
        s for s in sections
        if not (s[1] == f"mcp_servers.{mcp_id}" or s[1].startswith(f"mcp_servers.{mcp_id}."))
    ]
    if len(kept) == len(sections):
        raise ValueError(f"未找到 MCP 服务：{mcp_id}")

    final_toml = _assemble_toml(top_lines, kept)
    _write_validated_toml(cfg_path, final_toml, f"mcp_del_{mcp_id}")
    return {"ok": True, "message": f"已删除 MCP 服务：{mcp_id}"}


# ==================== Skills 技能管理 ====================

def _parse_skill_frontmatter(content: str, fallback_name: str) -> tuple[str, str]:
    """轻量解析 SKILL.md 顶部的 YAML frontmatter（name / description），零外部依赖。"""
    name = fallback_name
    desc = ""
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        for ln in lines:
            s = ln.strip().lstrip("#").strip()
            if s:
                desc = s[:180]
                break
        return name, desc

    fm_lines: list[str] = []
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        fm_lines.append(ln)

    idx = 0
    while idx < len(fm_lines):
        ln = fm_lines[idx]
        m = re.match(r"^\s*(name|description)\s*:\s*(.*)$", ln)
        if m:
            key = m.group(1)
            val = m.group(2).strip()
            if val in ("|", ">", "|-", ">-"):
                block: list[str] = []
                idx += 1
                while idx < len(fm_lines) and (fm_lines[idx].startswith((" ", "\t")) or fm_lines[idx].strip() == ""):
                    block.append(fm_lines[idx].strip())
                    idx += 1
                val = " ".join(x for x in block if x).strip()
                if key == "name" and val:
                    name = val
                elif key == "description":
                    desc = val
                continue
            else:
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                if key == "name" and val:
                    name = val
                elif key == "description":
                    desc = val
        idx += 1

    return name, desc


def _slugify_skill_dir(raw: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(raw or "").strip().lower()).strip("-")
    if not slug or slug in (".system", "system", ".disabled"):
        raise ValueError("技能目录名无效（请使用字母、数字或连字符，且不能为保留名）")
    return slug


def list_skills(codex_dir: Path = CODEX_DIR) -> list[dict[str, Any]]:
    """扫描 ~/.codex/skills（含 .system 系统内置）及 ~/.codex/skills_disabled 中的全部技能。"""
    skills_root = codex_dir / "skills"
    disabled_root = codex_dir / SKILLS_DISABLED_DIRNAME
    results: list[dict[str, Any]] = []

    def _scan_dir(base_dir: Path, is_system: bool, enabled: bool) -> None:
        if not base_dir.exists():
            return
        for entry in sorted(base_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir():
                continue
            if not is_system and entry.name.startswith("."):
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.exists():
                continue
            try:
                content = skill_md.read_text(encoding="utf-8", errors="replace")
            except Exception:
                content = ""
            title, desc = _parse_skill_frontmatter(content, entry.name)
            extra_files = sum(1 for p in entry.rglob("*") if p.is_file() and p != skill_md)
            results.append({
                "id": f"{'sys' if is_system else 'usr'}:{entry.name}",
                "folder": entry.name,
                "name": title,
                "description": desc or "（未填写技能描述）",
                "is_system": is_system,
                "enabled": enabled,
                "path": str(entry),
                "skill_md_path": str(skill_md),
                "extra_files": extra_files,
            })

    _scan_dir(skills_root, is_system=False, enabled=True)
    _scan_dir(disabled_root, is_system=False, enabled=False)
    _scan_dir(skills_root / ".system", is_system=True, enabled=True)

    # 排序：用户已启用 -> 用户已停用 -> 系统内置
    results.sort(key=lambda x: (2 if x["is_system"] else (0 if x["enabled"] else 1), x["name"].lower()))
    return results


def read_skill_content(folder: str, is_system: bool = False, enabled: bool = True, codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """读取指定技能的 SKILL.md 全文。"""
    base = (codex_dir / "skills" / ".system") if is_system else (
        (codex_dir / "skills") if enabled else (codex_dir / SKILLS_DISABLED_DIRNAME)
    )
    target = base / folder / "SKILL.md"
    if not target.exists():
        raise FileNotFoundError(f"未找到技能文件：{target}")
    content = target.read_text(encoding="utf-8", errors="replace")
    name, desc = _parse_skill_frontmatter(content, folder)
    return {
        "ok": True,
        "folder": folder,
        "name": name,
        "description": desc,
        "is_system": is_system,
        "enabled": enabled,
        "path": str(target.parent),
        "content": content,
    }


def toggle_skill(folder: str, enabled: bool, codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """通过无损移动目录启停用户技能（~/.codex/skills <-> ~/.codex/skills_disabled）。"""
    safe_folder = _slugify_skill_dir(folder)
    active_dir = codex_dir / "skills" / safe_folder
    disabled_dir = codex_dir / SKILLS_DISABLED_DIRNAME / safe_folder

    if enabled:
        if active_dir.exists():
            return {"ok": True, "message": f"技能 {safe_folder} 已处于启用状态"}
        if not disabled_dir.exists():
            raise FileNotFoundError(f"未找到已停用的技能：{safe_folder}")
        active_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(disabled_dir), str(active_dir))
        return {"ok": True, "message": f"已启用技能：{safe_folder}"}
    else:
        if disabled_dir.exists():
            return {"ok": True, "message": f"技能 {safe_folder} 已处于停用状态"}
        if not active_dir.exists():
            raise FileNotFoundError(f"未找到技能：{safe_folder}")
        disabled_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(active_dir), str(disabled_dir))
        return {"ok": True, "message": f"已停用技能：{safe_folder}"}


def save_skill(payload: dict[str, Any], codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """
    新建或更新用户技能：
    - 若传入 raw_content（编辑全文模式），直接保存 SKILL.md；
    - 否则按 name + description + instructions 自动组装规范 YAML frontmatter 的 SKILL.md。
    """
    is_new = bool(payload.get("is_new", False))
    enabled = bool(payload.get("enabled", True))
    folder_raw = str(payload.get("folder") or payload.get("name") or "").strip()
    folder = _slugify_skill_dir(folder_raw)

    base = (codex_dir / "skills") if enabled else (codex_dir / SKILLS_DISABLED_DIRNAME)
    target_dir = base / folder
    if is_new and (
        (codex_dir / "skills" / folder).exists()
        or (codex_dir / SKILLS_DISABLED_DIRNAME / folder).exists()
    ):
        raise ValueError(f"技能目录 {folder} 已存在，请更换名称或直接编辑")

    raw_content = payload.get("content")
    if isinstance(raw_content, str) and raw_content.strip():
        final_md = raw_content.rstrip() + "\n"
    else:
        name = str(payload.get("name") or folder).strip()
        desc = str(payload.get("description") or "").strip()
        body = str(payload.get("instructions") or "").strip()
        if not desc:
            raise ValueError("请填写技能描述（决定 Codex 何时自动触发该技能）")
        safe_desc = desc.replace('"', '\\"')
        final_md = f'---\nname: {name}\ndescription: "{safe_desc}"\n---\n\n{body or "# 使用说明"}\n'

    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "SKILL.md").write_text(final_md, encoding="utf-8")
    return {"ok": True, "folder": folder, "message": f"已保存技能：{folder}"}


def import_skill_from_path(src_path: Path, codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """支持导入本地技能目录（含 SKILL.md）或单个 SKILL.md 文件到 ~/.codex/skills/。"""
    src = Path(src_path)
    if not src.exists():
        raise FileNotFoundError(f"路径不存在：{src}")

    if src.is_file():
        if src.name.lower() != "skill.md" and src.suffix.lower() != ".md":
            raise ValueError("请选择 SKILL.md 文件或包含 SKILL.md 的技能文件夹")
        content = src.read_text(encoding="utf-8", errors="replace")
        fallback = src.parent.name if src.name.lower() == "skill.md" else src.stem
        name, _ = _parse_skill_frontmatter(content, fallback)
        folder = _slugify_skill_dir(name or fallback)
        dst_dir = codex_dir / "skills" / folder
        dst_dir.mkdir(parents=True, exist_ok=True)
        (dst_dir / "SKILL.md").write_text(content, encoding="utf-8")
        return {"ok": True, "folder": folder, "message": f"已导入技能：{folder}"}

    # 目录导入
    skill_md = src / "SKILL.md"
    if not skill_md.exists():
        raise ValueError("所选文件夹内未找到 SKILL.md，请确认选择了正确的技能目录")
    folder = _slugify_skill_dir(src.name)
    dst_dir = codex_dir / "skills" / folder
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src, dst_dir)
    return {"ok": True, "folder": folder, "message": f"已导入技能目录：{folder}"}


def delete_skill(folder: str, enabled: bool = True, codex_dir: Path = CODEX_DIR) -> dict[str, Any]:
    """删除用户自定义技能（严禁删除 .system 系统内置技能）。"""
    safe_folder = _slugify_skill_dir(folder)
    base = (codex_dir / "skills") if enabled else (codex_dir / SKILLS_DISABLED_DIRNAME)
    target = base / safe_folder
    if not target.exists():
        raise FileNotFoundError(f"未找到技能：{safe_folder}")
    shutil.rmtree(target)
    return {"ok": True, "message": f"已删除技能：{safe_folder}"}
