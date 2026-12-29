# -*- coding: utf-8 -*-
"""
Codex Switcher 轻量本地 WebSocket + HTTP/SSE 透明加速转发引擎（local_proxy.py）

核心职责：
- 解决 OpenAI Codex Desktop（Electron 桌面端）在 ApiKey 模式下主动向 thread/start 下发
  `service_tier: "default"` 覆盖 config.toml 中 `service_tier = "fast"` 的问题。
- 监听本机 127.0.0.1:<port>，以原生全双工 WebSocket / HTTP 流式透传对接上游中转站：
  * 下游 -> 上游：仅对 `response.create`（WebSocket 文本帧或 HTTP POST JSON）按配置注入
    `service_tier`（如 `"priority"`），完整支持 RFC 6455 分片帧与 gzip 请求体。
  * 上游 -> 下游：纯原始字节流管道零解析直通，流式输出无额外缓冲延迟。
- 零第三方依赖（仅使用 Python 标准库 asyncio / ssl / gzip / struct / json）。
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import os
import secrets
import signal
import ssl
import struct
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = 18765


def _resolve_state_file(data_dir: Path) -> Path:
    return data_dir / "proxy_state.json"


def load_proxy_state(data_dir: Path) -> dict[str, Any]:
    path = _resolve_state_file(data_dir)
    if not path.exists():
        return {
            "enabled": False,
            "port": DEFAULT_PROXY_PORT,
            "upstream_base_url": "",
            "force_service_tier": "priority",
        }
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "enabled": False,
            "port": DEFAULT_PROXY_PORT,
            "upstream_base_url": "",
            "force_service_tier": "priority",
        }


def save_proxy_state(data_dir: Path, state: dict[str, Any]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = _resolve_state_file(data_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _detect_http_proxy_for_host(target_host: str, scheme: str) -> tuple[str, int] | None:
    """读取环境变量或 Windows 系统 HTTP 代理（若已开启且目标未在绕过列表中）。"""
    proxies = urllib.request.getproxies()
    raw = proxies.get(scheme) or proxies.get("https") or proxies.get("http")
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    # 检查是否命中本机或 NO_PROXY
    if target_host in ("127.0.0.1", "localhost", "::1"):
        return None
    no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    for item in no_proxy.split(","):
        pat = item.strip().lower()
        if pat and (target_host.lower() == pat or target_host.lower().endswith("." + pat.lstrip("."))):
            return None
    return parsed.hostname, (parsed.port or 8080)


async def _open_upstream_connection(
    host: str,
    port: int,
    use_tls: bool,
    timeout: float = 20.0,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """建立到上游中转站的 TCP/TLS 连接（自动兼容直连、TUN 虚拟网卡及 HTTP CONNECT 系统代理）。"""
    ssl_ctx = ssl.create_default_context() if use_tls else None
    scheme = "https" if use_tls else "http"
    proxy = _detect_http_proxy_for_host(host, scheme)

    if proxy and use_tls:
        p_host, p_port = proxy
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(p_host, p_port), timeout=timeout
            )
            connect_req = (
                f"CONNECT {host}:{port} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Proxy-Connection: Keep-Alive\r\n\r\n"
            ).encode("ascii")
            writer.write(connect_req)
            await writer.drain()
            resp_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=timeout)
            first_line = resp_head.split(b"\r\n", 1)[0]
            if b" 200 " not in first_line:
                writer.close()
                raise ConnectionError(f"HTTP CONNECT failed: {first_line!r}")
            await asyncio.wait_for(
                writer.start_tls(ssl_ctx, server_hostname=host), timeout=timeout
            )
            return reader, writer
        except Exception:
            # 代理不可用时自动回退直连（适配 TUN 模式）
            pass

    return await asyncio.wait_for(
        asyncio.open_connection(
            host,
            port,
            ssl=ssl_ctx,
            server_hostname=host if use_tls else None,
        ),
        timeout=timeout,
    )


def _build_ws_frame(opcode: int, payload: bytes, masked: bool = True, fin: bool = True) -> bytes:
    """按 RFC 6455 封装单帧 WebSocket 数据（客户端发往服务端必须带 4 字节 mask）。"""
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    n = len(payload)
    mask_bit = 0x80 if masked else 0x00
    header = bytearray([b0])
    if n < 126:
        header.append(mask_bit | n)
    elif n < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", n))

    if masked:
        mask_key = secrets.token_bytes(4)
        header.extend(mask_key)
        # 快速按 4 字节掩码（对大上下文仍保持毫秒级）
        m0, m1, m2, m3 = mask_key
        buf = bytearray(payload)
        for i in range(0, n, 4):
            buf[i] ^= m0
            if i + 1 < n:
                buf[i + 1] ^= m1
            if i + 2 < n:
                buf[i + 2] ^= m2
            if i + 3 < n:
                buf[i + 3] ^= m3
        return bytes(header) + bytes(buf)
    return bytes(header) + payload


async def _read_ws_frame(reader: asyncio.StreamReader) -> tuple[bool, int, bytes] | None:
    """读取单个 RFC 6455 WebSocket 帧，返回 (fin, opcode, unmasked_payload)。"""
    try:
        hdr = await reader.readexactly(2)
    except asyncio.IncompleteReadError:
        return None
    b0, b1 = hdr[0], hdr[1]
    fin = (b0 & 0x80) != 0
    opcode = b0 & 0x0F
    masked = (b1 & 0x80) != 0
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    mask_key = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(length) if length > 0 else b""
    if masked and length > 0:
        m0, m1, m2, m3 = mask_key
        buf = bytearray(payload)
        for i in range(0, length, 4):
            buf[i] ^= m0
            if i + 1 < length:
                buf[i + 1] ^= m1
            if i + 2 < length:
                buf[i + 2] ^= m2
            if i + 3 < length:
                buf[i + 3] ^= m3
        payload = bytes(buf)
    return fin, opcode, payload


def _rewrite_json_service_tier(raw_bytes: bytes, force_tier: str) -> tuple[bytes, bool]:
    """
    若载荷是 JSON 且属于 response.create 或 POST /responses 请求，注入目标 service_tier。
    返回 (处理后的字节, 是否实际执行了改写)。
    """
    if not force_tier or force_tier == "default":
        return raw_bytes, False
    # 快速预筛，避免对无关大消息做无谓 JSON 解析
    if b'"model"' not in raw_bytes and b'"response.create"' not in raw_bytes:
        return raw_bytes, False
    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return raw_bytes, False
    if not isinstance(obj, dict):
        return raw_bytes, False

    is_ws_create = obj.get("type") == "response.create"
    is_http_responses = ("model" in obj) and ("input" in obj or "messages" in obj)
    if not (is_ws_create or is_http_responses):
        return raw_bytes, False

    if obj.get("service_tier") == force_tier:
        return raw_bytes, False

    obj["service_tier"] = force_tier
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), True


async def _pipe_raw(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """零解析全速原始字节流管道（用于响应流和 SSE，不引入任何缓冲延迟）。"""
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def _rewrite_target_path(req_path: str, upstream_base_path: str) -> str:
    """
    将本地请求路径（如 /v1/responses 或 /responses）平滑映射到上游 Base URL 路径。
    """
    up = upstream_base_path.rstrip("/")
    if not up:
        return req_path
    # 避免重复拼出 /v1/v1/responses
    if up.endswith("/v1") and req_path.startswith("/v1/"):
        return up + req_path[3:]
    if up.endswith("/v1") and req_path == "/v1":
        return up
    if req_path.startswith(up + "/") or req_path == up:
        return req_path
    return up + (req_path if req_path.startswith("/") else "/" + req_path)


class LocalAcceleratorProxy:
    """常驻轻量本地转发服务器。"""

    def __init__(self, data_dir: Path, host: str = DEFAULT_PROXY_HOST, port: int = DEFAULT_PROXY_PORT) -> None:
        self.data_dir = data_dir
        self.host = host
        self.port = port
        self.started_at = time.time()
        self.rewritten_count = 0
        self.total_ws_sessions = 0
        self.total_http_requests = 0
        self._server: asyncio.AbstractServer | None = None

    def _current_target(self) -> tuple[str, str]:
        st = load_proxy_state(self.data_dir)
        upstream = str(st.get("upstream_base_url") or "").strip().rstrip("/")
        tier = str(st.get("force_service_tier") or "priority").strip()
        if tier == "fast":
            tier = "priority"
        return upstream, tier

    async def _send_json_response(
        self, writer: asyncio.StreamWriter, status_code: int, status_text: str, payload: dict[str, Any]
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        resp = (
            f"HTTP/1.1 {status_code} {status_text}\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(resp)
        await writer.drain()

    async def _read_http_body(
        self, reader: asyncio.StreamReader, headers_lower: dict[str, str]
    ) -> bytes:
        te = headers_lower.get("transfer-encoding", "").lower()
        if "chunked" in te:
            chunks = bytearray()
            while True:
                line = await reader.readuntil(b"\r\n")
                size_str = line.split(b";", 1)[0].strip()
                size = int(size_str, 16)
                if size == 0:
                    await reader.readuntil(b"\r\n")
                    break
                chunks.extend(await reader.readexactly(size))
                await reader.readexactly(2)  # \r\n
            return bytes(chunks)

        cl = headers_lower.get("content-length")
        if cl and cl.isdigit():
            length = int(cl)
            return await reader.readexactly(length) if length > 0 else b""
        return b""

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
            except Exception:
                writer.close()
                return

            head_text = raw_head.decode("iso-8859-1")
            lines = head_text.split("\r\n")
            if not lines or not lines[0]:
                writer.close()
                return

            req_parts = lines[0].split(" ")
            if len(req_parts) < 3:
                writer.close()
                return
            method, req_target, http_ver = req_parts[0], req_parts[1], req_parts[2]

            headers_list: list[tuple[str, str]] = []
            headers_lower: dict[str, str] = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers_list.append((k.strip(), v.strip()))
                    headers_lower[k.strip().lower()] = v.strip()

            # 内置健康检查与实时统计端点
            if method == "GET" and req_target.startswith("/__switcher_health"):
                upstream, tier = self._current_target()
                await self._send_json_response(
                    writer,
                    200,
                    "OK",
                    {
                        "ok": True,
                        "pid": os.getpid(),
                        "port": self.port,
                        "upstream": upstream,
                        "force_service_tier": tier,
                        "rewritten_count": self.rewritten_count,
                        "ws_sessions": self.total_ws_sessions,
                        "http_requests": self.total_http_requests,
                        "uptime_s": round(time.time() - self.started_at, 1),
                    },
                )
                writer.close()
                return

            if method == "POST" and req_target.startswith("/__switcher_shutdown"):
                await self._send_json_response(writer, 200, "OK", {"ok": True, "stopping": True})
                writer.close()
                if self._server:
                    self._server.close()
                return

            upstream_base, force_tier = self._current_target()
            if not upstream_base:
                await self._send_json_response(
                    writer, 503, "Service Unavailable", {"error": "No upstream_base_url configured"}
                )
                writer.close()
                return

            parsed_up = urllib.parse.urlparse(upstream_base)
            up_host = parsed_up.hostname or ""
            use_tls = parsed_up.scheme == "https"
            up_port = parsed_up.port or (443 if use_tls else 80)
            up_netloc = parsed_up.netloc

            # 分离 path 与 query
            if "?" in req_target:
                req_path, req_query = req_target.split("?", 1)
                mapped_target = _rewrite_target_path(req_path, parsed_up.path) + "?" + req_query
            else:
                mapped_target = _rewrite_target_path(req_target, parsed_up.path)

            is_ws = headers_lower.get("upgrade", "").lower() == "websocket"

            if is_ws:
                await self._handle_websocket(
                    reader, writer, mapped_target, headers_list, up_host, up_port, up_netloc, use_tls, force_tier
                )
            else:
                await self._handle_http(
                    reader,
                    writer,
                    method,
                    mapped_target,
                    http_ver,
                    headers_list,
                    headers_lower,
                    up_host,
                    up_port,
                    up_netloc,
                    use_tls,
                    force_tier,
                )
        except Exception:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle_websocket(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        mapped_target: str,
        headers_list: list[tuple[str, str]],
        up_host: str,
        up_port: int,
        up_netloc: str,
        use_tls: bool,
        force_tier: str,
    ) -> None:
        self.total_ws_sessions += 1
        up_reader, up_writer = await _open_upstream_connection(up_host, up_port, use_tls)

        # 转发 WebSocket 握手头（仅重写 Host，保留所有 Auth / OpenAI-Beta / x-codex-* 头）
        req_lines = [f"GET {mapped_target} HTTP/1.1", f"Host: {up_netloc}"]
        for k, v in headers_list:
            if k.lower() == "host":
                continue
            req_lines.append(f"{k}: {v}")
        up_writer.write(("\r\n".join(req_lines) + "\r\n\r\n").encode("iso-8859-1"))
        await up_writer.drain()

        # 读取上游握手响应头并原样回传客户端
        up_resp_head = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), timeout=20.0)
        client_writer.write(up_resp_head)
        await client_writer.drain()

        first_line = up_resp_head.split(b"\r\n", 1)[0]
        if b" 101 " not in first_line:
            # 握手未升级（例如上游返回 400/404/426），透传剩余错误体后关闭
            await _pipe_raw(up_reader, client_writer)
            up_writer.close()
            return

        # 双向全双工 WebSocket 转发
        async def client_to_upstream() -> None:
            frag_opcode: int | None = None
            frag_buf = bytearray()
            try:
                while True:
                    frame = await _read_ws_frame(client_reader)
                    if frame is None:
                        break
                    fin, opcode, payload = frame

                    # 控制帧（Close=8, Ping=9, Pong=10）直接转发，不打断分片
                    if opcode >= 8:
                        up_writer.write(_build_ws_frame(opcode, payload, masked=True, fin=True))
                        await up_writer.drain()
                        if opcode == 8:
                            break
                        continue

                    # 处理可能分片的大文本消息
                    if opcode != 0 and not fin:
                        frag_opcode = opcode
                        frag_buf = bytearray(payload)
                        continue
                    if opcode == 0:
                        frag_buf.extend(payload)
                        if not fin:
                            continue
                        opcode = frag_opcode if frag_opcode is not None else 1
                        payload = bytes(frag_buf)
                        frag_opcode = None
                        frag_buf = bytearray()

                    # 仅对 Text 帧注入 service_tier
                    if opcode == 1:
                        _, live_tier = self._current_target()
                        new_payload, changed = _rewrite_json_service_tier(payload, live_tier or force_tier)
                        if changed:
                            self.rewritten_count += 1
                        payload = new_payload

                    up_writer.write(_build_ws_frame(opcode, payload, masked=True, fin=True))
                    await up_writer.drain()
            except Exception:
                pass
            finally:
                try:
                    up_writer.close()
                except Exception:
                    pass

        # 上游 -> 下游：纯原始字节流直通，0 解析、0 缓冲延迟
        await asyncio.gather(
            client_to_upstream(),
            _pipe_raw(up_reader, client_writer),
            return_exceptions=True,
        )

    async def _handle_http(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        method: str,
        mapped_target: str,
        http_ver: str,
        headers_list: list[tuple[str, str]],
        headers_lower: dict[str, str],
        up_host: str,
        up_port: int,
        up_netloc: str,
        use_tls: bool,
        force_tier: str,
    ) -> None:
        self.total_http_requests += 1
        body = await self._read_http_body(client_reader, headers_lower)

        # 对 POST /responses 请求体注入 service_tier（自动支持明文与 gzip 压缩请求体）
        if method.upper() == "POST" and body and ("/responses" in mapped_target):
            ce = headers_lower.get("content-encoding", "").lower()
            if ce == "gzip":
                try:
                    plain = gzip.decompress(body)
                    new_plain, changed = _rewrite_json_service_tier(plain, force_tier)
                    if changed:
                        body = gzip.compress(new_plain)
                        self.rewritten_count += 1
                except Exception:
                    pass
            elif not ce or ce == "identity":
                new_body, changed = _rewrite_json_service_tier(body, force_tier)
                if changed:
                    body = new_body
                    self.rewritten_count += 1

        up_reader, up_writer = await _open_upstream_connection(up_host, up_port, use_tls)

        out_headers = [f"{method} {mapped_target} {http_ver}", f"Host: {up_netloc}"]
        for k, v in headers_list:
            kl = k.lower()
            if kl in ("host", "content-length", "transfer-encoding", "connection", "proxy-connection"):
                continue
            out_headers.append(f"{k}: {v}")
        if body or method.upper() in ("POST", "PUT", "PATCH"):
            out_headers.append(f"Content-Length: {len(body)}")
        out_headers.append("Connection: close")

        up_writer.write(("\r\n".join(out_headers) + "\r\n\r\n").encode("iso-8859-1") + body)
        await up_writer.drain()

        # 响应（包括 SSE 流）直接原始字节流零缓冲透传回 Codex
        await _pipe_raw(up_reader, client_writer)
        try:
            up_writer.close()
        except Exception:
            pass

    async def serve_forever(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.port,
            reuse_address=True,
            limit=16 * 1024 * 1024,  # 16MB 缓冲区支持超大上下文与截图
        )
        async with self._server:
            try:
                await self._server.serve_forever()
            except asyncio.CancelledError:
                pass


def run_proxy_daemon(data_dir: Path, port: int = DEFAULT_PROXY_PORT) -> None:
    """作为独立无窗口后台守护进程运行。"""
    proxy = LocalAcceleratorProxy(data_dir=data_dir, port=port)
    try:
        asyncio.run(proxy.serve_forever())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    # 允许直接运行 `python local_proxy.py <data_dir> [port]`
    d = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent
    p = int(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_PROXY_PORT
    run_proxy_daemon(d, p)
