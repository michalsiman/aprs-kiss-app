"""Identity (RP-1): credentials, the keys post offices publish, and session statements."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from . import cbor, crypto

FLAG_SEND, FLAG_RECEIVE, FLAG_ROLE, FLAG_GATEWAY = 1, 2, 4, 8
FLAGS = {"send": FLAG_SEND, "receive": FLAG_RECEIVE, "role": FLAG_ROLE, "gateway": FLAG_GATEWAY}
TIME_WINDOW = 600  # seconds a statement's time may be off (RP-1 §6.3)
REPLAY_SECONDS = 1200  # how long (address, nonce) pairs are remembered
ISSUED_AHEAD = 600  # a credential issued this far in the future is still taken


class IdentityError(ValueError):
    """A credential or statement refused; `code` is the RP-0 §9.3 name."""

    def __init__(self, code: str, text: str = "") -> None:
        super().__init__(text or code)
        self.code = code


# ─── callsigns and addresses (RP-0 §6) ────────────────────────────────────

_PART = re.compile(r"^[A-Z0-9]{1,10}$")


def base_callsign(call: str) -> str:
    """A callsign without its SSID, prefix and suffix: VE3/KK4ODA/P-7 → KK4ODA (RP-0 §6.1)."""
    c = (call or "").strip().upper()
    c = re.sub(r"-\d{1,2}$", "", c)
    parts = c.split("/")
    if len(parts) == 3:
        return parts[1]
    if len(parts) == 2:
        a, b = parts
        return a if len(a) > len(b) else b
    return parts[0]


def valid_callsign(call: str) -> bool:
    c = (call or "").upper()
    m = re.match(r"^(.*?)(?:-(\d{1,2}))?$", c)
    if not m or len(c) > 20 or (m.group(2) and int(m.group(2)) > 15):
        return False
    parts = m.group(1).split("/")
    return 1 <= len(parts) <= 3 and all(_PART.match(p) for p in parts)


def same_address(a: str, b: str) -> bool:
    """Two addresses differing only in the case of ASCII letters are one (RP-0 §6.2)."""
    return _fold(a) == _fold(b)


def _fold(address: str) -> str:
    return "".join(ch.lower() if "A" <= ch <= "Z" else ch for ch in (address or ""))


def address_domain(address: str) -> str:
    return _fold(address.rsplit("@", 1)[-1]) if "@" in (address or "") else ""


# ─── keys the verifier holds (RP-1 §7) ────────────────────────────────────


@dataclass
class PostOfficeKey:
    public: bytes
    not_before: int | None = None  # None: known only from DNS, taken as valid
    not_after: int | None = None


@dataclass
class KeyStore:
    """The post offices a verifier knows: domain → their keys by key ID, and their revocations."""

    offices: dict[str, dict[bytes, PostOfficeKey]] = field(default_factory=dict)
    revoked_serials: dict[str, set[int]] = field(default_factory=dict)
    revoked_kids: dict[str, set[bytes]] = field(default_factory=dict)

    def add(self, domain: str, public: bytes, not_before: int | None = None, not_after: int | None = None) -> None:
        self.offices.setdefault(domain.lower(), {})[crypto.kid(public)] = PostOfficeKey(public, not_before, not_after)

    def knows(self, domain: str) -> bool:
        return bool(self.offices.get(domain.lower()))

    def to_json(self) -> dict[str, Any]:
        return {"offices": {d: [{"public": k.public.hex(), "not_before": k.not_before, "not_after": k.not_after}
                                for k in keys.values()] for d, keys in self.offices.items()},
                "revoked_serials": {d: sorted(s) for d, s in self.revoked_serials.items()},
                "revoked_kids": {d: sorted(k.hex() for k in s) for d, s in self.revoked_kids.items()}}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> KeyStore:
        store = cls()
        for domain, keys in (d.get("offices") or {}).items():
            for k in keys:
                store.add(domain, bytes.fromhex(k["public"]), k.get("not_before"), k.get("not_after"))
        store.revoked_serials = {dom: set(s) for dom, s in (d.get("revoked_serials") or {}).items()}
        store.revoked_kids = {dom: {bytes.fromhex(k) for k in s} for dom, s in (d.get("revoked_kids") or {}).items()}
        return store


# ─── the credential (RP-1 §4, §5) ─────────────────────────────────────────


@dataclass
class Credential:
    raw: bytes
    serial: int
    address: str
    operator: str
    device: bytes
    issued: int
    expires: int
    flags: int
    key_id: bytes
    protected: bytes
    payload: bytes
    signature: bytes

    @property
    def hash(self) -> bytes:
        """The first 8 bytes of SHA-256 of the whole credential (RP-1 §4.3)."""
        return crypto.sha256(self.raw)[:8]

    def can(self, *needs: str) -> bool:
        return all(self.flags & FLAGS[n] for n in needs)

    @classmethod
    def parse(cls, raw: bytes) -> Credential:
        """Decoded (not verified); IdentityError `credential-invalid` when it is not a credential."""
        try:
            protected, key_id, payload, signature = crypto.cose_open(raw)
            body = cbor.decode(payload)
        except (ValueError, cbor.CborError) as err:
            raise IdentityError("credential-invalid", str(err)) from err
        types = {1: int, 2: int, 3: str, 4: str, 5: bytes, 6: int, 7: int, 9: int}
        if not isinstance(body, dict) or any(not isinstance(body.get(k), t) or isinstance(body.get(k), bool)
                                             for k, t in types.items()):
            raise IdentityError("credential-invalid", "not a credential's body")
        if body[1] != 1 or len(body[5]) != 32:
            raise IdentityError("credential-invalid", "an unknown credential version")
        return cls(bytes(raw), body[2], body[3], body[4], body[5], body[6], body[7], body[9], key_id, protected,
                   payload, signature)

    def verify(self, keys: KeyStore, now: float, *needs: str) -> None:
        """RP-1 §5's checks in order; IdentityError at the first failure."""
        domain = address_domain(self.address)
        office = keys.offices.get(domain)
        if not office:
            raise IdentityError("unknown-post-office", f"no keys for {domain}")
        key = office.get(self.key_id)
        if key is None:
            raise IdentityError("credential-invalid", "signed by a key not known")
        if (key.not_before is not None and self.issued < key.not_before) or (
                key.not_after is not None and self.issued >= key.not_after):
            raise IdentityError("credential-invalid", "issued outside its key's validity")
        if not crypto.cose_verify(key.public, crypto.CTX_CREDENTIAL, self.protected, self.payload, self.signature):
            raise IdentityError("credential-invalid", "the signature does not verify")
        if self.issued > now + ISSUED_AHEAD:
            raise IdentityError("credential-invalid", "issued in the future")
        if now >= self.expires:
            raise IdentityError("credential-expired")
        if self.serial in keys.revoked_serials.get(domain, set()) or self.key_id in keys.revoked_kids.get(domain,
                                                                                                         set()):
            raise IdentityError("credential-revoked")
        if not self.can(*needs):
            raise IdentityError("not-authorized", "the credential does not allow it")


