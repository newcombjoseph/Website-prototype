"""The visitor's address, used only to count failed sign-ins per visitor."""
import ipaddress
from django.conf import settings


def client_ip(request):
    """Return the visitor's IP, or the connecting address when no proxy is trusted.

    Each trusted proxy appends the address it saw to X-Forwarded-For, so entries
    are counted from the right. Anything further left is supplied by the visitor.
    IPv6 is grouped by /64 because one visitor normally controls that whole range.
    """
    address = request.META.get('REMOTE_ADDR', '')
    if settings.TRUSTED_PROXY_COUNT:
        hops = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')
        if len(hops) >= settings.TRUSTED_PROXY_COUNT:
            address = _parse(hops[-settings.TRUSTED_PROXY_COUNT]) or address
    return _parse(address)


def _parse(value):
    try:
        ip = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if ip.version == 6:
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((int(ip), 64), strict=False).network_address)
    return str(ip)
