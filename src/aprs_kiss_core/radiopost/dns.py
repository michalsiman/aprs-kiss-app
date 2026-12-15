"""Finding a post office: the `_radiopost.<domain>` TXT records (RP-1 §7.1).

The standard library has no TXT lookup, so a small DNS client asks the system's resolver (from
/etc/resolv.conf) by UDP, and by TCP when the answer is cut short. Where there is no such file (a phone), or no
answer, the caller falls back to a base URL the user gives.
"""

from __future__ import annotations

import base64
import random
import socket
import struct
from pathlib import Path

from . import crypto


def parse_record(txt: str) -> dict[str, str] | None:
    """A record's tags, or None when it must be ignored."""
    tags: dict[str, str] = {}
    for part in txt.split(";"):
        part = part.strip()
        if not part:
            continue
        name, sep, value = part.partition("=")
        if not sep:
            return None
        name, value = name.strip(), value.strip()
        if name in tags:
            return None
        tags[name] = value
    if tags.get("v") != "RP1":
        return None
    if tags.get("t") == "api":
        return tags if tags.get("url", "").startswith("https://") else None
    if tags.get("t") == "key":
        try:
            pub = base64.b64decode(tags.get("p", ""), validate=True)
        except ValueError:
            return None
        if len(pub) != 32 or crypto.kid(pub).hex() != tags.get("kid", "").lower():
            return None
        return tags
    return None


def api_url(txts: list[str]) -> str | None:
    """The domain's base URL: the one `url` its valid API records give, else None."""
    urls = {r["url"] for r in map(parse_record, txts) if r and r["t"] == "api"}
    return urls.pop() if len(urls) == 1 else None


def keys(txts: list[str]) -> list[bytes]:
    return [base64.b64decode(r["p"]) for r in map(parse_record, txts) if r and r["t"] == "key"]


# ─── a TXT lookup ───────────────────────────────────────────────────────────


def nameservers(path: str = "/etc/resolv.conf") -> list[str]:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            out.append(parts[1].split("%")[0])
    return out


def _query(name: str, qid: int) -> bytes:
    q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)  # recursion desired, one question
    for label in name.rstrip(".").split("."):
        raw = label.encode("idna")
        if not 0 < len(raw) < 64:
            raise ValueError(f"bad DNS name {name!r}")
        q += bytes([len(raw)]) + raw
    return q + b"\x00" + struct.pack(">HH", 16, 1)  # TXT, IN


def _skip_name(msg: bytes, pos: int) -> int:
    while True:
        n = msg[pos]
        if n == 0:
            return pos + 1
        if n & 0xC0 == 0xC0:
            return pos + 2
        pos += 1 + n


def _answers(msg: bytes, qid: int) -> tuple[list[str], bool]:
    """The TXT strings of a response, and whether it was cut short."""
    rid, flags, qd, an = struct.unpack(">HHHH", msg[:8])
    if rid != qid or not flags & 0x8000:
        raise ValueError("not our answer")
    if flags & 0x0200:
        return [], True
    rcode = flags & 0x000F
    if rcode == 3:
        return [], False  # no such name
    if rcode:
        raise OSError(f"DNS error {rcode}")
    pos = 12
    for _ in range(qd):
        pos = _skip_name(msg, pos) + 4
    out = []
    for _ in range(an):
        pos = _skip_name(msg, pos)
        rtype, _cls, _ttl, length = struct.unpack(">HHIH", msg[pos:pos + 10])
        pos += 10
        data, pos = msg[pos:pos + length], pos + length
        if rtype != 16:
            continue
        parts, i = [], 0
        while i < len(data):  # a record is one or more strings: joined, as RP-1 means
            n = data[i]
            parts.append(data[i + 1:i + 1 + n])
            i += 1 + n
        out.append(b"".join(parts).decode("utf-8", "replace"))
    return out, False


def lookup_txt(name: str, servers: list[str] | None = None, timeout: float = 4.0) -> list[str]:
    """The TXT records at a name (blocking). Raises OSError when no server answers."""
    servers = servers if servers is not None else nameservers()
    if not servers:
        raise OSError("no DNS server known")
    last: Exception = OSError("no answer")
    for server in servers:
        qid = random.SystemRandom().randrange(65536)
        q = _query(name, qid)
        family = socket.AF_INET6 if ":" in server else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                s.sendto(q, (server, 53))
                msg, _ = s.recvfrom(65535)
            txts, cut = _answers(msg, qid)
            if not cut:
                return txts
            with socket.create_connection((server, 53), timeout=timeout) as s:
                s.sendall(struct.pack(">H", len(q)) + q)
                n = struct.unpack(">H", _recv(s, 2))[0]
                return _answers(_recv(s, n), qid)[0]
        except (OSError, ValueError, struct.error, IndexError) as err:
            last = err
    raise OSError(f"DNS lookup of {name} failed: {last}")


def _recv(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise OSError("DNS connection closed")
        buf += chunk
    return buf


def records(domain: str) -> list[str]:
    return lookup_txt(f"_radiopost.{domain.strip('.').lower()}")

