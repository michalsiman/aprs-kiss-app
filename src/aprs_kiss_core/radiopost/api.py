"""The post office API (RP-5) over HTTPS: what a client and a gateway ask a post office.

Blocking calls with urllib, run in a thread from asyncio (`await asyncio.to_thread(...)`), so no new
dependency. `PostOffices` finds a domain's post office by DNS and keeps a gateway's tokens; `GatewayBackend` is
what a gateway session (gateway.py) uses to reach the caller's post office.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from . import crypto, dns, ed25519, identity, message
from .gateway import BackendError, Opened

USER_AGENT = "APRS-Packet-RadioPost/1"
TIMEOUT = 30.0
STATUS_CODES = {400: "malformed", 401: "not-authorized", 404: "unknown-message", 409: "already-have",
                413: "too-large", 429: "busy", 500: "internal", 502: "post-office-unreachable", 504: "timeout",
                507: "quota-exceeded"}


class ApiError(BackendError):
    def __init__(self, code: str, text: str = "", status: int = 0) -> None:
        super().__init__(code, text or code)
        self.status = status


class PostOffice:
    """One post office's API at its base URL (exactly as DNS or the user gives it: signatures cover it)."""

    def __init__(self, base_url: str, timeout: float = TIMEOUT,
                 opener: Callable[..., Any] | None = None) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("a post office API is HTTPS")
        self.base_url = base_url
        self.timeout = timeout
        self._open = opener or urllib.request.urlopen
        self.token: str | None = None
        self.token_expires = 0.0

    # ─── HTTP ───────────────────────────────────────────────────────────

    def request(self, method: str, path: str, body: dict[str, Any] | None = None, *, auth: bool = True,
                raw: bool = False) -> Any:
        data = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept", "application/json, application/jose")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth and self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with self._open(req, timeout=self.timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as err:
            raise _problem(err.code, err.read() if err.fp else b"") from err
        except (urllib.error.URLError, OSError, TimeoutError) as err:
            raise ApiError("post-office-unreachable", str(getattr(err, "reason", err))) from err
        if raw:
            return payload.decode("utf-8", "replace")
        if not payload:
            return {}
        try:
            return json.loads(payload)
        except ValueError as err:
            raise ApiError("malformed", "the post office's answer is not JSON") from err

    # ─── logging in (§3) ────────────────────────────────────────────────

    def login(self, credential: bytes, seed: bytes) -> dict[str, Any]:
        nonce = crypto.unb64url(self.request("POST", "/auth/challenge", auth=False)["nonce"])
        sig = crypto.sign(seed, crypto.CTX_LOGIN, nonce + self.base_url.encode())
        answer = self.request("POST", "/auth/token", {
            "credential": crypto.b64url(credential), "nonce": crypto.b64url(nonce),
            "signature": crypto.b64url(sig)}, auth=False)
        self.token = answer["token"]
        self.token_expires = float(answer.get("expires", time.time() + 3600))
        return answer

    def ensure_login(self, credential: bytes, seed: bytes) -> None:
        if not self.token or time.time() > self.token_expires - 120:
            self.login(credential, seed)

    # ─── public documents (§4) ──────────────────────────────────────────

    def info(self, dns_keys: list[bytes]) -> dict[str, Any]:
        """The info document, checked against the keys DNS gives (RP-1 §7.2)."""
        return crypto.jws_verify(self.request("GET", "/info", auth=False, raw=True),
                                 {crypto.kid(k).hex(): k for k in dns_keys})

    def gateways(self, keys: dict[str, bytes]) -> list[dict[str, Any]]:
        doc = crypto.jws_verify(self.request("GET", "/gateways", auth=False, raw=True), keys)
        return [g for g in doc.get("gateways", []) if isinstance(g, dict)]

    # ─── a client (§6) ──────────────────────────────────────────────────

    def enroll(self, address: str, operator: str, code: str, seed: bytes) -> bytes:
        pub = ed25519.public_key(seed)
        sig = crypto.sign(seed, crypto.CTX_ENROLL, code.encode() + self.base_url.encode())
        answer = self.request("POST", "/enroll", {
            "address": address, "operator": operator, "code": code, "device": crypto.b64url(pub),
            "signature": crypto.b64url(sig)}, auth=False)
        return crypto.unb64url(answer["credential"])

    def apply(self, address: str, operator: str, name: str, contact: str, seed: bytes) -> dict[str, Any]:
        pub = ed25519.public_key(seed)
        signed = f"{address}\n{operator}\n{self.base_url}".encode()
        return self.request("POST", "/applications", {
            "address": address, "operator": operator, "name": name, "contact": contact,
            "device": crypto.b64url(pub), "signature": crypto.b64url(crypto.sign(seed, crypto.CTX_APPLY, signed))},
            auth=False)

    def application(self, ident: str) -> dict[str, Any]:
        return self.request("GET", f"/applications/{ident}", auth=False)

    def register_gateway(self, record: dict[str, Any], gateway_seed: bytes) -> bytes:
        """With a user's token: register the gateway `record` names, whose device key is `gateway_seed`'s."""
        pub = ed25519.public_key(gateway_seed)
        sig = crypto.sign(gateway_seed, crypto.CTX_GATEWAY, record["callsign"].encode() + self.base_url.encode())
        answer = self.request("POST", "/gateways", {
            "record": record, "device": crypto.b64url(pub), "signature": crypto.b64url(sig)})
        return crypto.unb64url(answer["credential"])

    def renew(self) -> bytes:
        return crypto.unb64url(self.request("POST", "/credentials", {})["credential"])

    # ─── a gateway (§5) ─────────────────────────────────────────────────

    def open_session(self, statement: bytes, signature: bytes, credential: bytes, started: int,
                     gateway_session: str, cursor: int, partials: list[tuple[bytes, int]],
                     renew: bool) -> Opened:
        body: dict[str, Any] = {
            "statement": crypto.b64url(statement), "signature": crypto.b64url(signature),
            "credential": crypto.b64url(credential), "started": started, "gateway_session": gateway_session,
            "cursor": cursor, "partials": [{"id": message.id_text(cid), "offset": off} for cid, off in partials]}
        if renew:
            body["renew"] = True
        a = self.request("POST", "/sessions", body)
        return Opened(
            session=a["session"], waiting=[_waiting(w) for w in a.get("waiting", [])],
            accept=[(_cid(x["id"]), int(x.get("offset", 0))) for x in a.get("accept", [])],
            decline=[(_cid(x["id"]), x.get("name") or "refused-by-policy") for x in a.get("decline", [])],
            more=int(a.get("more", 0)),
            credential=crypto.unb64url(a["credential"]) if a.get("credential") else None)

    def waiting_page(self, session: str, after: int, limit: int) -> tuple[list[dict[str, Any]], int]:
        a = self.request("GET", f"/sessions/{session}/waiting?after={int(after)}&limit={int(limit)}")
        return [_waiting(w) for w in a.get("waiting", [])], int(a.get("more", 0))

    def message(self, session: str, serial: int) -> bytes:
        return crypto.unb64url(self.request("GET", f"/sessions/{session}/messages/{int(serial)}")["air"])

    def hand_in(self, session: str, messages: list[tuple[bytes, bytes]]) -> list[tuple[bytes, str, str]]:
        a = self.request("POST", f"/sessions/{session}/messages", {
            "messages": [{"id": message.id_text(cid), "air": crypto.b64url(air)} for cid, air in messages]})
        return [(_cid(r["id"]), r.get("status", "refused"), r.get("name", "")) for r in a.get("results", [])]

    def pickups(self, session: str, serials: list[int]) -> None:
        self.request("POST", f"/sessions/{session}/pickups", {"serials": serials})

    def files(self, session: str, files: list[tuple[int, bytes]]) -> None:
        self.request("POST", f"/sessions/{session}/files",
                     {"files": [{"serial": s, "ref": crypto.b64url(r)} for s, r in files]})

    def close_session(self, session: str) -> None:
        self.request("DELETE", f"/sessions/{session}")


