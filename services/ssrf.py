# -*- coding: utf-8 -*-
"""Centralized anti-SSRF validators.

One implementation per policy (previously duplicated in app.py,
services/wino.py and services/assistant.py):

1. AI policy - LLM providers (validate_ai_base_url / assert_ai_ip_allowed)
   Local runtimes (Ollama, LM Studio, llama.cpp, vLLM) are legitimate:
   * ALLOWED  : http/https, loopback (127.0.0.0/8, ::1), RFC1918, public IP
   * FORBIDDEN: inline credentials (user:pass), unspecified, multicast,
                 link-local (169.254.0.0/16 = cloud metadata), 0.0.0.0/8,
                 non-HTTP(S) scheme, empty/unreadable URL, unresolvable DNS
   (fail-closed: a URL whose DNS does not resolve is rejected)

2. Webhook policy - alert routers (validate_public_url /
   is_public_hostname):
   * ALLOWED  : strictly global (public) addresses
   * FORBIDDEN: private, loopback, link-local, multicast, reserved, unspecified

In both policies, EVERY address resolved by DNS is checked
(anti DNS/CNAME rebinding toward infrastructure); IPv4-mapped IPv6
addresses are unmapped before the check.

Error messages are in English (user-facing convention); the module
wrappers keep their own context prefix.
"""
import ipaddress
import socket
from urllib.parse import urlparse

_ZERO_NET = ipaddress.ip_network('0.0.0.0/8')
_LOCALHOSTS = ('localhost', '127.0.0.1', '::1')


def assert_ai_ip_allowed(ip):
    """Raises ValueError if the IP is an infrastructure target (SSRF).

    AI policy: loopback ALLOWED (local LLM servers)."""
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return
    if ip.is_unspecified:
        raise ValueError('Unspecified IP address is forbidden (SSRF)')
    if ip.is_multicast:
        raise ValueError('Multicast IP address is forbidden (SSRF)')
    if ip.is_link_local:
        raise ValueError('Link-local range (cloud metadata 169.254.0.0/16) is forbidden (SSRF)')
    if ip.version == 4 and ip in _ZERO_NET:
        raise ValueError('0.0.0.0/8 range is forbidden (SSRF)')


def validate_ai_base_url(raw_url):
    """Validates an AI provider base URL; returns the stripped URL.

    Raises ValueError otherwise: SSRF / scheme / credentials / hostname / DNS."""
    if not raw_url or not str(raw_url).strip():
        raise ValueError('AI base URL is empty')
    url = str(raw_url).strip()
    try:
        p = urlparse(url)
    except Exception as e:
        raise ValueError('AI base URL is not parseable: %s' % e)
    if p.scheme not in ('http', 'https'):
        raise ValueError("Scheme '%s' is not allowed (http/https only)" % p.scheme)
    if not p.hostname:
        raise ValueError('Missing hostname in the AI base URL')
    if p.username or p.password:
        raise ValueError('Inline credentials (user:pass) are not allowed in the AI base URL')
    host = p.hostname.lower().rstrip('.')
    if host in _LOCALHOSTS:
        return url
    # Literal IP address: checked directly, no DNS
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        assert_ai_ip_allowed(ip_obj)
        return url
    # Hostname: resolves and checks EVERY resolved address (fail-closed)
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == 'https' else 80),
                                   proto=socket.IPPROTO_TCP)
    except (socket.gaierror, OSError) as e:
        raise ValueError('DNS resolution failed for %s (fail-closed): %s' % (host, e))
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].strip('[]'))
        except ValueError:
            continue
        assert_ai_ip_allowed(ip)
    return url


def _is_global(ip):
    """True if the IP is strictly global (public) - IPv4-mapped is unmapped."""
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (ip.is_global and not ip.is_private and not ip.is_loopback
            and not ip.is_link_local and not ip.is_multicast
            and not ip.is_reserved and not ip.is_unspecified)


def is_public_hostname(hostname):
    """True only if the hostname exists (DNS ok) and resolves EXCLUSIVELY
    to strictly global (public) addresses. Webhook policy.

    Rejects: empty host, DNS error, private / loopback / link-local IP
    (e.g. cloud metadata 169.254.169.254) / multicast / reserved / unspecified."""
    if not hostname or not isinstance(hostname, str):
        return False
    host = hostname.strip().lower().rstrip('.')
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    if not infos:
        return False
    for _family, _type, _proto, _canonname, sockaddr in infos:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except Exception:
            return False
        if not _is_global(ip):
            return False
    return True


def validate_public_url(url):
    """Validated HTTP probe target (webhook policy): http/https scheme
    + public hostname. Raises ValueError on a non-public target."""
    try:
        parsed = urlparse(url)
    except Exception:
        raise ValueError('Unreadable URL')
    if parsed.scheme not in ('http', 'https'):
        raise ValueError('Non-HTTP(S) scheme is not allowed')
    if not is_public_hostname(parsed.hostname):
        raise ValueError('Non-public hostname (loopback/RFC1918/metadata) is not allowed')
    return True
