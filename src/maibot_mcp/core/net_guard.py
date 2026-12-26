"""Shared outbound URL validation, DNS-pinned HTTPX client construction, and bounded streaming decompression."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlencode, urljoin, urlparse, urlsplit, urlunsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

import asyncio
import httpx
import idna
import ipaddress
import socket
import zlib

from .llm_client import get_shared_ssl_context_async

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def has_unsafe_control_chars(text: str) -> bool:
    """Reject C0 control chars (< 0x20), DEL (0x7F), and C1 control chars (0x80..0x9F)."""
    return any(ord(ch) < 32 or (127 <= ord(ch) <= 159) for ch in text)


def _to_ascii_host(host: str) -> str:
    clean = host.strip().lower()
    if not clean or clean.isascii():
        return clean
    try:
        return idna.encode(clean, uts46=True).decode("ascii").lower()
    except Exception:
        pass
    try:
        raw_h = httpx.URL(f"http://{clean}").raw_host
        if raw_h:
            return raw_h.decode("ascii").lower()
    except Exception:
        pass
    try:
        return clean.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return clean


def _host_pin_variants(host: str) -> set[str]:
    clean = host.strip().lower()
    if not clean:
        return set()
    return {h for h in (clean, _to_ascii_host(clean)) if h}


def unwrap_ip(addr: IPAddress) -> IPAddress:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_unsafe_ip(addr: IPAddress) -> bool:
    """Addresses unsafe in ALL outbound contexts (cloud link-local metadata, multicast, unspecified, non-loopback reserved)."""
    ip_obj = unwrap_ip(addr)
    return bool(
        ip_obj.is_link_local
        or ip_obj.is_multicast
        or (ip_obj.is_reserved and not ip_obj.is_loopback)
        or ip_obj.is_unspecified
    )


def is_non_public_ip(addr: IPAddress) -> bool:
    """Addresses that are not globally routable public unicast endpoints."""
    ip_obj = unwrap_ip(addr)
    return bool(
        not ip_obj.is_global
        or ip_obj.is_loopback
        or ip_obj.is_private
        or is_unsafe_ip(ip_obj)
    )


def is_local_or_private_url(url: str) -> bool:
    """Static fast check for literal loopback/private/local-suffix URLs."""
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".lan")):
        return True
    try:
        ip_obj = unwrap_ip(ipaddress.ip_address(host))
        return bool(ip_obj.is_loopback or ip_obj.is_private or not ip_obj.is_global)
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class ValidatedEndpoint:
    url: str
    scheme: str
    hostname: str
    port: int
    resolved_ips: Tuple[str, ...]
    is_private_or_local: bool

    @property
    def origin_key(self) -> Tuple[str, str, int]:
        return (self.scheme, self.hostname, self.port)

    @property
    def primary_ip(self) -> str:
        return self.resolved_ips[0]


def validate_url_syntax_and_origin(
    url: str,
    *,
    allowed_schemes: Iterable[str] = ("http", "https"),
) -> Tuple[str, str, str, int]:
    """Validate URL scheme/netloc/credentials/fragment without performing DNS resolution."""
    normalized = url.strip()
    if not normalized:
        raise ValueError("URL 不能为空")
    parsed = urlparse(normalized)
    scheme = parsed.scheme.lower()
    scheme_set = {s.lower() for s in allowed_schemes}
    if scheme not in scheme_set:
        raise ValueError(f"仅允许以下协议: {', '.join(sorted(scheme_set))}")
    if not parsed.hostname or not parsed.netloc:
        raise ValueError("URL 缺少有效主机名")
    if parsed.username or parsed.password:
        raise ValueError("URL 不允许内嵌认证凭据")
    if parsed.fragment:
        raise ValueError("URL 不允许包含 # 片段")
    try:
        raw_port = parsed.port
        port = raw_port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("URL 端口非法") from exc
    raw_host_lower = parsed.hostname.lower()
    if ":" in raw_host_lower:
        ascii_host = raw_host_lower
        canon_netloc = f"[{ascii_host}]:{raw_port}" if raw_port is not None else f"[{ascii_host}]"
    else:
        ascii_host = _to_ascii_host(raw_host_lower)
        if not ascii_host or not ascii_host.isascii():
            raise ValueError("URL 主机名包含无法解析的非法字符")
        canon_netloc = f"{ascii_host}:{raw_port}" if raw_port is not None else ascii_host
    canonical_url = urlunsplit((scheme, canon_netloc, parsed.path, parsed.query, ""))
    try:
        httpx.URL(canonical_url)
    except Exception as exc:
        raise ValueError("URL 格式或主机名非法") from exc
    return canonical_url, scheme, ascii_host, port


def strip_url_query(url: str) -> str:
    """Return scheme://netloc/path without query parameters or fragments (prevents leaking query API keys)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if parts.scheme and parts.netloc:
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        pass
    return raw.split("?", 1)[0].split("#", 1)[0]


