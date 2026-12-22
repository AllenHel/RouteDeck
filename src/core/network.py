# -*- coding: utf-8 -*-
"""本机端口探测、保留端口校验、空闲端口分配与代理 URI 解析工具（L0 纯底座）。"""

import socket
from typing import Callable, Optional
import urllib.parse

RESERVED_PORTS = {5001, 7788, 8082, 8083, 8317}

_PORT_RANGE_MIN = 1
_PORT_RANGE_MAX = 65535


def is_port_listening(port: int, timeout: float = 0.5) -> bool:
    """毫秒级检测本机 TCP 端口是否正在监听。"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _validate_port(val) -> int:
    try:
        p = int(str(val).strip())
    except (TypeError, ValueError):
        raise ValueError("端口号必须是 1~65535 之间的整数")
    if p < _PORT_RANGE_MIN or p > _PORT_RANGE_MAX:
        raise ValueError("端口号必须在 1~65535 之间")
    return p


def _split_host_port(addr: str) -> tuple[str, int]:
    a = addr.strip()
    if a.startswith("["):
        end = a.find("]")
        if end == -1:
            raise ValueError("IPv6 地址缺少闭合括号")
        host = a[1:end].strip()
        rest = a[end + 1 :].strip()
        if not rest.startswith(":"):
            raise ValueError("缺少代理端口号")
        return host, _validate_port(rest[1:])
    if ":" not in a:
        raise ValueError("缺少代理端口号（例如 1.2.3.4:8080）")
    host, port_str = a.rsplit(":", 1)
    return host.strip(), _validate_port(port_str)


def _is_port_available(port: int) -> bool:
    if port in RESERVED_PORTS or is_port_listening(port, timeout=0.15):
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def allocate_free_port(
    start: int,
    used_ports: set[int] | None = None,
    port_avail_fn: Optional[Callable[[int], bool]] = None,
) -> int:
    """从指定起始端口开始自动分配一个未被配置与系统占用的空闲端口。"""
    used = set(used_ports or set()) | RESERVED_PORTS
    check_fn = port_avail_fn or _is_port_available
    for port in range(max(1024, int(start)), 65536):
        if port in used:
            continue
        if check_fn(port):
            return port
    raise RuntimeError(f"未能从端口 {start} 起分配到空闲端口")


def parse_proxy_uri(raw: str) -> dict:
    """解析常见 HTTP/HTTPS/SOCKS5 代理链接或 host:port[:user:pass] 简写。"""
    s = str(raw or "").strip()
    if not s:
        raise ValueError("请输入代理地址或连接串")

    if "://" in s:
        parsed = urllib.parse.urlsplit(s)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https", "socks5", "socks5h", "socks"):
            raise ValueError(f"暂不支持的代理协议：{scheme}（仅支持 HTTP/HTTPS/SOCKS5）")
        ptype = "socks5" if scheme.startswith("socks") else "http"
        tls = scheme == "https"
        host = (parsed.hostname or "").strip()
        try:
            port = parsed.port
        except ValueError:
            raise ValueError("代理端口格式无效，请检查端口号")
        username = urllib.parse.unquote(parsed.username or "")
        password = urllib.parse.unquote(parsed.password or "")
    else:
        ptype = "http"
        tls = False
        if "@" in s:
            creds, addr = s.rsplit("@", 1)
            if ":" in creds:
                u, p = creds.split(":", 1)
                username, password = u, p
            else:
                username, password = creds, ""
            host, port = _split_host_port(addr)
        else:
            parts = s.split(":")
            if len(parts) == 2:
                host, port = _split_host_port(s)
                username, password = "", ""
            elif len(parts) == 4 and not s.startswith("["):
                host = parts[0].strip()
                port = _validate_port(parts[1])
                username = parts[2]
                password = parts[3]
            else:
                raise ValueError("代理格式无法识别，请使用 协议://账号:密码@地址:端口 或 地址:端口")

    if not host:
        raise ValueError("代理服务器地址不能为空")
    port = _validate_port(port)
    return {
        "type": ptype,
        "server": host,
        "port": port,
        "username": username,
        "password": password,
        "tls": tls,
    }
