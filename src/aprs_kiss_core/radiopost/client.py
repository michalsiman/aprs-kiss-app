"""The client's side of a session (RP-3): call a gateway, send the outbox, pick up mail.

Written without I/O: `start()` gives the bytes of the first transmission, `feed()` takes what the link brought
and gives what to send back. When `finished` is set the caller hangs up (RP-3 §8). What came of it – messages
received, sent, partly moved, a new credential, the gateway's notices – is kept on the object for the app to
store.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import identity, message, pdu
from .identity import Credential, Statement

def send_order(outbox: list["Outgoing"]) -> list["Outgoing"]:
    """Priority 2, then 1, then 0; within one, the oldest first (RP-3 §6.1)."""
    return sorted(outbox, key=lambda o: (-o.priority, o.date))


PIECE = 960  # a piece of a message too large for one PDU: small, so a broken link loses little (RP-3 §2)


def piece_size(max_pdu: int, total: int) -> int:
    """The whole message when it fits in one PDU the other station takes, else pieces of 960 bytes."""
    return total if total + 64 <= max_pdu else PIECE


@dataclass
class Outgoing:
    """A message in the outbox, with the air form it goes in (kept, so a resumed upload joins up)."""

    id: bytes
    air: bytes
    priority: int = 0
    date: int = 0
    to: list[str] = field(default_factory=list)


@dataclass
class Received:
    id: bytes
    serial: int | None
    air: bytes
    canonical: bytes
    msg: message.Message


@dataclass
class Account:
    """What the client signs with: its account, operator callsign, device seed and credential."""

    address: str
    operator: str
    seed: bytes
    credential: bytes

    @property
    def cred(self) -> Credential:
        return Credential.parse(self.credential)


class ClientSession:
    """One session with a gateway (or with another client answering, RP-3 §10, when `keys` is given)."""

    def __init__(self, account: Account, called: str, outbox: list[Outgoing], *, now: float,
                 cursor: int = 0, auto: int = 1000, partials: dict[bytes, bytes] | None = None,
                 send_credential: bool = True, sign: bool = True, nonce: bytes | None = None,
                 renew: bool = False, keys: identity.KeyStore | None = None,
                 choose: Callable[[list[list[Any]]], list[int]] | None = None, max_pdu: int = pdu.MY_MAX_PDU,
                 compressions: tuple[int, ...] = (0, 1)) -> None:
        self.account = account
        self.called = called.upper()
        self.outbox = list(outbox)  # offered in this order: put it in send_order() first
        self.now = now
        self.cursor = cursor
        self.auto = auto
        self.partials = dict(partials or {})  # id → the bytes held of a message picked up in part
        self.send_credential = send_credential
        self.sign = sign
        self.nonce = nonce or os.urandom(8)
        self.renew = renew
        self.keys = keys  # set: the station called is another client and proves itself (RP-3 §10)
        self.choose = choose or (lambda waiting: [])
        self.max_pdu = max_pdu
        self.compressions = compressions
        self.reader = pdu.Reader(max_pdu)
        self.peer_max = pdu.MIN_PDU
        # what came of it
        self.received: list[Received] = []
        self.sent: list[bytes] = []  # receipted complete by the station called
        self.queued: list[bytes] = []  # receipted by a cut-off gateway: only queued, offered again later
        self.failed: dict[bytes, str] = {}
        self.declined: dict[bytes, str] = {}
        self.waiting: list[list[Any]] = []
        self.more = 0
        self.online = True
        self.new_credential: bytes | None = None
        self.notices: list[str] = []
        self.error: str | None = None
        self.finished = False
        self.peer: Credential | None = None  # the station called, when it proved itself
        self.proof: tuple[bytes, bytes] | None = None  # its statement and signature (RP-1 §6.4)
        self.log: list[str] = []
        # in the session
        self._state = "hello"
        self._accept: dict[bytes, int] = {}
        self._pieces: dict[bytes, bytearray] = {}
        self._totals: dict[bytes, int] = {}
        self._serials: dict[bytes, int] = {}
        self._complete_unreceipted: list[bytes] = []
        self._partial_unreceipted: dict[bytes, int] = {}
        self._failed_unreceipted: dict[bytes, str] = {}
        self._sent_msgs: set[bytes] = set()
        self._requested: set[int] = set()
        self._done_sent = False

    # ─── the statement ──────────────────────────────────────────────────

    def _offers(self) -> list[Outgoing]:
        return self.outbox

    def statement(self, challenge: bytes | None = None) -> Statement:
        ids = [o.id for o in self._offers()]
        if challenge is not None:
            return Statement(self.account.address, self.account.operator, self.called, ids, challenge=challenge)
        return Statement(self.account.address, self.account.operator, self.called, ids, time=int(self.now),
                         nonce=self.nonce)

    def hello(self) -> dict[int, Any]:
        cred = self.account.credential
        p: dict[int, Any] = {
            0: pdu.HELLO, 1: [pdu.PROTOCOL, pdu.PROTOCOL], 2: 0, 3: self.account.address, 4: self.account.operator,
            5: self.called, 6: int(self.now), 7: self.nonce,
            8: [[o.id, len(o.air), o.priority] for o in self._offers()], 9: self.cursor, 10: self.auto,
        }
        if self.partials:
            p[11] = [[cid, len(data)] for cid, data in self.partials.items()]
        caps: dict[int, Any] = {1: list(sorted({0, 1, *self.compressions})), 2: self.max_pdu}
        if self.renew:
            caps[3] = True
        p[12] = caps
        if self.send_credential:
            p[13] = cred
        else:
            p[14] = Credential.parse(cred).hash
        if self.sign:
            p[15] = self.statement().sign(self.account.seed)
        return p

    def start(self) -> bytes:
        self._state = "welcome"
        return self._out([self.hello()])

    # ─── the link ───────────────────────────────────────────────────────

    def _out(self, pdus: list[dict[int, Any]]) -> bytes:
        for p in pdus:
            self.log.append("→ " + pdu.describe(p))
        return b"".join(pdu.frame(p) for p in pdus)

    def feed(self, data: bytes) -> bytes:
        """Bytes from the station called; the bytes to send it (empty: nothing yet, or `finished`)."""
        if self.finished:
            return b""
        try:
            pdus = self.reader.feed(data)
        except pdu.PduError as err:
            return self._fail(err.code, str(err))
        out: list[dict[int, Any]] = []
        for p in pdus:
            self.log.append("← " + pdu.describe(p))
            out += self._handle(p)
            if self.finished:
                break
        return self._out(out) if out else b""

    def _fail(self, code: str, text: str = "") -> bytes:
        self.error = code if not text else f"{code}: {text}"
        self.finished = True
        return self._out([pdu.error(code, text)])

    def link_lost(self) -> None:
        """The link broke: keep the pieces received whole (RP-3 §7)."""
        self._keep_partials()
        self.finished = True

    def _keep_partials(self) -> None:
        for cid, data in self._pieces.items():
            if data and cid not in {r.id for r in self.received}:
                self.partials[cid] = bytes(data)

    # ─── PDUs ───────────────────────────────────────────────────────────

    def _handle(self, p: dict[int, Any]) -> list[dict[int, Any]]:
        kind = p[0]
        if kind == pdu.ERROR:
            self.error = pdu.ERRORS.get(p.get(1), str(p.get(1)))
            if p.get(2):
                self.error += f": {p[2]}"
            if p.get(4, True):
                self._keep_partials()
                self.finished = True
            elif p.get(3) is not None:
                self.failed[p[3]] = pdu.ERRORS.get(p.get(1), "")
            return []
        if kind == pdu.NOTICE:
            self.notices.append(str(p.get(1, "")))
            return []
        if kind == pdu.CREDENTIAL:
            if isinstance(p.get(1), bytes):
                self.new_credential = p[1]
            return []
        if kind == pdu.WELCOME:
            return self._welcome(p)
        if kind == pdu.MSG:
            self._msg(p)
            return []
        if kind == pdu.RECEIPT:
            self._receipt(p)
            return self._after_receipt()
        if kind == pdu.DONE:
            return self._their_done()
        self.error = f"unexpected {pdu.NAMES.get(kind)}"
        return []

    def _welcome(self, p: dict[int, Any]) -> list[dict[int, Any]]:
        if self._state not in ("welcome", "more"):
            return []
        if isinstance(p.get(9), dict) and isinstance(p[9].get(2), int):
            self.peer_max = max(pdu.MIN_PDU, p[9][2])
        status = p.get(3)
        if status == pdu.SIGN:
            challenge = p.get(4)
            if not isinstance(challenge, bytes):
                return [pdu.error("malformed", "no challenge")]
            self._challenge = challenge
            return [{0: pdu.AUTH, 1: self.statement(challenge).sign(self.account.seed)}]
        if status == pdu.SEND_CREDENTIAL:
            return [{0: pdu.CREDENTIAL, 1: self.account.credential}]
        if status != pdu.READY:
            self.error = "unknown WELCOME status"
            self.finished = True
            return []
        if self._state == "more":  # the next page of the waiting list
            self.waiting += [list(w) for w in p.get(7, [])]
            self.more = int(p.get(8, 0) or 0)
            self._state = "theirs"
            return []
        self.online = bool(p.get(11, True))
        if self.keys is not None and not self._check_called(p):
            return [pdu.error("signature-invalid", "the station called did not prove itself")]
        for cid, offset in p.get(5, []) or []:
            self._accept[cid] = int(offset)
        for cid, code in p.get(6, []) or []:
            self.declined[cid] = pdu.ERRORS.get(code, str(code))
            if self.declined[cid] == "already-have":
                (self.sent if self.online or self.peer else self.queued).append(cid)
        self.waiting = [list(w) for w in p.get(7, []) or []]
        self.more = int(p.get(8, 0) or 0)
        for w in self.waiting:
            self._serials[w[1]] = w[0]
        self._state = "theirs"  # their MSGs and DONE follow
        return []

    def _check_called(self, p: dict[int, Any]) -> bool:
        """A client called directly proves itself: its credential and a statement over our nonce (RP-3 §10)."""
        try:
            cred = Credential.parse(p[13])
            st = Statement(cred.address, cred.operator, self.account.operator,
                           [w[1] for w in p.get(7, []) or []], time=p.get(10), nonce=self.nonce)
            identity.verify_statement(st, p[15], cred, self.keys, self.now, self.account.operator, "client",
                                      sent_nonce=self.nonce, needs=("send",) if st.messages else ())
        except (KeyError, TypeError, identity.IdentityError):
            self.error = "the station called did not prove itself"
            self.finished = True
            return False
        self.peer, self.proof = cred, (st.encode(), p[15])
        return True

    def _msg(self, p: dict[int, Any]) -> None:
        cid, offset, total, data = p.get(1), p.get(2), p.get(3), p.get(4)
        if not (isinstance(cid, bytes) and isinstance(offset, int) and isinstance(total, int)
                and isinstance(data, bytes)):
            return
        if 5 in p:
            self._serials[cid] = p[5]
        buf = self._pieces.get(cid)
        if buf is None:
            held = self.partials.get(cid, b"")
            buf = self._pieces[cid] = bytearray(held if offset == len(held) else b"")
        if offset != len(buf):
            return  # not the next piece: ignored, asked again another time
        buf += data
        self._totals[cid] = total
        if len(buf) < total:
            self._partial_unreceipted[cid] = len(buf)
            return
        self._partial_unreceipted.pop(cid, None)
        air = bytes(buf)
        try:
            canonical, msg = message.from_air(air)
            if message.content_id(canonical) != cid:
                raise message.MessageError("malformed", "the content ID does not match")
        except message.MessageError as err:
            self._failed_unreceipted[cid] = err.code
            self._pieces.pop(cid, None)
            self.partials.pop(cid, None)
            return
        if self.peer is not None and not _addressed_to(msg, self.account.address):
            pass  # a station called directly hands over what its user wrote us; anything else still counts
        self.received.append(Received(cid, self._serials.get(cid), air, canonical, msg))
        self.partials.pop(cid, None)
        self._complete_unreceipted.append(cid)

    def _receipt(self, p: dict[int, Any]) -> None:
        for cid in p.get(1, []) or []:
            if cid in self._sent_msgs and cid not in self.sent and cid not in self.queued:
                (self.sent if self.online or self.peer else self.queued).append(cid)
        for cid, code in p.get(3, []) or []:
            self.failed[cid] = pdu.ERRORS.get(code, str(code))
        for cid, offset in p.get(2, []) or []:
            self._accept[cid] = int(offset)

    def _receipt_pdu(self) -> list[dict[int, Any]]:
        if not (self._complete_unreceipted or self._partial_unreceipted or self._failed_unreceipted):
            return []
        r: dict[int, Any] = {0: pdu.RECEIPT}
        if self._complete_unreceipted:
            r[1] = list(self._complete_unreceipted)
        if self._partial_unreceipted:
            r[2] = [[cid, n] for cid, n in self._partial_unreceipted.items()]
        if self._failed_unreceipted:
            r[3] = [[cid, pdu.CODES.get(code, 2)] for cid, code in self._failed_unreceipted.items()]
        self._complete_unreceipted, self._partial_unreceipted, self._failed_unreceipted = [], {}, {}
        return [r]

    def _their_done(self) -> list[dict[int, Any]]:
        """Their turn is over: ours – our messages, a receipt, a request or DONE."""
        out: list[dict[int, Any]] = []
        if self._state == "theirs" and not self._sent_msgs:
            out += self._our_messages()
        out += self._receipt_pdu()
        if not self._requested:
            have = {r.id for r in self.received}
            want = [s for s in self.choose([w for w in self.waiting if w[1] not in have]) if s not in self._requested]
            if want:
                self._requested.update(want)
                self._state = "requested"
                return out + [{0: pdu.REQUEST, 1: want}]
        self._done_sent = True
        self._state = "ending"
        out.append({0: pdu.DONE})
        if self._all_receipted():
            self.finished = True  # nothing more is owed: hang up (RP-3 §8)
        return out

    def _our_messages(self) -> list[dict[int, Any]]:
        out = []
        for o in self._offers():
            if o.id not in self._accept:
                continue
            if self.peer is not None and not _for_account(o, self.peer.address):
                continue  # station to station: only what is addressed to that account (RP-3 §10)
            start = self._accept[o.id]
            if start >= len(o.air):
                start = 0
            size = piece_size(self.peer_max, len(o.air) - start)
            for at in range(start, len(o.air), size):
                out.append({0: pdu.MSG, 1: o.id, 2: at, 3: len(o.air), 4: o.air[at:at + size]})
            self._sent_msgs.add(o.id)
        return out

    def _all_receipted(self) -> bool:
        return all(cid in self.sent or cid in self.queued or cid in self.failed for cid in self._sent_msgs)

    def _after_receipt(self) -> list[dict[int, Any]]:
        if self._done_sent and self._all_receipted():
            self.finished = True
        return []


def _addressed_to(msg: message.Message, address: str) -> bool:
    return any(identity.same_address(a, address) for a in [*msg.to, *msg.cc])


def _for_account(o: Outgoing, address: str) -> bool:
    return any(identity.same_address(a, address) for a in o.to)