_PROXY_TOLERATED_NON_PUBLIC_NETS = (
    ipaddress.ip_network("2001::/32"),      # Teredo (commonly returned by ISP DNS poisoning for blocked FQDNs)
    ipaddress.ip_network("198.18.0.0/15"),  # RFC 2544 / TUN proxy fake-IP pool
)


def _is_proxy_tolerated_dns_ip(addr: IPAddress) -> bool:
    ip_obj = unwrap_ip(addr)
    return any(ip_obj in net for net in _PROXY_TOLERATED_NON_PUBLIC_NETS)


def _has_active_env_proxy_for_host(scheme: str, hostname: str, port: int) -> bool:
    proxies = getproxies_environment()
    if not proxies:
        return False
    if proxy_bypass_environment(f"{hostname}:{port}", proxies):
        return False
    raw_proxy = (proxies.get(scheme) or proxies.get("all") or "").strip()
    if not raw_proxy:
        return False
    parsed = urlparse(raw_proxy)
    return bool(parsed.scheme.lower() in {"http", "https", "socks5", "socks5h"} and parsed.hostname)


def resolve_outbound_endpoint_sync(
    url: str,
    *,
    allowed_schemes: Iterable[str] = ("http", "https"),
    require_public_network: bool = True,
    allow_env_proxy: bool = False,
) -> ValidatedEndpoint:
    """Validate URL syntax, resolve DNS, reject unsafe/disallowed IPs, and return pinned endpoint info."""
    normalized, scheme, hostname, port = validate_url_syntax_and_origin(url, allowed_schemes=allowed_schemes)

    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith((".localhost", ".local", ".lan", ".internal")):
        if require_public_network:
            raise ValueError(f"安全限制：禁止访问本地或内网域名 ({hostname})")
        if hostname in {"localhost", "localhost.localdomain"}:
            return ValidatedEndpoint(
                url=normalized,
                scheme=scheme,
                hostname=hostname,
                port=port,
                resolved_ips=("127.0.0.1",),
                is_private_or_local=True,
            )

    is_literal_ip = False
    resolved_objs: List[IPAddress] = []
    try:
        resolved_objs = [ipaddress.ip_address(hostname)]
        is_literal_ip = True
    except ValueError:
        is_ipv4_packed = False
        if ":" not in hostname and all(c in "0123456789abcdefx." for c in hostname):
            try:
                packed = socket.inet_aton(hostname)
                resolved_objs = [ipaddress.IPv4Address(packed)]
                is_ipv4_packed = True
                is_literal_ip = True
            except OSError:
                is_ipv4_packed = False
        if not is_ipv4_packed:
            if require_public_network and "." not in hostname:
                raise ValueError(f"安全限制：禁止访问无顶级域名的内网主机名 ({hostname})") from None
            wire_host = _to_ascii_host(hostname)
            same_idna = True
            if not hostname.isascii():
                try:
                    same_idna = hostname.encode("idna").decode("ascii").lower() == wire_host
                except UnicodeError:
                    same_idna = False
            try:
                infos = socket.getaddrinfo(wire_host, port, type=socket.SOCK_STREAM)
            except socket.gaierror as exc:
                if same_idna and wire_host != hostname:
                    try:
                        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
                    except socket.gaierror as exc2:
                        raise ValueError(f"无法解析目标域名: {hostname}") from exc2
                else:
                    raise ValueError(f"无法解析目标域名: {hostname}") from exc
            seen_ips: set[str] = set()
            for info in infos:
                sockaddr = info[4]
                if sockaddr and sockaddr[0]:
                    raw_ip = str(sockaddr[0]).split("%", 1)[0]
                    if raw_ip not in seen_ips:
                        seen_ips.add(raw_ip)
                        resolved_objs.append(ipaddress.ip_address(raw_ip))
            if not resolved_objs:
                raise ValueError(f"目标域名无可用地址: {hostname}") from None

    proxy_active = bool(allow_env_proxy and not is_literal_ip and _has_active_env_proxy_for_host(scheme, hostname, port))
    for ip_obj in resolved_objs:
        if is_unsafe_ip(ip_obj):
            raise ValueError(f"安全限制：禁止访问链路本地或保留特殊地址 ({unwrap_ip(ip_obj)})")
        if require_public_network and is_non_public_ip(ip_obj):
            if proxy_active and _is_proxy_tolerated_dns_ip(ip_obj):
                continue
            raise ValueError(f"安全限制：禁止访问内网或非公网地址 ({unwrap_ip(ip_obj)})")

    is_priv = any(
        is_non_public_ip(ip_obj) and not (proxy_active and _is_proxy_tolerated_dns_ip(ip_obj))
        for ip_obj in resolved_objs
    )
    return ValidatedEndpoint(
        url=normalized,
        scheme=scheme,
        hostname=hostname,
        port=port,
        resolved_ips=tuple(str(unwrap_ip(ip_obj)) for ip_obj in resolved_objs),
        is_private_or_local=is_priv,
    )


