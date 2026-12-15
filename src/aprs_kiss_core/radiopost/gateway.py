"""The gateway's side of a session (RP-3, RP-5 §5): answer a user's call, pass it to the user's post office.

A gateway acts for a user only inside that user's session: the post office opens it from the user's signed
statement, says what waits and what of the offers it takes, gives the waiting messages, takes what the user
sends and is told what was picked up. The gateway here is online: when the post office cannot be reached the
caller is told so (`post-office-unreachable`) – holding mail for a cut-off gateway (RP-7) is for later.

Written without I/O of its own: `feed()` takes the bytes the link brought and gives the bytes to send; the
post office is reached through a `Backend` (an RP-5 client, or a fake in the tests).
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import identity, message, pdu
from .client import piece_size
from .crypto import sha256
from .identity import Statement

LIST_LIMIT = 20  # waiting messages listed in one WELCOME; the rest is counted in `more`
UPLOAD_KEEP = 24 * 3600  # pieces of an upload kept to resume (RP-3 §7)


class BackendError(Exception):
    """The post office refused, or could not be reached; `code` is the RP-0 §9.3 name."""

    def __init__(self, code: str, text: str = "") -> None:
        super().__init__(text or code)
        self.code = code


@dataclass
class Opened:
    """The post office's answer to a session opened (RP-5 §5.2), in bytes and integers."""

    session: str
    waiting: list[dict[str, Any]]  # serial, id (bytes), from, subject, size, priority, held, third_party
    accept: list[tuple[bytes, int]]
    decline: list[tuple[bytes, str]]
    more: int = 0
    credential: bytes | None = None


class Backend(Protocol):
    async def open(self, *, statement: bytes, signature: bytes, credential: bytes, started: int,
                   gateway_session: str, cursor: int, partials: list[tuple[bytes, int]],
                   renew: bool) -> Opened: ...

    async def waiting_page(self, session: str, after: int, limit: int) -> tuple[list[dict[str, Any]], int]: ...

    async def message(self, session: str, serial: int) -> bytes: ...

    async def hand_in(self, session: str, messages: list[tuple[bytes, bytes]]) -> list[tuple[bytes, str, str]]: ...

    async def pickups(self, session: str, serials: list[int]) -> None: ...

    async def files(self, session: str, files: list[tuple[int, bytes]]) -> str: ...

    async def close(self, session: str) -> None: ...


@dataclass
class GatewayState:
    """What a gateway keeps between sessions: callers' credentials by hash, nonces seen, uploads in part."""

    credentials: dict[bytes, bytes] = field(default_factory=dict)
    replay: identity.ReplayCache = field(default_factory=identity.ReplayCache)
    uploads: dict[tuple[str, bytes], tuple[float, bytes]] = field(default_factory=dict)

    def upload_held(self, address: str, cid: bytes, now: float) -> bytes:
        for k in [k for k, (t, _) in self.uploads.items() if now - t > UPLOAD_KEEP]:
            del self.uploads[k]
        held = self.uploads.get((address.lower(), cid))
        return held[1] if held else b""


