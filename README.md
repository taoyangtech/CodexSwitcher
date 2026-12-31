# <img src="assets/icon.png" width="34" align="absmiddle" alt="Codex Switcher" /> Codex Switcher

<p align="left">
  <a href="https://github.com/taoyangtech/CodexSwitcher/releases/latest">
    <img src="https://img.shields.io/github/v/release/taoyangtech/CodexSwitcher?display_name=tag&style=flat-square&color=10b981" alt="Latest Release" />
  </a>
  <img src="https://img.shields.io/badge/Platform-Windows%20x64-3b82f6?style=flat-square" alt="Windows x64" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square" alt="Python 3.11+" />
  <a href="LICENSE">
    <img src="https://img.shields.io/github/license/taoyangtech/CodexSwitcher?style=flat-square" alt="MIT License" />
  </a>
</p>

一款面向 **OpenAI Codex（桌面版 & CLI）** 的现代化 Windows 桌面切换与加速工具：支持多官方 ChatGPT 账号实时额度监控、原生高速中转站一键切换（WebSocket 长连接复用 + `fast/priority` 加速通道 + 保留全部历史旧会话）、MCP & Skills 扩展管理，以及近 7 日 Token 与缓存命中率可视化看板。

## 界面预览

| 官方账号工作台（Obsidian 暗夜） | 中转站体检与模型选择（Porcelain 亮色） |
| :---: | :---: |
| ![官方账号工作台暗夜主题](docs/preview-dark.png) | ![中转站工作台亮色主题](docs/preview-light.png) |

![近 7 日用量与双饼图看板](docs/preview-analytics.png)

---

## 核心特性

- **三栏极简桌面工作区（Obsidian 暗夜 / Porcelain 亮色双主题）**
  - 左极简图标导航轨 + 中主列表栏 + 右 Bento 工作画布，统一线性 SVG 图标与等宽数字排版，支持暗色 / 亮色一键切换与持久化记忆。
  - 支持 `Ctrl+S` 快捷保存、`Esc` 关闭弹窗以及表单未保存修改提醒，防误操作丢失配置。
- **多官方账号管理与后台自动监控**
  - 支持直接通过 **浏览器 OAuth 登录**（隔离 `CODEX_HOME`，不干扰当前会话）、选择本地 `auth.json` 或粘贴 JSON 导入官方账号。
  - 实时并发拉取每个官方账号的 **5h 窗口 / 7d 周窗口剩余额度**（SVG 环形仪表盘 + 进度条内置重置倒计时，满额自动隐藏冗余时间），Token 过期（401）自动静默续期并回写保鲜。
  - 内置 **后台自动监控**（默认每 5 分钟静默并发刷新全部官方额度与中转余额，可在「偏好设置」自由调整 `关闭 / 2 / 5 / 10 / 30 分钟`），静默更新不打断表单编辑。
- **中转站原生满血加速、余额查询与协议体检**
  - 默认提供 **原生兼容模式**（`model_provider = "openai"` + `openai_base_url` + `auth.json`），100% 保留全部 `openai` 历史旧会话，原生启用 **WebSocket 长连接复用 + `fast/priority` 高速通道**；亦支持 **独立 Provider 模式**。
  - Cursor / Cherry Studio 风格分组折叠模型选择器（`对话 / 已选 / 全部` 标签 + 关键字筛选 + 置顶默认模型），自动生成 `model_catalog_json`。
  - 内置标准 OpenAI / OneAPI / NewAPI **中转余额查询**与四宫格协议/吞吐体检（延迟、WS 101 握手、Priority 透传、首字耗时与 tok/s）。
  - 提供折叠式 **「高级参数」**（`model_context_window`、`model_auto_compact_token_limit`、`model_reasoning_summary`），严格无损修改 `~/.codex/config.toml`（写入前自动滚动备份并 `tomllib` 校验），**绝不触碰原有 `[mcp_servers.*]` 配置**。
