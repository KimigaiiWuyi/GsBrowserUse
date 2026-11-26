"""Chromium 页面级私网拦截。Obscura 有原生开关，Chromium 在 context 请求边界实现。"""

from __future__ import annotations

import socket
import asyncio
import ipaddress
from urllib.parse import urlsplit

from playwright.async_api import Route, BrowserContext, WebSocketRoute

_METADATA_IPS = frozenset({"169.254.169.254"})
_BLOCKED_HOSTS = frozenset({"host.docker.internal", "host.containers.internal", "gateway.docker.internal"})
_DNS_TIMEOUT = 2.5


def _parse_ipv4_part(text: str) -> int | None:
    if not text:
        return None
    try:
        if text.startswith(("0x", "0X")):
            return int(text, 16)
        if len(text) > 1 and text.startswith("0") and all(ch in "01234567" for ch in text):
            return int(text, 8)
        if text.isdigit():
            return int(text, 10)
    except ValueError:
        return None
    return None


def _parse_whatwg_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """解析 Chromium/WHATWG 支持的十进制、十六进制与缩写 IPv4 写法。"""
    parts = host.rstrip(".").split(".")
    if len(parts) > 4:
        return None
    numbers: list[int] = []
    for part in parts:
        value = _parse_ipv4_part(part)
        if value is None:
            return None
        numbers.append(value)
    for value in numbers[:-1]:
        if value > 255:
            return None
    last_limit = 256 ** (5 - len(numbers)) - 1
    if not numbers or numbers[-1] > last_limit:
        return None
    value = numbers[-1]
    for index, part_value in enumerate(numbers[:-1]):
        value += part_value * (256 ** (3 - index))
    try:
        return ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return None


def _ip_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return _parse_whatwg_ipv4(host)


def _forbidden_address(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if str(addr) in _METADATA_IPS:
        return True
    return not addr.is_global or addr.is_multicast


def _forbidden_hostname(host: str) -> bool:
    return host == "localhost" or host.endswith(".localhost") or host.endswith(".local") or host in _BLOCKED_HOSTS


class PrivateNetworkGuard:
    """逐个请求解析目标地址。默认不缓存，避免 DNS 首次公共解析后被重绑定复用。"""

    async def allows_url(self, url: str) -> bool:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https", "ws", "wss"}:
            return True
        host = (parsed.hostname or "").rstrip(".").lower()
        if not host:
            return True
        if _forbidden_hostname(host):
            return False
        literal = _ip_address(host)
        if literal is not None:
            return not _forbidden_address(literal)
        return await self._resolves_to_public_host(host)

    async def handle_route(self, route: Route) -> None:
        if await self.allows_url(route.request.url):
            await route.continue_()
            return
        await route.abort("blockedbyclient")

    async def handle_websocket(self, websocket: WebSocketRoute) -> None:
        if await self.allows_url(websocket.url):
            websocket.connect_to_server()
            return
        await websocket.close()

    async def _resolves_to_public_host(self, host: str) -> bool:
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM),
                timeout=_DNS_TIMEOUT,
            )
        except (OSError, TimeoutError, UnicodeError):
            return False
        if not infos:
            return False
        for _family, _type, _proto, _canon, sockaddr in infos:
            addr = _ip_address(str(sockaddr[0]))
            if addr is None or _forbidden_address(addr):
                return False
        return True


async def apply_private_network_guard(context: BrowserContext) -> None:
    guard = PrivateNetworkGuard()
    await context.route("**/*", guard.handle_route)
    await context.route_web_socket("**/*", guard.handle_websocket)
