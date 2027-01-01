"""
Whose request is it? The address the sign-up and login limits count.

On Render every public request passes Cloudflare and then Render's load balancer.
Cloudflare writes the visitor's address into CF-Connecting-IP itself, whatever the
visitor sent. X-Forwarded-For isn't used: Cloudflare only appends to it, and with
Render's default FORWARDED_ALLOW_IPS=* uvicorn takes its first entry, which the
visitor can write (a new address for every password guess).

Anywhere else (local, tests) nobody vouches for the header, so it is ignored.
"""

import ipaddress
import os
from typing import Optional

HEADER = "cf-connecting-ip"


def _normalize(value: str) -> Optional[str]:
    """One address in one spelling. IPv6: its /64 network, which one home or phone has to itself. None: not an address."""
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if address.version == 6:
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((int(address) >> 64 << 64, 64)))
    return str(address)


def client_ip(request) -> str:
    if os.environ.get("RENDER"):
        sent = request.headers.getlist(HEADER)
        address = _normalize(sent[0]) if len(sent) == 1 else None
        if address:
            return address
        # Not expected on Render: count by the connection, as before.
        print(f"⚠️ No usable {HEADER} header; the sign-in limits count by the connection's address")
    return request.client.host if request.client else "unknown"
