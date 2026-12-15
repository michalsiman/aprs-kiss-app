"""RadioPost over AX.25 packet: a client calling a gateway, and this station answering as a gateway.

RP-4 §9.4: the `ax25` modem is a connected-mode link (SABM, I frames, DISC); the session's PDUs travel as its
byte stream. The links here join an AX.25 `Session` to the engines of client.py and gateway.py, and the
`RadioPost` service is what the station engine holds: the mailbox, the account, a gateway's state.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..ax25 import Address, Frame
from ..session import CONNECTED, DISCONNECTED, Session
from . import api, client, gateway, identity, message
from .store import Mailbox

_LOGGER = logging.getLogger(__name__)

SILENCE = 300.0  # RP-3 §8: a session with nothing heard for this long is over
DRAIN_WAIT = 120.0  # how long the caller waits for its last bytes to be acknowledged before hanging up

SendFrame = Callable[[bytes], Awaitable[None]]


class ClientLink:
    """Our call to a gateway: the client session over an AX.25 link we connect."""

    def __init__(self, sess: Session, cs: client.ClientSession, done: Callable[[ClientLink], None],
                 log: Callable[[str], None]) -> None:
        self.sess, self.cs, self._done, self._log = sess, cs, done, log
        self._last = time.monotonic()
        self._watch: asyncio.Task | None = None
        self.state = "connecting"
        self.reason = ""
        self._finished_reported = False

    def on_state(self, state: str, reason: str) -> None:
        if state == CONNECTED:
            self.state = "session"
            self._last = time.monotonic()
            self._send(self.cs.start())
            self._watch = asyncio.ensure_future(self._watchdog())
        elif state == DISCONNECTED:
            if not self.cs.finished:
                self.cs.link_lost()
                self.reason = reason or "link lost"
            self._finish()

    def on_data(self, data: bytes) -> None:
        self._last = time.monotonic()
        out = self.cs.feed(data)
        self._send(out)
        if self.cs.finished:
            asyncio.ensure_future(self._hang_up())

    def _send(self, data: bytes) -> None:
        for line in self.cs.log[len(getattr(self, "_logged", [])):]:
            self._log(line)
        self._logged = list(self.cs.log)
        if data and self.sess.state == CONNECTED:
            self.sess.send_bytes(data)

    async def _hang_up(self) -> None:
        """The caller hangs up once the other station has what it sent (RP-3 §8)."""
        end = time.monotonic() + DRAIN_WAIT
        while self.sess.state == CONNECTED and not self.sess.drained and time.monotonic() < end:
            await asyncio.sleep(0.5)
        self.sess.disconnect()

    async def _watchdog(self) -> None:
        while self.sess.state == CONNECTED and not self.cs.finished:
            await asyncio.sleep(5)
            if time.monotonic() - self._last > SILENCE and self.sess.drained:
                self.cs.link_lost()
                self.reason = "nothing heard for 5 minutes"
                self.sess.disconnect()

    def _finish(self) -> None:
        if self._watch:
            self._watch.cancel()
        if not self._finished_reported:
            self._finished_reported = True
            self.state = "done"
            self._done(self)


class GatewayLink:
    """A user calling this gateway: the gateway session over the AX.25 link they connected."""

    def __init__(self, sess: Session, gs: gateway.GatewaySession, done: Callable[[GatewayLink], None],
                 log: Callable[[str], None]) -> None:
        self.sess, self.gs, self._done, self._log = sess, gs, done, log
        self._inbox: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._task = asyncio.ensure_future(self._run())
        self._last = time.monotonic()
        self._logged = 0

    def on_data(self, data: bytes) -> None:
        self._last = time.monotonic()
        self._inbox.put_nowait(data)

    def on_state(self, state: str, _reason: str) -> None:
        if state == DISCONNECTED:
            self._inbox.put_nowait(None)

    async def _run(self) -> None:
        try:
            while True:
                try:
                    data = await asyncio.wait_for(self._inbox.get(), timeout=30)
                except asyncio.TimeoutError:
                    if time.monotonic() - self._last > SILENCE and self.sess.state == CONNECTED:
                        self.sess.disconnect()  # the caller went quiet: the session is over (RP-3 §8)
                    continue
                if data is None:
                    break
                out = await self.gs.feed(data)
                for line in self.gs.log[self._logged:]:
                    self._log(line)
                self._logged = len(self.gs.log)
                if out and self.sess.state == CONNECTED:
                    self.sess.send_bytes(out)
                if self.gs.finished and self.sess.state == CONNECTED:
                    asyncio.ensure_future(self._part())
        except Exception:  # noqa: BLE001 - a broken session must not stop the station
            _LOGGER.exception("RadioPost gateway session failed")
        finally:
            with contextlib.suppress(Exception):
                await self.gs.link_lost()
            self._done(self)

    async def _part(self) -> None:
        """After a fatal ERROR the station called parts too, once the caller has it."""
        end = time.monotonic() + 30
        while self.sess.state == CONNECTED and not self.sess.drained and time.monotonic() < end:
            await asyncio.sleep(0.5)
        if self.sess.state == CONNECTED:
            self.sess.disconnect()


class RadioPost:
    """The station's RadioPost: its mailbox and account, a call in progress, and the gateway when it runs."""

    def __init__(self, folder: Path, me: Address, send_frame: SendFrame,
                 emit: Callable[[str, dict[str, Any]], None] = lambda _k, _d: None) -> None:
        self.mailbox = Mailbox(folder)
        self.me = me
        self.send_frame = send_frame
        self.emit = emit
        self.call: ClientLink | None = None
        self.log: list[str] = []
        self.last_result: dict[str, Any] = {}
        # the gateway
        self.gateway_call: Address | None = None
        self.gateway_error = ""
        self._gateway_state = gateway.GatewayState()
        self._backend: gateway.Backend | None = None
        self.gateway_links: dict[str, GatewayLink] = {}
        self.offices: api.PostOffices | None = None

    def _log(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log.append(f"{stamp} {line}")
        del self.log[:-300]
        self.emit("radiopost", {"log": line})

    # ─── the client: calling a gateway ──────────────────────────────────

    def start_call(self, gateway_call: str, path: list[Address], *, auto: int = 1000,
                   pick_up: str = "all") -> None:
        """Call a gateway: send the outbox, pick up mail (all, or only what came unasked: `pick_up` "auto")."""
        if self.call and self.call.state != "done":
            raise ConnectionError("A RadioPost call is in progress")
        a = self.mailbox.account()
        if not a.ready:
            raise ValueError("Set up the RadioPost account first")
        remote = Address.parse(gateway_call)
        choose = (lambda waiting: [w[0] for w in waiting]) if pick_up == "all" else (lambda _w: [])
        cs = client.ClientSession(a.account(), str(remote), client.send_order(self.mailbox.outgoing()),
                                  now=time.time(), cursor=a.cursor, auto=auto, partials=a.partial_bytes(),
                                  send_credential=True, choose=choose)
        sess = Session(self.me, remote, path, self.send_frame, lambda _t: None, lambda _s, _r: None)
        link = ClientLink(sess, cs, self._call_done, self._log)
        sess.on_data = link.on_data
        sess._on_state = lambda state, reason: (link.on_state(state, reason),
                                                self.emit("radiopost", {"state": state}))
        self.call = link
        self._log(f"calling {remote}")
        sess.connect()

    def handle_call_frame(self, frame: Frame) -> bool:
        """A frame from the gateway we are calling (it comes to our own callsign)."""
        link = self.call
        if link and link.state != "done" and frame.source == link.sess.remote and frame.destination == self.me:
            link.sess.handle(frame)
            return True
        return False

    def hang_up(self) -> None:
        if self.call and self.call.sess.state != DISCONNECTED:
            self.call.sess.disconnect()

    def _call_done(self, link: ClientLink) -> None:
        cs = link.cs
        box = self.mailbox
        via = str(link.sess.remote)
        new = sum(1 for r in cs.received if box.received(r, via))
        for cid in cs.sent:
            box.sent(cid, via)
        for cid in cs.queued:
            box.sent(cid, via, queued=True)
        for cid, code in {**cs.failed, **{k: v for k, v in cs.declined.items() if v != "already-have"}}.items():
            box.failed(cid, code)
        a = box.account()
        serials = [r.serial for r in cs.received if r.serial is not None]
        if serials and cs.peer is None:
            a.cursor = max(a.cursor, *serials)
        a.partials = {message.id_text(cid): base64.b64encode(data).decode()
                      for cid, data in cs.partials.items()}
        if cs.new_credential:
            a.credential = cs.new_credential.hex()
        box.save_account(a)
        waiting_left = [w for w in cs.waiting if w[1] not in {r.id for r in cs.received}]
        self.last_result = {"gateway": via, "received": new, "sent": len(cs.sent) + len(cs.queued),
                            "failed": len(cs.failed), "waiting": len(waiting_left) + cs.more,
                            "error": cs.error or link.reason, "notices": list(cs.notices), "at": int(time.time())}
        summary = f"session over: {new} received, {len(cs.sent) + len(cs.queued)} sent"
        if cs.error or link.reason:
            summary += f" ({cs.error or link.reason})"
        self._log(summary)
        self.emit("radiopost", {"done": self.last_result})

    # ─── the gateway: answering calls ───────────────────────────────────

    def start_gateway(self, call: Address, given_urls: dict[str, str] | None = None,
                      backend: gateway.Backend | None = None) -> None:
        g = self.mailbox.gateway()
        self.gateway_error = ""
        if backend is None:
            if not g.ready:
                self.gateway_error = "The gateway is not registered with a post office yet"
                self.gateway_call = None
                return
            cred = identity.Credential.parse(bytes.fromhex(g.credential))
            if cred.operator.upper() != str(call).upper():
                self.gateway_error = f"The gateway's credential is for {cred.operator}, not {call}"
                self.gateway_call = None
                return
            self.offices = api.PostOffices(self.mailbox.keys(), given_urls)
            backend = api.GatewayBackend(self.offices, bytes.fromhex(g.credential), bytes.fromhex(g.seed))
        self._backend = backend
        self._gateway_state.credentials = {bytes.fromhex(k): bytes.fromhex(v) for k, v in g.credentials.items()}
        self.gateway_call = call

    def stop_gateway(self) -> None:
        self.gateway_call = None
        for link in list(self.gateway_links.values()):
            link.sess.disconnect()

    def handle_gateway_frame(self, frame: Frame, back: list[Address], can_transmit: bool) -> None:
        key = str(frame.source)
        link = self.gateway_links.get(key)
        if link is None or link.sess.state == DISCONNECTED:
            if frame.kind != "SABM" or not can_transmit or self._backend is None or self.gateway_call is None:
                return
            sess = Session(self.gateway_call, frame.source, back, self.send_frame, lambda _t: None,
                           lambda _s, _r: None)
            gs = gateway.GatewaySession(str(self.gateway_call), self._backend, self._gateway_state,
                                        on_event=lambda kind, data: self.emit("radiopost", {"gateway": kind, **data}))
            link = GatewayLink(sess, gs, self._gateway_done, lambda line, k=key: self._log(f"[{k}] {line}"))
            sess.on_data = link.on_data
            sess._on_state = link.on_state
            self.gateway_links[key] = link
            self._log(f"{key} called the gateway")
        link.sess.handle(frame)

    def _gateway_done(self, link: GatewayLink) -> None:
        key = str(link.sess.remote)
        if self.gateway_links.get(key) is link:
            del self.gateway_links[key]
        gs = link.gs
        self._log(f"{key}: session over, {len(gs.handed_in)} handed in, {len(gs.picked_up)} picked up")
        g = self.mailbox.gateway()
        g.credentials = {k.hex(): v.hex() for k, v in list(self._gateway_state.credentials.items())[-200:]}
        self.mailbox.save_gateway(g)
        if self.offices:
            self.mailbox.save_keys(self.offices.keys)
        self.emit("radiopost", {"gateway": "done", "caller": key})

    # ─── what the UI shows ──────────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        a = self.mailbox.account()
        call = self.call
        return {"account": a.address, "operator": a.operator, "ready": a.ready,
                "outbox": len(self.mailbox.list("outbox")), "unread": self.mailbox.unread(),
                "call": None if call is None else {"remote": str(call.sess.remote), "state": call.state,
                                                   "link": call.sess.state},
                "last": self.last_result, "gateway": str(self.gateway_call) if self.gateway_call else "",
                "gateway_error": self.gateway_error, "gateway_callers": sorted(self.gateway_links)}


__all__ = ["ClientLink", "GatewayLink", "RadioPost"]
