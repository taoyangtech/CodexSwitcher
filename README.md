# Codex Switcher

一款面向 **OpenAI Codex（桌面版 & CLI）** 的现代化 Windows 桌面切换与加速工具：支持多官方 ChatGPT 账号实时额度监控、原生高速中转站一键切换（自动启用 WebSocket 长连接复用 + `fast/priority` 加速通道 + 保留全部历史旧会话）、以及多模型勾选与实时筛选。

## 核心特性

- **全新三栏极简桌面界面（Obsidian 暗夜 / Porcelain 亮色双主题）**
  - 采用三栏现代桌面工作区（左极简图标导航轨 + 主列表栏 + 右侧 Bento 工作画布），零冗余装饰、等宽数字对齐，支持一键切换暗色 / 亮色主题并持久化保存。
- **多官方账号管理与实时环形额度监控**
  - 支持直接通过 **浏览器 OAuth 登录**（隔离 `CODEX_HOME`，不干扰当前会话）、选择本地 `auth.json` 文件或粘贴 JSON 添加官方账号。
  - 实时并发查询每个官方账号的 **5 小时窗口 / 7 天周窗口剩余额度**（SVG 环形仪表盘 + 重置倒计时），Token 过期（401）自动静默续期并回写保鲜；当前官方账号 5h 余量低于 10% 或触顶时主动预警。
- **全局控制条：统一管理 Priority 转发、原子自动重启与系统托盘**
  - **全局 Priority 转发**：顶部一键总开关，统一控制中转站是否经由零依赖本机 WebSocket/HTTP 透明转发（解决 Codex Desktop 在 `ApiKey` 模式下覆盖 `service_tier = "default"` 的问题）；关机前顺手关闭即可自动恢复当前中转站直连并停掉本地转发进程。
  - **切换自动重启（原子防覆盖）**：开启后切换账号/中转站会自动「先安全关闭 Codex 桌面版 → 原子写入 `config.toml` 与 `auth.json` → 自动拉起 Codex」，防止旧进程退出回写覆盖新配置。
  - **单实例防多开 + 原生 Win32 系统托盘**：零外部依赖纯 `ctypes` 实现；再次启动自动置顶唤醒原窗口，支持关闭窗口缩至托盘、左键唤起以及右键动态快捷切换全部账号与中转站。
- **中转站原生满血加速、余额查询与协议体检**
  - 默认提供 **原生兼容模式**（`model_provider = "openai"` + `openai_base_url` + `auth.json`），100% 保留全部 `openai` 历史旧会话，自动启用原生 **WebSocket 长连接复用 + `prewarm` 后台预热 + `fast/priority` 高速通道**；亦支持 **独立 Provider 模式**。
  - 支持一键拉取中转站 `/v1/models`、输入关键字即时过滤、多选模型并自动生成 `model_catalog_json`；内置标准 OpenAI / OneAPI / NewAPI **中转余额查询**与四宫格协议/吞吐体检仪表盘。
  - 提供折叠式 **「高级参数」**（`model_context_window`、`model_auto_compact_token_limit`、`model_reasoning_summary`），严格无损修改 `~/.codex/config.toml`（写入前自动备份并 `tomllib` 校验），**绝不触碰用户原有的 `[mcp_servers.*]` 配置**。
- **MCP 与 Skills 扩展管理**
  - **MCP 服务管理**：无损读写 `~/.codex/config.toml` 的 `[mcp_servers.*]` 配置（含 `.env` / `.http_headers` 子表），支持一键启停（`enabled`）、表单增改（STDIO 命令 / HTTP 远程）、粘贴标准 `mcpServers` JSON 一键批量导入，并自动保护系统内置服务。
  - **Skills 技能管理**：统一扫描 `~/.codex/skills`（含 `.system` 系统内置）与停用目录 `~/.codex/skills_disabled`，支持用户技能无损启停、在线新建/编辑 `SKILL.md`、一键导入本地技能目录或文件。
- **近 7 日 Token 与缓存命中率 Bento 看板**
  - 直接解析本地 `~/.codex/sessions/YYYY/MM/DD/*.jsonl` 会话记录，展示今日/近 7 日 Token 总量、缓存命中率、7 日 SVG 柱线趋势图（支持 Token/请求次数切换）以及「Token 构成分布」「分模型占比」双环形饼状图。
- **一键打包备份 / 跨机迁移与自动检测更新**
  - 支持将全部配置、官方账号凭据打包导出为 `.zip`（或从 `.zip` 一键导入还原），换机零成本。
  - 启动后台静默检测 GitHub 最新版本（零 API 限流），支持一键下载最新 x64 安装包自动升级。

---

## 安装与使用

### 方式一：下载 Windows x64 安装包（推荐）
前往本仓库 **Releases** 页面下载：
- `CodexSwitcher-vX.X.X-win-x64-setup.exe`：标准 Windows x64 安装程序（支持自选目录、桌面快捷方式与干净卸载）。
- `CodexSwitcher-vX.X.X-win-x64-portable.zip`：免安装绿色版，解压后双击 `CodexSwitcher.exe` 即可运行。

> **安装提示**：
> - 用户配置与账号凭据保存在 `%APPDATA%\CodexSwitcher\`，卸载或升级版本不会丢失个人数据。
> - 因开源安装程序未购买商业代码签名证书，Windows 首次运行可能提示「Windows 已保护你的电脑」，点击 **更多信息 → 仍要运行** 即可。
> - 运行需要 Windows 10/11 自带的 Microsoft Edge WebView2 运行时（极少数精简版老系统若缺失可从微软官网安装）。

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
build_local.bat 1.0.0
```
- 若本机已安装 [Inno Setup 6](https://jrsoftware.org/isinfo.php)（可用 `winget install JRSoftware.InnoSetup` 安装），`build_local.bat` 会自动在 `Output/` 生成 `CodexSwitcher-v1.0.0-win-x64-setup.exe` 安装包与绿色版 `.zip`。

### GitHub Actions 云端自动构建 Release
本项目已内置 `.github/workflows/release.yml`（使用预装 Inno Setup 的 `windows-latest` x64 环境）。推送版本标签即可自动编译并发布安装包到 GitHub Releases：

```bash
git tag v1.0.0
git push origin v1.0.0
```

## 隐私与安全说明

- 所有账号凭据、API Key 与配置文件仅存储在用户本机，不上传任何第三方服务器。
- `.gitignore` 已默认排除 `profiles.json`、`accounts/`、`catalogs/`、`backups/` 及日志文件，二次开发提交代码时无需担心误传密钥。

## License

[MIT](LICENSE)