async def resolve_outbound_endpoint(
    url: str,
    *,
    allowed_schemes: Iterable[str] = ("http", "https"),
    require_public_network: bool = True,
    allow_env_proxy: bool = False,
) -> ValidatedEndpoint:
    return await asyncio.to_thread(
        resolve_outbound_endpoint_sync,
        url,
        allowed_schemes=allowed_schemes,
        require_public_network=require_public_network,
        allow_env_proxy=allow_env_proxy,
    )


class _PinnedNetworkBackend:
    """Wraps httpcore AsyncNetworkBackend so connect_tcp binds directly to the validated IP (no DNS rebinding)."""

    def __init__(self, inner: Any, pinned_map: Dict[Tuple[str, int], Tuple[str, ...]]) -> None:
        self._inner = inner
        self._pinned_map = pinned_map

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Optional[Iterable[Any]] = None,
    ) -> Any:
        ips: Optional[Tuple[str, ...]] = None
        for hk in _host_pin_variants(host):
            ips = self._pinned_map.get((hk, port))
            if ips:
                break
        if not ips:
            raise RuntimeError(f"安全限制：拒绝连接到未预绑定 IP 的目标主机 ({host}:{port})")
        last_exc: Optional[Exception] = None
        for ip_str in ips:
            try:
                return await self._inner.connect_tcp(
                    ip_str,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("安全限制：禁止出站 HTTP 连接 Unix Domain Socket")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _resolve_active_env_proxy(endpoint: ValidatedEndpoint) -> Optional[str]:
    proxies = getproxies_environment()
    if not proxies:
        return None
    if proxy_bypass_environment(f"{endpoint.hostname}:{endpoint.port}", proxies):
        return None
    raw_proxy = (proxies.get(endpoint.scheme) or proxies.get("all") or "").strip()
    if not raw_proxy:
        return None
    parsed = urlparse(raw_proxy)
    if parsed.scheme.lower() not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
        return None
    return raw_proxy


async def build_pinned_async_client(
    endpoint: ValidatedEndpoint,
    *,
    timeout: float,
    allow_env_proxy: bool = True,
) -> httpx.AsyncClient:
    """Build an httpx.AsyncClient pinned to endpoint's validated IP(s); only uses proxy when an explicit env proxy applies."""
    ssl_ctx = await get_shared_ssl_context_async()
    active_proxy = (
        _resolve_active_env_proxy(endpoint)
        if (allow_env_proxy and not endpoint.is_private_or_local)
        else None
    )
    if active_proxy:
        return httpx.AsyncClient(
            proxy=active_proxy,
            timeout=timeout,
            verify=ssl_ctx,
            trust_env=False,
            follow_redirects=False,
        )
    transport = httpx.AsyncHTTPTransport(verify=ssl_ctx, trust_env=False)
    pool = getattr(transport, "_pool", None)
    if pool is not None and hasattr(pool, "_network_backend"):
        pinned_keys: Dict[Tuple[str, int], Tuple[str, ...]] = {
            (hk, endpoint.port): endpoint.resolved_ips
            for hk in _host_pin_variants(endpoint.hostname)
        }
        pool._network_backend = _PinnedNetworkBackend(
            pool._network_backend,
            pinned_keys,
        )
    return httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        verify=ssl_ctx,
        trust_env=False,
        follow_redirects=False,
    )