# ─── the session statement (RP-1 §6) ──────────────────────────────────────


@dataclass
class Statement:
    address: str
    operator: str
    gateway: str
    messages: list[bytes]
    time: int | None = None
    nonce: bytes | None = None
    challenge: bytes | None = None

    def to_map(self) -> dict[int, Any]:
        m: dict[int, Any] = {1: self.address, 2: self.operator, 3: self.gateway, 6: list(self.messages)}
        if self.challenge is not None:
            m[7] = self.challenge
        else:
            m[4], m[5] = int(self.time or 0), self.nonce
        return m

    def encode(self) -> bytes:
        return cbor.encode(self.to_map())

    def sign(self, seed: bytes) -> bytes:
        return crypto.sign(seed, crypto.CTX_SESSION, self.encode())

    @classmethod
    def decode(cls, raw: bytes) -> Statement:
        m = cbor.decode(raw)
        if not isinstance(m, dict):
            raise IdentityError("malformed", "a statement is a map")
        return cls(m.get(1, ""), m.get(2, ""), m.get(3, ""), list(m.get(6, [])), m.get(4), m.get(5), m.get(7))


def new_nonce() -> bytes:
    return os.urandom(8)


class ReplayCache:
    """(address, nonce) pairs seen in the last 20 minutes (RP-1 §6.3 step 5)."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, bytes], float] = {}

    def seen(self, address: str, nonce: bytes, now: float) -> bool:
        for k in [k for k, t in self._seen.items() if now - t > REPLAY_SECONDS]:
            del self._seen[k]
        return (_fold(address), nonce) in self._seen

    def add(self, address: str, nonce: bytes, now: float) -> None:
        self._seen[(_fold(address), nonce)] = now


def verify_statement(statement: Statement, signature: bytes, credential: Credential, keys: KeyStore, now: float,
                     me: str, role: str = "gateway", *, challenge: bytes | None = None,
                     replay: ReplayCache | None = None, sent_nonce: bytes | None = None,
                     needs: tuple[str, ...] | None = None) -> None:
    """RP-1 §6.3 (and §6.5 with `sent_nonce`, the caller checking the station it called), in order.

    `me` is the verifier's callsign; `role` "gateway" compares it exactly, "client" by its base."""
    if needs is None:
        needs = ("send",) if statement.messages else ()
    credential.verify(keys, now, *needs)
    if not same_address(statement.address, credential.address) or base_callsign(
            statement.operator) != base_callsign(credential.operator):
        raise IdentityError("not-authorized", "not the credential's address or operator")
    if role == "gateway":
        named = statement.gateway.upper() == me.upper()
    else:
        named = base_callsign(statement.gateway) == base_callsign(me)
    if not named:
        raise IdentityError("not-authorized", "the statement names another station")
    if not crypto.verify(credential.device, crypto.CTX_SESSION, statement.encode(), signature):
        raise IdentityError("signature-invalid")
    if sent_nonce is not None:
        if statement.nonce != sent_nonce:
            raise IdentityError("signature-invalid", "made for another session")
        return
    if statement.challenge is not None:
        if challenge is None or statement.challenge != challenge:
            raise IdentityError("signature-invalid", "another challenge")
        return
    if statement.time is None or abs(now - statement.time) > TIME_WINDOW:
        raise IdentityError("time-skew")
    if replay is not None and statement.nonce is not None:
        if replay.seen(statement.address, statement.nonce, now):
            raise IdentityError("time-skew", "a nonce seen before")
        replay.add(statement.address, statement.nonce, now)