def _cid(text: str) -> bytes:
    cid = message.id_from_text(text)
    if cid is None:
        raise ApiError("malformed", f"bad content ID {text!r}")
    return cid


def _waiting(w: dict[str, Any]) -> dict[str, Any]:
    return {"serial": int(w["serial"]), "id": _cid(w["id"]), "from": str(w.get("from", "")),
            "subject": str(w.get("subject", "")), "size": int(w.get("size", 0)),
            "priority": int(w.get("priority", 0)), "held": bool(w.get("held")),
            "third_party": bool(w.get("third_party"))}


def _problem(status: int, body: bytes) -> ApiError:
    """An RFC 9457 problem as RP-5 §1 says to read it: `code`, else `name`, else the status."""
    try:
        p = json.loads(body)
    except ValueError:
        p = {}
    if not isinstance(p, dict):
        p = {}
    from .pdu import ERRORS  # noqa: PLC0415 - kept here: pdu is small, and api is optional

    name = ERRORS.get(p.get("code")) or (p.get("name") if p.get("name") in ERRORS.values() else None)
    name = name or STATUS_CODES.get(status) or ("refused-by-policy" if status == 403 else "internal")
    text = str(p.get("detail") or p.get("title") or p.get("text") or f"HTTP {status}")
    return ApiError(name, text, status)