def _decompress_incremental(
    decomp: Any,
    data: bytes,
    *,
    remaining: int,
) -> bytes:
    out = decomp.decompress(data, max_length=remaining + 1)
    if len(out) > remaining or getattr(decomp, "unconsumed_tail", b""):
        raise ValueError("远端压缩响应解压后体积超过安全上限")
    return out


async def request_bounded_bytes(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int,
    **kwargs: Any,
) -> Tuple[int, Dict[str, str], bytes]:
    """Stream raw compressed wire chunks AND incrementally bound decompressed output to prevent zip/gzip bombs."""
    req_headers = dict(kwargs.pop("headers", None) or {})
    if not any(k.lower() == "accept-encoding" for k in req_headers):
        req_headers["Accept-Encoding"] = "gzip, deflate"

    async with client.stream(method, url, headers=req_headers, **kwargs) as resp:
        cl_raw = resp.headers.get("content-length")
        if cl_raw and cl_raw.isdigit() and int(cl_raw) > max_bytes:
            raise ValueError(f"远端响应体积 ({cl_raw} bytes) 超过安全上限 ({max_bytes} bytes)")

        if resp.is_stream_consumed:
            body = resp.content
            if len(body) > max_bytes:
                raise ValueError(f"远端响应解压体积超过安全上限 ({max_bytes} bytes)")
            headers_lower = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status_code, headers_lower, body

        enc = (resp.headers.get("content-encoding") or "").strip().lower()
        if enc not in {"", "identity", "gzip", "x-gzip", "deflate"}:
            raise ValueError(f"不支持的远端响应压缩编码: {enc}")

        is_gzip = enc in {"gzip", "x-gzip"}
        decomp: Any = None
        deflate_fallback = False
        deflate_prefix = bytearray()
        if is_gzip:
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif enc == "deflate":
            decomp = zlib.decompressobj(zlib.MAX_WBITS)
            deflate_fallback = True

        raw_total = 0
        out_total = 0
        chunks: List[bytes] = []

        async for raw_chunk in resp.aiter_raw():
            if not raw_chunk:
                continue
            raw_total += len(raw_chunk)
            if raw_total > max_bytes:
                raise ValueError(f"远端原始传输流超过安全上限 ({max_bytes} bytes)")

            if decomp is None:
                out_total += len(raw_chunk)
                if out_total > max_bytes:
                    raise ValueError(f"远端响应解压体积超过安全上限 ({max_bytes} bytes)")
                chunks.append(raw_chunk)
            else:
                if deflate_fallback and out_total == 0:
                    deflate_prefix.extend(raw_chunk)
                pending_buf = raw_chunk
                while pending_buf:
                    try:
                        out_piece = _decompress_incremental(decomp, pending_buf, remaining=max_bytes - out_total)
                        if out_piece or decomp.eof or len(deflate_prefix) > 64:
                            deflate_fallback = False
                            deflate_prefix.clear()
                    except zlib.error:
                        if deflate_fallback and out_total == 0:
                            decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                            deflate_fallback = False
                            replay_buf = bytes(deflate_prefix) if deflate_prefix else pending_buf
                            deflate_prefix.clear()
                            out_piece = _decompress_incremental(decomp, replay_buf, remaining=max_bytes - out_total)
                        else:
                            raise ValueError("远端压缩响应流损坏，解压失败") from None

                    out_total += len(out_piece)
                    if out_total > max_bytes:
                        raise ValueError(f"远端响应解压体积超过安全上限 ({max_bytes} bytes)")
                    if out_piece:
                        chunks.append(out_piece)

                    unused = getattr(decomp, "unused_data", b"")
                    if decomp.eof and unused:
                        if is_gzip:
                            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                            pending_buf = unused
                            continue
                        raise ValueError("远端压缩响应流包含非法尾随数据")
                    break

        if decomp is not None:
            try:
                tail = decomp.flush(max_bytes - out_total + 1)
            except zlib.error:
                raise ValueError("远端压缩响应流尾部损坏，解压失败") from None
            out_total += len(tail)
            if out_total > max_bytes:
                raise ValueError(f"远端响应解压尾部超过安全上限 ({max_bytes} bytes)")
            if tail:
                chunks.append(tail)
            has_body_semantics = method.upper() != "HEAD" and resp.status_code not in {204, 304}
            if (raw_total > 0 or has_body_semantics) and (not decomp.eof or getattr(decomp, "unused_data", b"")):
                raise ValueError("远端压缩响应流不完整（提前截断或校验失败）")

        headers_lower = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status_code, headers_lower, b"".join(chunks)