class GatewaySession:
    def __init__(self, callsign: str, backend: Backend, state: GatewayState, *,
                 clock: Callable[[], float] = time.time, session_id: bytes | None = None,
                 challenge: Callable[[], bytes] = lambda: os.urandom(16), max_pdu: int = pdu.MY_MAX_PDU,
                 list_limit: int = LIST_LIMIT, on_event: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.callsign = callsign.upper()
        self.backend = backend
        self.state = state
        self.clock = clock
        self.session_id = session_id or os.urandom(8)
        self._new_challenge = challenge
        self.max_pdu = max_pdu
        self.list_limit = list_limit
        self.on_event = on_event or (lambda _k, _d: None)
        self.reader = pdu.Reader(max_pdu)
        self.peer_max = pdu.MIN_PDU
        self.log: list[str] = []
        self.finished = False
        self.caller: str | None = None  # the address, once authenticated
        self.operator: str | None = None
        # in the session
        self._hello: dict[int, Any] | None = None
        self._credential: bytes | None = None
        self._challenge: bytes | None = None
        self._started = 0
        self._po: str | None = None  # the post office's session
        self._waiting: list[dict[str, Any]] = []
        self._listed: dict[int, dict[str, Any]] = {}
        self._accepted: dict[bytes, int] = {}
        self._uploads: dict[bytes, bytearray] = {}
        self._totals: dict[bytes, int] = {}
        self._complete: list[tuple[bytes, bytes]] = []  # uploads whole, not yet handed in
        self._failed: dict[bytes, str] = {}
        self._sent_serials: dict[bytes, int] = {}
        self.picked_up: list[int] = []
        self.handed_in: list[bytes] = []

    # ─── the link ───────────────────────────────────────────────────────

    def _out(self, pdus: list[dict[int, Any]]) -> bytes:
        for p in pdus:
            self.log.append("→ " + pdu.describe(p))
        return b"".join(pdu.frame(p) for p in pdus)

    async def feed(self, data: bytes) -> bytes:
        if self.finished:
            return b""
        try:
            pdus = self.reader.feed(data)
        except pdu.PduError as err:
            self.finished = True
            return self._out([pdu.error(err.code, str(err))])
        out: list[dict[int, Any]] = []
        for p in pdus:
            self.log.append("← " + pdu.describe(p))
            try:
                out += await self._handle(p)
            except BackendError as err:
                self.finished = True
                out.append(pdu.error(err.code, str(err)))
            if self.finished:
                break
        return self._out(out) if out else b""

    async def link_lost(self) -> None:
        """The link ended (the caller hung up, or it broke): keep upload pieces, close the post office's session."""
        now = self.clock()
        if self.caller:
            for cid, buf in self._uploads.items():
                if buf and len(buf) < self._totals.get(cid, 0):
                    self.state.uploads[(self.caller.lower(), cid)] = (now, bytes(buf))
        self.finished = True
        if self._po:
            try:
                await self.backend.close(self._po)
            except BackendError:
                pass
            self._po = None

    # ─── PDUs ───────────────────────────────────────────────────────────

    async def _handle(self, p: dict[int, Any]) -> list[dict[int, Any]]:
        kind = p[0]
        if kind == pdu.HELLO:
            return await self._on_hello(p)
        if kind == pdu.AUTH:
            if self._hello is None or self._challenge is None or not isinstance(p.get(1), bytes):
                return self._fatal("malformed", "AUTH without a challenge")
            return await self._open(p[1], challenge=self._challenge)
        if kind == pdu.CREDENTIAL:
            if self._hello is None or not isinstance(p.get(1), bytes):
                return self._fatal("malformed")
            self._credential = p[1]
            return await self._authenticate()
        if self._po is None:
            return self._fatal("not-authorized", "not authenticated")
        if kind == pdu.MSG:
            return self._on_msg(p)
        if kind == pdu.RECEIPT:
            await self._on_receipt(p)
            return []
        if kind == pdu.REQUEST:
            return await self._on_request(p)
        if kind == pdu.DONE:
            return await self._receipt()
        if kind == pdu.ERROR:
            if p.get(4, True):
                self.finished = True
            return []
        return []

    def _fatal(self, code: str, text: str = "") -> list[dict[int, Any]]:
        self.finished = True
        return [pdu.error(code, text)]

    async def _on_hello(self, p: dict[int, Any]) -> list[dict[int, Any]]:
        if self._hello is not None:
            return self._fatal("malformed", "a second HELLO")
        versions = p.get(1)
        if not (isinstance(versions, list) and len(versions) == 2 and versions[0] <= pdu.PROTOCOL <= versions[1]):
            return self._fatal("unsupported-version")
        if p.get(2, 0) != 0:
            return self._fatal("refused-by-policy", "forwarding between gateways is not taken here")
        for key, kind in ((3, str), (4, str), (5, str), (6, int), (7, bytes), (8, list), (9, int), (10, int)):
            if not isinstance(p.get(key), kind):
                return self._fatal("malformed", f"HELLO key {key}")
        if p[5].upper() != self.callsign:
            return self._fatal("not-authorized", f"this is {self.callsign}")
        self._hello = p
        self._started = int(self.clock())
        caps = p.get(12)
        if isinstance(caps, dict) and isinstance(caps.get(2), int):
            self.peer_max = max(pdu.MIN_PDU, caps[2])
        if isinstance(p.get(13), bytes):
            self._credential = p[13]
        elif isinstance(p.get(14), bytes):
            self._credential = self.state.credentials.get(p[14])
        self.operator, self.caller = p[4], None
        self.on_event("call", {"address": p[3], "operator": p[4]})
        return await self._authenticate()

    def _welcome(self, status: int, extra: dict[int, Any] | None = None) -> dict[int, Any]:
        w: dict[int, Any] = {0: pdu.WELCOME, 1: pdu.PROTOCOL, 2: self.session_id, 3: status}
        w.update(extra or {})
        w[9] = {1: [0, 1], 2: self.max_pdu}
        w[10] = int(self.clock())
        w[11] = True
        w[12] = bool(self._credential and _cred_hash(self._credential) in self.state.credentials)
        return w

    async def _authenticate(self) -> list[dict[int, Any]]:
        hello = self._hello
        assert hello is not None
        if self._credential is None:
            return [self._welcome(pdu.SEND_CREDENTIAL)]
        if not isinstance(hello.get(15), bytes):
            return self._ask_challenge()
        return await self._open(hello[15])

    def _ask_challenge(self) -> list[dict[int, Any]]:
        self._challenge = self._new_challenge()
        return [self._welcome(pdu.SIGN, {4: self._challenge})]

    def _statement(self, challenge: bytes | None) -> Statement:
        h = self._hello
        assert h is not None
        ids = [o[0] for o in h[8]]
        if challenge is not None:
            return Statement(h[3], h[4], h[5], ids, challenge=challenge)
        return Statement(h[3], h[4], h[5], ids, time=h[6], nonce=h[7])

    async def _open(self, signature: bytes, challenge: bytes | None = None) -> list[dict[int, Any]]:
        h = self._hello
        assert h is not None and self._credential is not None
        statement = self._statement(challenge)
        if challenge is None and self.state.replay.seen(h[3], h[7], self._started):
            return self._ask_challenge()
        caps = h.get(12) if isinstance(h.get(12), dict) else {}
        try:
            opened = await self.backend.open(
                statement=statement.encode(), signature=signature, credential=self._credential,
                started=self._started, gateway_session=self.session_id.hex(), cursor=h[9],
                partials=[(cid, int(off)) for cid, off in h.get(11, []) or []], renew=bool(caps.get(3)))
        except BackendError as err:
            if err.code == "time-skew" and challenge is None:
                return self._ask_challenge()
            return self._fatal(err.code, str(err))
        if challenge is None:
            self.state.replay.add(h[3], h[7], self._started)
        self.state.credentials[_cred_hash(self._credential)] = self._credential
        self._po = opened.session
        self.caller = h[3]
        self.on_event("authenticated", {"address": h[3], "operator": h[4]})
        return await self._ready(opened)

    async def _ready(self, opened: Opened) -> list[dict[int, Any]]:
        h = self._hello
        assert h is not None
        now = self.clock()
        accept = []
        for cid, offset in opened.accept:
            held = self.state.upload_held(h[3], cid, now)
            offset = max(offset, len(held))
            if held:
                self._uploads[cid] = bytearray(held)
            self._accepted[cid] = offset
            accept.append([cid, offset])
        self._waiting = list(opened.waiting)
        listed = self._waiting[:self.list_limit]
        more = max(0, len(self._waiting) - len(listed)) + opened.more
        self._listed = {w["serial"]: w for w in listed}
        out: list[dict[int, Any]] = [self._welcome(
            pdu.READY, {5: accept, 6: [[cid, pdu.CODES.get(code, 13)] for cid, code in opened.decline],
                        7: [self._entry(w) for w in listed], 8: more})]
        if opened.credential:
            out.append({0: pdu.CREDENTIAL, 1: opened.credential})
        auto = h[10]
        partials = {cid: int(off) for cid, off in h.get(11, []) or []}
        for entry in listed:
            if entry["size"] <= auto or entry["id"] in partials:
                out += await self._send_message(entry, partials.get(entry["id"], 0))
        out.append({0: pdu.DONE})
        return out

    @staticmethod
    def _entry(w: dict[str, Any]) -> list[Any]:
        flags = (pdu.W_HELD if w.get("held") else 0) | (pdu.W_THIRD_PARTY if w.get("third_party") else 0)
        return [w["serial"], w["id"], w["from"], pdu.cut_subject(w.get("subject", "")), w["size"],
                w.get("priority", 0), flags]

    async def _send_message(self, entry: dict[str, Any], offset: int = 0) -> list[dict[int, Any]]:
        air = await self.backend.message(self._po or "", entry["serial"])
        if offset >= len(air):
            offset = 0
        size = piece_size(self.peer_max, len(air) - offset)
        out = []
        for at in range(offset, len(air), size):
            out.append({0: pdu.MSG, 1: entry["id"], 2: at, 3: len(air), 4: air[at:at + size], 5: entry["serial"]})
        self._sent_serials[entry["id"]] = entry["serial"]
        return out

    def _on_msg(self, p: dict[int, Any]) -> list[dict[int, Any]]:
        cid, offset, total, data = p.get(1), p.get(2), p.get(3), p.get(4)
        if not (isinstance(cid, bytes) and isinstance(offset, int) and isinstance(total, int)
                and isinstance(data, bytes)):
            return self._fatal("malformed", "MSG")
        if cid not in self._accepted:
            self._failed[cid] = "not-authorized"
            return []
        buf = self._uploads.setdefault(cid, bytearray())
        if offset != len(buf):
            if offset == 0:
                buf.clear()
            else:
                return []  # a gap: what is held is receipted as partial
        buf += data
        self._totals[cid] = total
        if len(buf) >= total:
            air = bytes(buf[:total])
            try:
                message.check_air(air, cid)
            except message.MessageError as err:
                self._failed[cid] = err.code
                self._uploads.pop(cid, None)
                return []
            self._complete.append((cid, air))
            self._uploads.pop(cid, None)
        return []

    async def _on_receipt(self, p: dict[int, Any]) -> None:
        serials = [self._sent_serials[cid] for cid in p.get(1, []) or [] if cid in self._sent_serials]
        if serials and self._po:
            await self.backend.pickups(self._po, serials)
            self.picked_up += serials
            self.on_event("picked_up", {"serials": serials})

    async def _receipt(self) -> list[dict[int, Any]]:
        """What the caller is owed for its MSGs: hand them in, then the RECEIPT."""
        complete: list[bytes] = []
        failed = dict(self._failed)
        if self._complete and self._po:
            results = await self.backend.hand_in(self._po, self._complete)
            for cid, status, code in results:
                if status in ("accepted", "duplicate"):
                    complete.append(cid)
                    self.handed_in.append(cid)
                else:
                    failed[cid] = code or "refused-by-policy"
            self.on_event("handed_in", {"count": len(complete)})
        partial = [[cid, len(buf)] for cid, buf in self._uploads.items() if buf]
        self._complete, self._failed = [], {}
        if not (complete or failed or partial):
            return []
        r: dict[int, Any] = {0: pdu.RECEIPT}
        if complete:
            r[1] = complete
        if partial:
            r[2] = partial
        if failed:
            r[3] = [[cid, pdu.CODES.get(code, 13)] for cid, code in failed.items()]
        return [r]

    async def _on_request(self, p: dict[int, Any]) -> list[dict[int, Any]]:
        out = await self._receipt()
        if p.get(3):  # the waiting messages not listed yet
            after = max(self._listed) if self._listed else 0
            page, more = await self.backend.waiting_page(self._po or "", after, self.list_limit)
            for w in page:
                self._listed[w["serial"]] = w
            out.append(self._welcome(pdu.READY, {5: [], 6: [], 7: [self._entry(w) for w in page], 8: more}))
        for serial in p.get(1, []) or []:
            entry = self._listed.get(serial)
            if entry is not None:
                out += await self._send_message(entry)
        files = [(s, ref) for s, ref in p.get(2, []) or []]
        if files:
            try:
                text = await self.backend.files(self._po or "", files)
            except BackendError as err:
                text = f"Attachments not asked for: {err}"
            out.append({0: pdu.NOTICE, 1: text})
        out.append({0: pdu.DONE})
        return out


def _cred_hash(raw: bytes) -> bytes:
    return sha256(raw)[:8]  # Credential.hash, for raw bytes (RP-1 §4.3)
