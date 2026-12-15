"""The session protocol's PDUs and their framing (RP-3 §2, §4, §5).

A PDU is a CBOR map whose key 0 is its type; on the link each goes as two bytes of length (big-endian) and the
PDU. They are kept here as plain maps with the specification's integer keys, so nothing is lost or renamed.
"""

from __future__ import annotations

from typing import Any

from . import cbor

HELLO, WELCOME, AUTH, MSG, RECEIPT, REQUEST, DONE, ERROR, CREDENTIAL, NOTICE, PROOF = range(1, 12)
NAMES = {HELLO: "HELLO", WELCOME: "WELCOME", AUTH: "AUTH", MSG: "MSG", RECEIPT: "RECEIPT", REQUEST: "REQUEST",
         DONE: "DONE", ERROR: "ERROR", CREDENTIAL: "CREDENTIAL", NOTICE: "NOTICE", PROOF: "PROOF"}

PROTOCOL = 1
MIN_PDU = 1024  # what every station takes, and the limit until the other's max_pdu is known
MY_MAX_PDU = 4096

# WELCOME status
READY, SIGN, SEND_CREDENTIAL = 0, 1, 2

# waiting entry flags
W_HELD, W_COPY, W_LOCAL, W_THIRD_PARTY = 1, 2, 4, 8

# RP-0 §9.3
ERRORS = {
    1: "unsupported-version", 2: "malformed", 3: "credential-invalid", 4: "credential-expired",
    5: "credential-revoked", 6: "credential-required", 7: "unknown-post-office", 8: "signature-invalid",
    9: "time-skew", 10: "not-authorized", 11: "too-large", 12: "quota-exceeded", 13: "refused-by-policy",
    14: "already-have", 15: "unknown-message", 16: "post-office-unreachable", 17: "busy", 18: "timeout",
    19: "internal",
}
CODES = {name: code for code, name in ERRORS.items()}


class PduError(ValueError):
    def __init__(self, code: str, text: str = "") -> None:
        super().__init__(text or code)
        self.code = code


def frame(pdu: dict[int, Any]) -> bytes:
    raw = cbor.encode(pdu)
    if not 1 <= len(raw) <= 65535:
        raise PduError("too-large", "a PDU is 1 to 65 535 bytes")
    return len(raw).to_bytes(2, "big") + raw


def decode(raw: bytes) -> dict[int, Any]:
    try:
        pdu = cbor.decode(raw)
    except cbor.CborError as err:
        raise PduError("malformed", str(err)) from err
    if not isinstance(pdu, dict) or pdu.get(0) not in NAMES:
        raise PduError("malformed", "not a PDU of a known type")
    return pdu


class Reader:
    """Bytes from the link in, whole PDUs out; refuses a frame over `max_pdu` from its length alone."""

    def __init__(self, max_pdu: int = MY_MAX_PDU) -> None:
        self.max_pdu = max_pdu
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[dict[int, Any]]:
        self._buf += data
        out = []
        while len(self._buf) >= 2:
            n = int.from_bytes(self._buf[:2], "big")
            if n == 0:
                raise PduError("malformed", "a frame of length 0")
            if n > self.max_pdu:
                raise PduError("too-large", f"a PDU of {n} bytes")
            if len(self._buf) < 2 + n:
                break
            raw = bytes(self._buf[2:2 + n])
            del self._buf[:2 + n]
            out.append(decode(raw))
        return out

    @property
    def pending(self) -> int:
        return len(self._buf)


def error(code: str, text: str = "", cid: bytes | None = None, fatal: bool = True) -> dict[int, Any]:
    p: dict[int, Any] = {0: ERROR, 1: CODES.get(code, 19)}
    if text:
        p[2] = text
    if cid is not None:
        p[3] = cid
    if not fatal:
        p[4] = False
    elif text or cid is not None:
        p[4] = True
    return p


def cut_subject(subject: str, limit: int = 40) -> str:
    """The longest start of the subject that is at most `limit` bytes of UTF-8, cut between scalar values."""
    raw = subject.encode("utf-8")
    if len(raw) <= limit:
        return subject
    raw = raw[:limit]
    for _ in range(4):  # a character cut off at the end: drop its bytes (at most three)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raw = raw[:-1]
    return raw.decode("utf-8", "ignore")


def describe(pdu: dict[int, Any]) -> str:
    """A short line for the session log."""
    kind = pdu.get(0)
    name = NAMES.get(kind, str(kind))
    if kind == MSG:
        return f"MSG {len(pdu.get(4, b''))} B at {pdu.get(2)} of {pdu.get(3)}"
    if kind == ERROR:
        return f"ERROR {ERRORS.get(pdu.get(1), pdu.get(1))} {pdu.get(2, '')}".strip()
    if kind == WELCOME:
        return f"WELCOME status {pdu.get(3)}, {len(pdu.get(7, []))} waiting"
    if kind == NOTICE:
        return f"NOTICE {pdu.get(1, '')}"
    return name