class PostOffices:
    """Post offices by domain, found in DNS (or given), with their keys; a gateway's logins to each."""

    def __init__(self, keys: identity.KeyStore | None = None, given: dict[str, str] | None = None,
                 lookup: Callable[[str], list[str]] = dns.records) -> None:
        self.keys = keys or identity.KeyStore()
        self.given = {d.lower(): u for d, u in (given or {}).items()}
        self._lookup = lookup
        self._offices: dict[str, PostOffice] = {}

    def find(self, domain: str) -> PostOffice:
        domain = domain.lower()
        office = self._offices.get(domain)
        if office:
            return office
        url = self.given.get(domain)
        if url is None:
            try:
                txts = self._lookup(domain)
            except OSError as err:
                raise ApiError("post-office-unreachable", f"no DNS answer for {domain}: {err}") from err
            url = dns.api_url(txts)
            if url is None:
                raise ApiError("unknown-post-office", f"{domain} publishes no RadioPost post office")
            for pub in dns.keys(txts):
                if crypto.kid(pub) not in self.keys.offices.get(domain, {}):
                    self.keys.add(domain, pub)  # a key in DNS: good now (RP-1 §7.2)
        office = self._offices[domain] = PostOffice(url)
        return office


class GatewayBackend:
    """What a gateway session needs from the caller's post office, logged in with the gateway's credential."""

    def __init__(self, offices: PostOffices, credential: bytes, seed: bytes) -> None:
        self.offices = offices
        self.credential = credential
        self.seed = seed
        self._sessions: dict[str, PostOffice] = {}

    async def _call(self, office: PostOffice, fn: Callable[..., Any], *args: Any) -> Any:
        def run() -> Any:
            office.ensure_login(self.credential, self.seed)
            try:
                return fn(*args)
            except ApiError as err:
                if err.status != 401:
                    raise
                office.token = None  # the token ran out: once more
                office.ensure_login(self.credential, self.seed)
                return fn(*args)

        return await asyncio.to_thread(run)

    async def open(self, *, statement: bytes, signature: bytes, credential: bytes, started: int,
                   gateway_session: str, cursor: int, partials: list[tuple[bytes, int]], renew: bool) -> Opened:
        address = identity.Statement.decode(statement).address
        office = await asyncio.to_thread(self.offices.find, identity.address_domain(address))
        opened = await self._call(office, office.open_session, statement, signature, credential, started,
                                  gateway_session, cursor, partials, renew)
        self._sessions[opened.session] = office
        return opened

    def _office(self, session: str) -> PostOffice:
        office = self._sessions.get(session)
        if office is None:
            raise ApiError("unknown-message", "no such session")
        return office

    async def waiting_page(self, session: str, after: int, limit: int) -> tuple[list[dict[str, Any]], int]:
        o = self._office(session)
        return await self._call(o, o.waiting_page, session, after, limit)

    async def message(self, session: str, serial: int) -> bytes:
        o = self._office(session)
        return await self._call(o, o.message, session, serial)

    async def hand_in(self, session: str, messages: list[tuple[bytes, bytes]]) -> list[tuple[bytes, str, str]]:
        o = self._office(session)
        return await self._call(o, o.hand_in, session, messages)

    async def pickups(self, session: str, serials: list[int]) -> None:
        o = self._office(session)
        await self._call(o, o.pickups, session, serials)

    async def files(self, session: str, files: list[tuple[int, bytes]]) -> str:
        o = self._office(session)
        await self._call(o, o.files, session, files)
        return "Attachments asked for: they come as new messages on your next call."

    async def close(self, session: str) -> None:
        o = self._sessions.pop(session, None)
        if o:
            await self._call(o, o.close_session, session)
