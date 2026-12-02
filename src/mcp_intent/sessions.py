"""Session signals: what lets the Cloud group a server's tool calls into agent sessions.

The MCP revision of 2026-07-28 gives a server no session id, so three signals are sent, each
hashed with a salt derived from the Cloud API key (the raw values never leave the server):

- sid: an exact conversation id, when the host provides one (the `mcp-session-id` header on
  handshake-era connections, `openai/session` in the request metadata on ChatGPT).
- trace: the trace id of a W3C `traceparent` header. The OpenAI Responses API keeps one per agent
  run. The Cloud uses it only when it repeats across calls.
- caller: the Authorization header when the server has auth, else the client's network (the IP
  address cut to /24 for IPv4, /48 for IPv6) plus User-Agent. The Cloud groups by caller and a
  quiet gap when nothing better exists.

The salt changes every UTC day, so hashes cannot be linked across days, and the address is cut to
its network before hashing, so a hash that is reversed (the Cloud sees the API key, and the IPv4
space is small) names a network, not a person.

Framework-free: adapters read the headers and metadata and pass them in.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

SIGNAL_CHARS = 24  # hex characters kept from each hash; enough to avoid collisions per project
TRACE_ID = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$")
OPENAI_SESSION_KEY = "openai/session"
SALT_LABEL = "mcp-intent-session-salt"

Signals = dict[str, str | None]
EMPTY: Signals = {"sid": None, "trace": None, "caller": None}


def salt_for(api_key: str, day: str | None = None) -> str:
    """The salt for one UTC day (`YYYY-MM-DD`, today by default)."""
    day = day or datetime.now(UTC).date().isoformat()
    return hashlib.sha256(f"{SALT_LABEL}:{api_key}:{day}".encode()).hexdigest()


def network_of(value: str) -> str:
    """The network of an address: `a.b.c.0/24` for IPv4 (and IPv4-mapped IPv6), the first three
    groups in lower-case hex without leading zeros plus `::/48` for IPv6. A port, brackets or a
    zone are dropped; anything that is not an IP address gives an empty string."""
    text = value.strip()
    if text.startswith("[") and "]" in text:
        text = text[1 : text.index("]")]
    elif text.count(":") == 1:
        text = text.split(":")[0]
    text = text.split("%")[0]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return ""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    packed = ip.packed
    if len(packed) == 4:
        return f"{packed[0]}.{packed[1]}.{packed[2]}.0/24"
    groups = (f"{(packed[i] << 8) | packed[i + 1]:x}" for i in (0, 2, 4))
    return ":".join(groups) + "::/48"


def _hash(salt: str, value: str | None) -> str | None:
    if not value:
        return None
    return hashlib.sha256(f"{salt}:{value}".encode()).hexdigest()[:SIGNAL_CHARS]


def meta_value(meta: Any, key: str) -> str | None:
    """A key from request `_meta`, whether it arrives as a mapping or a model with extras."""
    if meta is None:
        return None
    if isinstance(meta, Mapping):
        value = meta.get(key)
    else:
        value = (getattr(meta, "model_extra", None) or {}).get(key)
    return str(value) if value else None


def signals_from(
    salt: str, headers: Mapping[str, str], meta: Any = None, client_host: str | None = None
) -> Signals:
    """Hashed signals for one request. `headers` lower-cased, including Authorization."""
    sid = headers.get("mcp-session-id") or meta_value(meta, OPENAI_SESSION_KEY)
    match = TRACE_ID.match(headers.get("traceparent", "").strip())
    trace = match.group(1) if match else None
    caller: str | None = None
    if headers.get("authorization"):
        caller = "auth:" + headers["authorization"]
    else:
        address = headers.get("x-forwarded-for", "").split(",")[0].strip() or (client_host or "")
        network = network_of(address) if address else ""
        agent = headers.get("user-agent", "")
        if network or agent:
            caller = f"ip:{network}|{agent}"
    return {"sid": _hash(salt, sid), "trace": _hash(salt, trace), "caller": _hash(salt, caller)}


TOOL_NAME_IN_STEPS = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)*_[A-Za-z0-9_.-]+\b")


def tools_in(text: str) -> list[str]:
    """Identifiers with an underscore in a family's steps: the tool names it mentions. The Cloud
    keeps only the ones it also sees called, so stray words do no harm."""
    return sorted({m.group(0) for m in TOOL_NAME_IN_STEPS.finditer(text)})
