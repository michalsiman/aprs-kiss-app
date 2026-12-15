"""Deterministic CBOR as RadioPost uses it (RP-0 §4.1, RFC 8949 §4.2.1).

Only what RadioPost sends: unsigned and negative integers, byte and text strings, arrays, maps and the two
booleans. The encoder always writes the core deterministic form (shortest lengths, definite lengths, map keys
sorted by their encoded bytes); the decoder refuses anything else (a long form, an indefinite length, keys out
of order or repeated, a float, a tag, bytes after the item), so a value decoded and encoded again gives the
same bytes – which content IDs and signatures depend on.
"""

from __future__ import annotations

from typing import Any


class CborError(ValueError):
    """Not deterministic CBOR of the kind RadioPost takes (RP-0 §9.3 `malformed`)."""


def _head(major: int, n: int) -> bytes:
    if n < 24:
        return bytes([major << 5 | n])
    if n < 0x100:
        return bytes([major << 5 | 24, n])
    if n < 0x10000:
        return bytes([major << 5 | 25]) + n.to_bytes(2, "big")
    if n < 0x100000000:
        return bytes([major << 5 | 26]) + n.to_bytes(4, "big")
    if n < 0x10000000000000000:
        return bytes([major << 5 | 27]) + n.to_bytes(8, "big")
    raise CborError("integer too large for CBOR")


def encode(value: Any) -> bytes:
    """The value's deterministic encoding."""
    out = bytearray()
    _encode(value, out)
    return bytes(out)


def _encode(v: Any, out: bytearray) -> None:
    if v is True:
        out.append(0xF5)
    elif v is False:
        out.append(0xF4)
    elif v is None:
        out.append(0xF6)
    elif isinstance(v, int):
        out += _head(0, v) if v >= 0 else _head(1, -1 - v)
    elif isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        out += _head(2, len(b)) + b
    elif isinstance(v, str):
        b = v.encode("utf-8")
        out += _head(3, len(b)) + b
    elif isinstance(v, (list, tuple)):
        out += _head(4, len(v))
        for item in v:
            _encode(item, out)
    elif isinstance(v, dict):
        items = sorted((encode(k), encode(val)) for k, val in v.items())
        for a, b in zip(items, items[1:]):
            if a[0] == b[0]:
                raise CborError("duplicate map key")
        out += _head(5, len(items))
        for k, val in items:
            out += k + val
    else:
        raise CborError(f"cannot encode {type(v).__name__}")


def decode(data: bytes) -> Any:
    """The one item `data` holds, refused unless it is deterministic and nothing follows it."""
    value, pos = _decode(bytes(data), 0, 0)
    if pos != len(data):
        raise CborError("bytes after the item")
    return value


def decode_prefix(data: bytes, pos: int = 0) -> tuple[Any, int]:
    """The item starting at `pos`, and where it ends (for a stream of items)."""
    return _decode(bytes(data), pos, 0)


def _need(data: bytes, pos: int, n: int) -> None:
    if pos + n > len(data):
        raise CborError("cut short")


def _argument(data: bytes, pos: int) -> tuple[int, int, int]:
    _need(data, pos, 1)
    ib = data[pos]
    major, info = ib >> 5, ib & 0x1F
    pos += 1
    if info < 24:
        return major, info, pos
    if info > 27:
        raise CborError("indefinite length or reserved value")
    size = 1 << (info - 24)
    _need(data, pos, size)
    n = int.from_bytes(data[pos:pos + size], "big")
    smallest = 24 if size == 1 else 1 << (8 * (size // 2))
    if n < smallest:
        raise CborError("not the shortest form")
    return major, n, pos + size


def _decode(data: bytes, pos: int, depth: int) -> tuple[Any, int]:
    if depth > 64:
        raise CborError("nested too deep")
    start = pos
    _need(data, pos, 1)
    ib = data[pos]
    if ib >> 5 == 7:
        if ib == 0xF4:
            return False, pos + 1
        if ib == 0xF5:
            return True, pos + 1
        if ib == 0xF6:
            return None, pos + 1
        raise CborError("float or simple value")
    major, n, pos = _argument(data, pos)
    if major == 0:
        return n, pos
    if major == 1:
        return -1 - n, pos
    if major in (2, 3):
        _need(data, pos, n)
        raw = data[pos:pos + n]
        if major == 2:
            return raw, pos + n
        try:
            return raw.decode("utf-8"), pos + n
        except UnicodeDecodeError as err:
            raise CborError("text not UTF-8") from err
    if major == 4:
        items = []
        for _ in range(n):
            item, pos = _decode(data, pos, depth + 1)
            items.append(item)
        return items, pos
    if major == 5:
        result: dict = {}
        last = b""
        for i in range(n):
            kstart = pos
            key, pos = _decode(data, pos, depth + 1)
            kbytes = data[kstart:pos]
            if i and kbytes <= last:
                raise CborError("map keys repeated or out of order")
            last = kbytes
            if isinstance(key, (list, dict)):
                raise CborError("map key not a number or text")
            value, pos = _decode(data, pos, depth + 1)
            result[key] = value
        return result, pos
    raise CborError(f"tag at byte {start}")