_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


def extract_origin_key(url: str) -> Optional[Tuple[str, str, int]]:
    """Return canonical (scheme, host, port) origin tuple for a valid HTTP(S) URL, or None if invalid."""
    try:
        _norm, scheme, host, port = validate_url_syntax_and_origin(url, allowed_schemes=("http", "https"))
        return (scheme, host, port)
    except ValueError:
        return None


async def fetch_bounded_bytes(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Union[Dict[str, Any], Sequence[Tuple[str, Any]]]] = None,
    data: Any = None,
    json_body: Any = None,
    timeout: float = 20.0,
    max_bytes: int = 15 * 1024 * 1024,
    max_redirects: int = 5,
    allowed_schemes: Iterable[str] = ("http", "https"),
    require_public_network: bool = True,
    trusted_private_origin: Optional[Tuple[str, str, int]] = None,
    allow_env_proxy: bool = True,
) -> Tuple[int, Dict[str, str], bytes, str]:
    """Perform a DNS-pinned, bounded HTTP request with per-hop redirect validation and query-stripped errors."""
    current_url = url.strip()
    if params:
        parts = urlsplit(current_url)
        param_pairs = list(params.items()) if isinstance(params, dict) else list(params)
        encoded = urlencode(
            [(k, v) for k, v in param_pairs if v is not None],
            doseq=True,
        )
        merged_query = f"{parts.query}&{encoded}" if (parts.query and encoded) else (parts.query or encoded)
        current_url = urlunsplit((parts.scheme, parts.netloc, parts.path, merged_query, ""))

    req_method = method.strip().upper() or "GET"
    req_headers = dict(headers or {})
    req_data = data
    req_json = json_body
    prev_origin: Optional[Tuple[str, str, int]] = None

    for hop in range(max_redirects + 1):
        hop_origin = extract_origin_key(current_url)
        hop_require_public = require_public_network and not (
            trusted_private_origin is not None and hop_origin == trusted_private_origin
        )
        ep = await resolve_outbound_endpoint(
            current_url,
            allowed_schemes=allowed_schemes,
            require_public_network=hop_require_public,
            allow_env_proxy=allow_env_proxy,
        )
        if prev_origin is not None and ep.origin_key != prev_origin:
            req_headers = {
                k: v for k, v in req_headers.items() if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
            }
        prev_origin = ep.origin_key

        kwargs: Dict[str, Any] = {"headers": req_headers}
        if req_data is not None:
            kwargs["data"] = req_data
        if req_json is not None:
            kwargs["json"] = req_json

        try:
            async with await build_pinned_async_client(
                ep,
                timeout=timeout,
                allow_env_proxy=allow_env_proxy,
            ) as client:
                status_code, resp_headers, body = await request_bounded_bytes(
                    client,
                    req_method,
                    ep.url,
                    max_bytes=max_bytes,
                    **kwargs,
                )
        except ValueError:
            raise
        except httpx.TimeoutException as exc:
            raise RuntimeError(f"远端请求超时 ({strip_url_query(ep.url)})") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"远端网络请求失败 ({strip_url_query(ep.url)}): {type(exc).__name__}") from exc

        if status_code in _REDIRECT_STATUSES:
            location = (resp_headers.get("location") or "").strip()
            if not location:
                return status_code, resp_headers, body, ep.url
            if hop >= max_redirects:
                raise ValueError(f"远端重定向次数超过上限 ({max_redirects})")
            next_url = urljoin(ep.url, location).split("#", 1)[0]
            if ep.scheme == "https" and urlsplit(next_url).scheme.lower() == "http":
                raise ValueError("安全限制：拒绝从 HTTPS 重定向降级到 HTTP")
            current_url = next_url
            if status_code in {301, 302, 303} and req_method not in {"GET", "HEAD"}:
                req_method = "GET"
                req_data = None
                req_json = None
            continue

        return status_code, resp_headers, body, ep.url

    raise ValueError(f"远端重定向次数超过上限 ({max_redirects})")
