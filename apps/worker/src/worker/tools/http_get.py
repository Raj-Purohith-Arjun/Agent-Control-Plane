"""Allowlisted, SSRF-hardened async HTTP GET tool."""

import ipaddress
import socket
from collections.abc import Callable, Sequence
from typing import ClassVar
from urllib.parse import urlparse

import httpx
from contracts._types import ContractModel

Resolver = Callable[[str], Sequence[str]]


class HttpGetInput(ContractModel):
    url: str


class HttpGetOutput(ContractModel):
    status_code: int
    body: str
    truncated: bool = False


def _default_resolve(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _is_blocked_ip(raw_ip: str) -> bool:
    ip = ipaddress.ip_address(raw_ip)
    return (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


class HttpGetTool:
    name: ClassVar[str] = "http_get"
    description: ClassVar[str] = "Fetch an allowlisted HTTP/HTTPS URL safely."
    InputModel: ClassVar[type[HttpGetInput]] = HttpGetInput
    OutputModel: ClassVar[type[HttpGetOutput]] = HttpGetOutput
    side_effecting: ClassVar[bool] = False

    def __init__(
        self,
        *,
        allowed_hosts: Sequence[str] = (),
        http_client: httpx.AsyncClient | None = None,
        max_bytes: int = 65536,
        resolver: Resolver | None = None,
    ) -> None:
        self.allowed_hosts = {host.lower() for host in allowed_hosts}
        self._http_client = http_client
        self.max_bytes = max_bytes
        self._resolver = resolver or _default_resolve

    def _validate_url(self, raw_url: str) -> str:
        parsed = urlparse(raw_url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"unsupported URL scheme: {parsed.scheme!r}")
        host = parsed.hostname
        if not host:
            raise ValueError("URL must include a hostname")

        try:
            if _is_blocked_ip(host):
                raise ValueError(f"blocked target IP: {host}")
        except ValueError as exc:
            if "blocked target IP" in str(exc):
                raise

        if host.lower() not in self.allowed_hosts:
            raise ValueError(f"host {host!r} is not in allowed_hosts")

        for addr in self._resolver(host):
            if _is_blocked_ip(addr):
                raise ValueError(f"blocked resolved IP {addr} for host {host}")
        return raw_url

    async def run(self, args: HttpGetInput) -> HttpGetOutput:
        url = self._validate_url(args.url)
        if self._http_client is not None:
            resp = await self._http_client.get(url, follow_redirects=False)
        else:
            async with httpx.AsyncClient(
                follow_redirects=False, timeout=10.0
            ) as client:
                resp = await client.get(url, follow_redirects=False)

        if 300 <= resp.status_code < 400:
            raise ValueError(f"redirects are not allowed (HTTP {resp.status_code})")

        raw_bytes = resp.content[: self.max_bytes]
        truncated = len(resp.content) > self.max_bytes
        return HttpGetOutput(
            status_code=resp.status_code,
            body=raw_bytes.decode("utf-8", errors="replace"),
            truncated=truncated,
        )
