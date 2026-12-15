"""RadioPost messages (RP-2): the CBOR map, its content ID and its air form."""

from __future__ import annotations

import base64
import time
import unicodedata
import zlib
from dataclasses import dataclass, field
from typing import Any

from . import cbor
from .crypto import sha256

MAX_CANONICAL = 16 * 1024 * 1024  # a station may refuse what inflates past this (RP-2 §5)
COMPRESSIONS = (0, 1)  # none and raw DEFLATE: what every station takes (Zstandard is optional)

# keys (RP-2 §2)
V, FROM, TO, CC, DATE, SUBJECT, BODY, FILES, PRIORITY, REPLY_TO, FLAGS, HELD, FORM = range(1, 14)
FLAG_TRIMMED, FLAG_HELD = 1, 2


class MessageError(ValueError):
    """A message or air form to refuse; `code` is the RP-0 §9.3 name (`malformed`, `too-large`)."""

    def __init__(self, code: str, text: str = "") -> None:
        super().__init__(text or code)
        self.code = code


def normalise_text(text: str) -> str:
    """NFC with LF line endings (RP-0 §4.3): CR LF, then a CR alone, become LF."""
    return unicodedata.normalize("NFC", (text or "").replace("\r\n", "\n").replace("\r", "\n"))


def content_id(canonical: bytes) -> bytes:
    """The first 12 bytes of SHA-256 of the canonical encoding (RP-2 §3)."""
    return sha256(canonical)[:12]


def id_text(cid: bytes) -> str:
    """A content ID in text: base32, lowercase, no padding, 20 characters (RP-0 §6.3)."""
    return base64.b32encode(cid).decode("ascii").rstrip("=").lower()


def id_from_text(text: str) -> bytes | None:
    """The 12 bytes of a content ID's text; None when it is not one (another length, case or alphabet, or the
    last character's spare bits set)."""
    if not isinstance(text, str) or len(text) != 20 or text != text.lower():
        return None
    try:
        raw = base64.b32decode(text.upper() + "====")
    except ValueError:
        return None
    return raw if len(raw) == 12 and id_text(raw) == text else None


@dataclass
class Message:
    """A message as it is written; `extra` keeps keys this version does not know (they are part of the ID)."""

    sender: str
    to: list[str]
    subject: str = ""
    body: str = ""
    date: int = 0
    cc: list[str] = field(default_factory=list)
    files: list[dict[int, Any]] = field(default_factory=list)  # {1: name, 2: type, 3: data}
    priority: int = 0
    reply_to: bytes | None = None
    flags: int = 0
    held: list[dict[int, Any]] = field(default_factory=list)  # {1: name, 2: type, 3: size, 4: ref}
    form: dict[int, Any] | None = None
    extra: dict[int, Any] = field(default_factory=dict)

    @classmethod
    def new(cls, sender: str, to: list[str], subject: str, body: str, *, cc: list[str] | None = None,
            priority: int = 0, reply_to: bytes | None = None, date: int | None = None) -> Message:
        """A message to send: addresses in lowercase, text in NFC with LF (RP-0 §6.2, §4.3)."""
        return cls(sender=sender.strip().lower(), to=[a.strip().lower() for a in to if a.strip()],
                   cc=[a.strip().lower() for a in (cc or []) if a.strip()], subject=normalise_text(subject),
                   body=normalise_text(body), date=int(time.time() if date is None else date), priority=priority,
                   reply_to=reply_to)

    def to_map(self) -> dict[int, Any]:
        m: dict[int, Any] = dict(self.extra)
        m.update({V: 1, FROM: self.sender, TO: list(self.to), DATE: int(self.date), SUBJECT: self.subject,
                  BODY: self.body})
        if self.cc:
            m[CC] = list(self.cc)
        if self.files:
            m[FILES] = self.files
        if self.priority:
            m[PRIORITY] = self.priority
        if self.reply_to is not None:
            m[REPLY_TO] = self.reply_to
        if self.flags:
            m[FLAGS] = self.flags
        if self.held:
            m[HELD] = self.held
        if self.form is not None:
            m[FORM] = self.form
        return m

    def canonical(self) -> bytes:
        return cbor.encode(self.to_map())

    @property
    def id(self) -> bytes:
        return content_id(self.canonical())

    @classmethod
    def from_map(cls, m: Any) -> Message:
        """Checked as RP-2 §2 says: every required key, each defined key of its type; nothing more."""
        if not isinstance(m, dict):
            raise MessageError("malformed", "a message is a map")
        for key, kind in ((V, int), (FROM, str), (TO, list), (DATE, int), (SUBJECT, str), (BODY, str)):
            if key not in m or not isinstance(m[key], kind) or isinstance(m[key], bool):
                raise MessageError("malformed", f"key {key} missing or of the wrong type")
        _texts(m[TO])
        if CC in m:
            if not isinstance(m[CC], list):
                raise MessageError("malformed", "cc")
            _texts(m[CC])
        for key, kind in ((PRIORITY, int), (FLAGS, int)):
            if key in m and (not isinstance(m[key], int) or isinstance(m[key], bool) or m[key] < 0):
                raise MessageError("malformed", f"key {key} of the wrong type")
        if FILES in m:
            _parts(m[FILES], ((1, str), (2, str), (3, bytes)))
        if HELD in m:
            _parts(m[HELD], ((1, str), (2, str), (3, int), (4, bytes)))
        if REPLY_TO in m and (not isinstance(m[REPLY_TO], bytes) or len(m[REPLY_TO]) != 12):
            raise MessageError("malformed", "reply_to")
        if FORM in m:
            f = m[FORM]
            if (not isinstance(f, dict) or not isinstance(f.get(1), bytes) or len(f[1]) != 8
                    or not isinstance(f.get(2), dict) or not all(isinstance(k, int) for k in f[2])):
                raise MessageError("malformed", "form")
        known = {V, FROM, TO, CC, DATE, SUBJECT, BODY, FILES, PRIORITY, REPLY_TO, FLAGS, HELD, FORM}
        return cls(sender=m[FROM], to=list(m[TO]), cc=list(m.get(CC, [])), date=m[DATE], subject=m[SUBJECT],
                   body=m[BODY], files=list(m.get(FILES, [])), priority=m.get(PRIORITY, 0),
                   reply_to=m.get(REPLY_TO), flags=m.get(FLAGS, 0), held=list(m.get(HELD, [])),
                   form=m.get(FORM), extra={k: v for k, v in m.items() if k not in known})

    # ─── what a client shows ─────────────────────────────────────────────

    def to_json(self) -> dict[str, Any]:
        """For the app's own store (JSON): the canonical encoding keeps everything exactly."""
        return {"cbor": base64.b64encode(self.canonical()).decode("ascii")}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Message:
        return decode_canonical(base64.b64decode(d["cbor"]))


