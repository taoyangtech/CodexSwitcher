# Codex Switcher

一款面向 **OpenAI Codex（桌面版 & CLI）** 的现代化 Windows 桌面切换与加速工具：支持多官方 ChatGPT 账号实时额度监控、原生高速中转站一键切换（自动启用 WebSocket 长连接复用 + `fast/priority` 加速通道 + 保留全部历史旧会话）、以及多模型勾选与实时筛选。

## 核心特性

- **多官方账号管理与实时额度监控**
  - 支持直接通过 **浏览器 OAuth 登录**（隔离 `CODEX_HOME`，不干扰当前会话）、选择本地 `auth.json` 文件或粘贴 JSON 添加官方账号。
  - 实时并发查询每个官方账号的 **5 小时窗口 / 7 天周窗口剩余额度**与重置倒计时，遇到 Token 过期（401）自动静默续期并回写保鲜。
- **中转站原生满血加速（告别操控电脑卡顿）**
  - 默认提供 **原生兼容模式**（`model_provider = "openai"` + `openai_base_url` + `auth.json`），100% 保留全部 `openai` 历史旧会话，自动启用原生 **WebSocket 长连接复用 + `prewarm` 后台预热 + `fast/priority` 高速通道**。
  - **可选「桌面端强制 Priority 加速转发」**：内置零依赖本机 WebSocket/HTTP 透明转发守护进程，解决 Codex Desktop 桌面版在 `ApiKey` 模式下主动覆盖 `service_tier = "default"` 的问题，不拖慢响应流且在界面实时展示已注入次数。
  - 也支持 **独立 Provider 模式**（自动强开 `wire_api = "responses"` 与 `supports_websockets = true`）。
  - 严格无损修改 `~/.codex/config.toml`（写入前自动备份并用 `tomllib` 强校验），**绝不触碰用户原有的 `[mcp_servers.*]`、项目与插件配置**。
- **多模型勾选、实时筛选与自动目录生成**
  - 支持一键拉取中转站 `/v1/models`，输入关键字即时过滤，多选勾选启用模型并点 `★` 设为默认主模型，自动生成 Codex 原生兼容的 `model_catalog_json`。
- **内置协议与吞吐体检**
  - 四宫格仪表盘实测接口延迟、Cloudflare 边缘节点、WebSocket `101` 长连接支持、`priority` 通道透传状态与真实输出速率（`tok/s`）。
- **自动检测更新与一键升级**
  - 启动后台静默检测 GitHub 最新版本（点击左上角版本号亦可手动检查），发现新版本后直接展示中文更新日志并支持一键下载最新 x64 安装包自动升级。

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
