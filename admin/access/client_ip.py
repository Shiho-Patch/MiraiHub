"""Canonical client addresses shared by gateway logging and IP access control."""
import ipaddress
import os
from functools import lru_cache

from admin.config import settings


def normalize_ip(value: str) -> str:
    address = ipaddress.ip_address(value.strip())
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return str(address)


@lru_cache(maxsize=8)
def _proxy_networks(config):
    return tuple(ipaddress.ip_network(part.strip(), strict=False)
                 for part in config.split(',') if part.strip())


def request_ip(request) -> str:
    direct = request.client.host if request.client else ''
    try:
        peer = ipaddress.ip_address(normalize_ip(direct))
    except ValueError:
        return 'unknown'
    trusted = getattr(settings, 'TRUSTED_PROXY_IPS', os.getenv('ADMIN_TRUSTED_PROXY_IPS', '127.0.0.1,::1'))
    if any(peer in network for network in _proxy_networks(trusted)):
        # nginx must overwrite X-Real-IP and append the actual peer to XFF.
        real = request.headers.get('x-real-ip')
        forwarded = request.headers.get('x-forwarded-for')
        candidate = real or (forwarded.split(',')[-1] if forwarded else '')
        if candidate:
            try:
                return normalize_ip(candidate)
            except ValueError:
                pass
    return str(peer)


def is_loopback_request(request) -> bool:
    """Only genuine local requests: direct peer and effective client are loopback.

    The desktop process listens on 0.0.0.0 and marks the whole process as a
    client runtime.  Local-shell auth and console serving must therefore check
    the request, not just the process: a trusted reverse proxy forwarding a
    remote client via X-Real-IP/XFF is not local even when its socket peer is
    127.0.0.1.
    """
    if request is None:
        return False
    client = getattr(request, "client", None)
    direct = getattr(client, "host", "") if client is not None else ""
    try:
        peer = ipaddress.ip_address(normalize_ip(direct))
    except (AttributeError, TypeError, ValueError):
        return False
    if not peer.is_loopback:
        return False
    try:
        effective = ipaddress.ip_address(normalize_ip(request_ip(request)))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return effective.is_loopback


def is_trusted_proxy(ip: str) -> bool:
    """该地址是否在可信代理列表里（IP 或 CIDR，与 request_ip 同一份配置）。

    server._is_https 只在对端是可信代理时才采信 X-Forwarded-Proto。
    """
    try:
        peer = ipaddress.ip_address(normalize_ip(ip))
    except (ValueError, AttributeError):
        return False
    trusted = getattr(settings, 'TRUSTED_PROXY_IPS', os.getenv('ADMIN_TRUSTED_PROXY_IPS', '127.0.0.1,::1'))
    return any(peer in network for network in _proxy_networks(trusted))
