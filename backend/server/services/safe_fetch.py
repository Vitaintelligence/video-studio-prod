"""SSRF-safe HTTP GET for user-supplied product links.

Rules (every one enforced on EVERY redirect hop):
  * http / https only, default ports only (80 / 443), no credentials in the URL;
  * the host is resolved here and EVERY address must be public: private, loopback, link-local (incl. the
    169.254.169.254 / fd00:ec2::254 metadata endpoints), CGNAT, multicast, reserved and unspecified ranges are refused,
    as are IPv4-mapped / NAT64 forms of them;
  * the connection goes to the address that was checked (pinned), with Host / SNI set to the name - so a DNS answer
    that changes between the check and the connect (rebinding) cannot redirect the request;
  * at most 3 redirects, 2 MB of body, 8 s in total, identity encoding only (no decompression bombs);
  * the body is returned as bytes: nothing is executed, rendered or followed (no JS, no subresources).
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urljoin, urlsplit

MAX_BYTES = 2 * 1024 * 1024
TIMEOUT_SECONDS = 8.0
MAX_REDIRECTS = 3
ALLOWED_PORTS = {"http": 80, "https": 443}
USER_AGENT = "Mozilla/5.0 (compatible; AdCutLinkPreview/1.0)"
_BLOCKED_NETS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
    "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
    "::/128", "::1/128", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "100::/64", "2001::/23", "2001:db8::/32",
    "2002::/16", "fc00::/7", "fe80::/10", "ff00::/8",
)]
_BLOCKED_HOSTS = {"localhost", "metadata", "metadata.google.internal", "instance-data", "instance-data.ec2.internal"}


class FetchError(Exception):
    """A refused or failed fetch. `code` is safe to return to the client; the message is for logs."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


@dataclass
class FetchResult:
    url: str  # final URL after redirects
    status: int
    content_type: str
    body: bytes
    redirects: list[str] = field(default_factory=list)


def ip_is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None) or getattr(addr, "sixtofour", None)
    if mapped is not None and not ip_is_public(str(mapped)):
        return False
    if any(addr in net for net in _BLOCKED_NETS if net.version == addr.version):
        return False
    return addr.is_global and not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
                                   or addr.is_reserved or addr.is_unspecified)


def _default_resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def check_url(url: str, resolve: Callable[[str, int], list[str]] = _default_resolve) -> tuple[str, str, int, str, str]:
    """Validate one hop. Returns (scheme, host, port, pinned_ip, path_and_query) or raises FetchError."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError as exc:
        raise FetchError("invalid_url", str(exc)) from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_PORTS:
        raise FetchError("scheme_not_allowed", f"scheme {scheme!r}")
    if parts.username or parts.password:
        raise FetchError("credentials_not_allowed")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host or host in _BLOCKED_HOSTS or host.endswith((".localhost", ".internal", ".local")):
        raise FetchError("host_not_allowed", host)
    port = port or ALLOWED_PORTS[scheme]
    if port != ALLOWED_PORTS[scheme]:
        raise FetchError("port_not_allowed", str(port))
    try:
        ipaddress.ip_address(host)
        addrs = [host]  # a literal address is checked as-is (no DNS)
    except ValueError:
        try:
            addrs = resolve(host, port)
        except (OSError, UnicodeError) as exc:
            raise FetchError("dns_failed", host) from exc
    if not addrs:
        raise FetchError("dns_failed", host)
    if not all(ip_is_public(a) for a in addrs):  # one private answer is enough to refuse (rebinding / split DNS)
        raise FetchError("address_not_allowed", host)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return scheme, host, port, addrs[0], path


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # SNI + cert check against the name


def _default_open(scheme: str, host: str, ip: str, port: int, path: str, timeout: float, headers: dict):
    cls = _PinnedHTTPSConnection if scheme == "https" else _PinnedHTTPConnection
    conn = cls(host, ip, port, timeout)
    conn.request("GET", path, headers=headers)
    return conn, conn.getresponse()


def fetch(url: str, *, accept: tuple[str, ...] = ("text/html", "application/xhtml+xml"), max_bytes: int = MAX_BYTES,
          timeout: float = TIMEOUT_SECONDS, max_redirects: int = MAX_REDIRECTS,
          resolve: Callable[[str, int], list[str]] = _default_resolve, opener=_default_open) -> FetchResult:
    deadline = time.monotonic() + timeout
    redirects: list[str] = []
    current = url
    while True:
        scheme, host, port, ip, path = check_url(current, resolve)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FetchError("timeout")
        headers = {"Host": host if port == ALLOWED_PORTS[scheme] else f"{host}:{port}", "User-Agent": USER_AGENT,
                   "Accept": ", ".join(accept) + ";q=1.0, */*;q=0.1", "Accept-Encoding": "identity",
                   "Connection": "close"}
        try:
            conn, resp = opener(scheme, host, ip, port, path, remaining, headers)
        except (OSError, http.client.HTTPException) as exc:
            raise FetchError("timeout" if isinstance(exc, (socket.timeout, TimeoutError)) else "connect_failed",
                             type(exc).__name__) from exc
        try:
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location")
                if not location:
                    raise FetchError("bad_redirect")
                if len(redirects) >= max_redirects:
                    raise FetchError("too_many_redirects")
                current = urljoin(current, location)
                redirects.append(current)
                continue  # the next hop is validated from scratch (scheme, port, DNS, address)
            if resp.status != 200:
                raise FetchError("http_error", str(resp.status))
            encoding = (resp.getheader("Content-Encoding") or "identity").lower()
            if encoding not in ("identity", ""):
                raise FetchError("encoding_not_allowed", encoding)
            ctype = (resp.getheader("Content-Type") or "").split(";")[0].strip().lower()
            if accept and not any(ctype == a or (a.endswith("/*") and ctype.startswith(a[:-1])) for a in accept):
                raise FetchError("content_type_not_allowed", ctype)
            declared = resp.getheader("Content-Length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise FetchError("too_large")
            body = bytearray()
            while True:
                if time.monotonic() > deadline:
                    raise FetchError("timeout")
                try:
                    chunk = resp.read(min(65536, max_bytes + 1 - len(body)))
                except (OSError, http.client.HTTPException) as exc:
                    raise FetchError("timeout" if isinstance(exc, (socket.timeout, TimeoutError)) else "read_failed",
                                     type(exc).__name__) from exc
                if not chunk:
                    break
                body += chunk
                if len(body) > max_bytes:
                    raise FetchError("too_large")
            return FetchResult(current, resp.status, ctype, bytes(body), redirects)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