def _texts(items: list) -> None:
    if not all(isinstance(a, str) for a in items):
        raise MessageError("malformed", "an address that is not text")


def _parts(items: Any, keys: tuple[tuple[int, type], ...]) -> None:
    if not isinstance(items, list):
        raise MessageError("malformed", "files")
    for item in items:
        if not isinstance(item, dict):
            raise MessageError("malformed", "a file that is not a map")
        for key, kind in keys:
            if not isinstance(item.get(key), kind) or isinstance(item.get(key), bool):
                raise MessageError("malformed", "a file without its keys")


def decode_canonical(canonical: bytes) -> Message:
    """A message from its canonical encoding (refused when the encoding is not deterministic)."""
    try:
        m = cbor.decode(canonical)
    except cbor.CborError as err:
        raise MessageError("malformed", str(err)) from err
    return Message.from_map(m)


# ─── the air form (RP-2 §4) ───────────────────────────────────────────────


def air_form(canonical: bytes, compressions: tuple[int, ...] | list[int] = COMPRESSIONS) -> bytes:
    """The fewest bytes among the compressions both ends take (0 and 1 here)."""
    best = b"\x00" + canonical
    if 1 in compressions:
        c = zlib.compressobj(9, zlib.DEFLATED, -15)
        deflated = b"\x01" + c.compress(canonical) + c.flush()
        if len(deflated) < len(best):
            best = deflated
    return best


def from_air(air: bytes, limit: int = MAX_CANONICAL) -> tuple[bytes, Message]:
    """(canonical encoding, message) of an air form; MessageError `malformed` or `too-large`."""
    if not air:
        raise MessageError("malformed", "an empty air form")
    kind, rest = air[0], air[1:]
    if kind == 0:
        canonical = bytes(rest)
    elif kind == 1:
        d = zlib.decompressobj(-15)
        try:
            canonical = d.decompress(rest, limit + 1)
        except zlib.error as err:
            raise MessageError("malformed", "not a DEFLATE stream") from err
        if len(canonical) > limit:
            raise MessageError("too-large", "it inflates past the limit")
        if not d.eof:
            raise MessageError("malformed", "a DEFLATE stream cut short")
        if d.unused_data:
            raise MessageError("malformed", "bytes after the DEFLATE stream")
    else:
        raise MessageError("malformed", f"compression {kind} is not taken")
    if len(canonical) > limit:
        raise MessageError("too-large", "past the limit")
    return canonical, decode_canonical(canonical)


def check_air(air: bytes, cid: bytes) -> Message:
    """An air form checked against the content ID it was sent under (RP-3 §5.4)."""
    canonical, msg = from_air(air)
    if content_id(canonical) != cid:
        raise MessageError("malformed", "the content ID does not match")
    return msg