- **偏好设置、Priority 本地转发与原生系统托盘**
  - 所有全局选项统一收敛在独立 **「偏好设置」** 页，保持顶部状态栏极简清爽：
    - **全局 Priority 转发**：零依赖本机 WebSocket/HTTP 透明转发（解决 Codex Desktop 在 `ApiKey` 模式下覆盖 `service_tier` 的问题）。
    - **切号自动重启 Codex 桌面版**：先安全关闭 Codex → 原子写入配置 → 自动重启，避免旧进程退出覆盖凭据。
    - **单实例防多开 + 原生 Win32 系统托盘**：纯 `ctypes` 零依赖实现，支持 `TaskbarCreated` 自动恢复托盘图标、托盘右键快捷切换全部账号/中转站（附实时额度与余额）以及重启 Codex。
- **MCP 与 Skills 扩展管理**
  - **MCP 服务管理**：无损读写 `~/.codex/config.toml` 的 `[mcp_servers.*]` 配置（含 `.env` / `.http_headers` 子表），支持一键启停、STDIO/HTTP 表单编辑、粘贴标准 `mcpServers` JSON 一键批量导入，并保护系统内置服务。
  - **Skills 技能管理**：统一管理 `~/.codex/skills`（含 `.system` 系统内置）与停用目录 `~/.codex/skills_disabled`，支持无损启停、在线新建/编辑 `SKILL.md` 及导入本地技能。
- **近 7 日 Token 与缓存命中率 Bento 看板**
  - 直接解析本地 `~/.codex/sessions/YYYY/MM/DD/*.jsonl` 会话记录，展示今日/近 7 日 Token 总量与缓存命中率、7 日高对比度 SVG 柱线趋势图（支持 Token 量 / 请求次数切换）以及「Token 构成分布」「分模型用量占比」双环形饼图。
- **一键打包备份 / 跨机迁移与自动更新**
  - 支持将全部配置与官方账号凭据打包导出为 `.zip`（或一键导入还原），换机零成本。
  - 启动后台静默检测 GitHub 最新 Release（零 API 限流，自动兼容系统代理与直连回退），支持一键下载最新 x64 安装包自动升级。

---

## 安装与使用

### 方式一：下载 Windows x64 安装包（推荐）
前往本仓库 [**Releases**](https://github.com/taoyangtech/CodexSwitcher/releases/latest) 页面下载：
- `CodexSwitcher-vX.X.X-win-x64-setup.exe`：标准 Windows x64 安装程序（支持自选目录、桌面快捷方式与干净卸载）。
- `CodexSwitcher-vX.X.X-win-x64-portable.zip`：免安装绿色版，解压后双击 `CodexSwitcher.exe` 即可运行。

> **安装提示**：
> - 用户配置与账号凭据保存在 `%APPDATA%\CodexSwitcher\`，卸载或升级版本不会丢失个人数据。
> - 因开源安装程序未购买商业代码签名证书，Windows 首次运行可能提示「Windows 已保护你的电脑」，点击 **更多信息 → 仍要运行** 即可。
> - 运行依赖 Windows 10/11 自带的 Microsoft Edge WebView2 运行时。

### 方式二：从源码运行（Python 3.11+）
```bash
git clone https://github.com/taoyangtech/CodexSwitcher.git
cd CodexSwitcher
pip install -r requirements.txt
python app.py
```

---

## 本地打包与自动发布 Release

### 本地构建 x64 可执行程序 / 安装包
```bash
pip install -r requirements.txt pyinstaller
build_local.bat 1.6.2
```
- 若本机已安装 [Inno Setup 6](https://jrsoftware.org/isinfo.php)（可用 `winget install JRSoftware.InnoSetup` 安装），`build_local.bat` 会自动在 `Output/` 生成安装程序与免安装绿色版 `.zip`。

### GitHub Actions 云端自动构建 Release
本项目已内置 `.github/workflows/release.yml`（`windows-latest` x64 环境）。推送版本标签即可自动编译并发布安装包到 GitHub Releases：

```bash
git tag v1.6.2
git push origin v1.6.2
```

## 隐私与安全说明

- 所有账号凭据、API Key 与配置文件仅存储在用户本机，不上传任何第三方服务器。
- `.gitignore` 已默认排除 `profiles.json`、`accounts/`、`catalogs/`、`backups/` 及日志文件，二次开发提交代码时无需担心误传密钥。

## License

[MIT](LICENSE)
