"""What RadioPost keeps on disk: the account and its device key, the mailbox, a gateway's key and state.

One folder (data_dir()/radiopost): `account.json` and `gateway.json` (private keys: readable by the user only),
`keys.json` (post office keys), and a JSON file per message in `outbox/`, `inbox/` and `sent/`.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import ed25519, identity, message
from .client import Account, Outgoing, Received


def _write(path: Path, data: Any, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    if private:
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@dataclass
class AccountFile:
    """The user's account on this device: address, callsign, device key and what the post office issued."""

    address: str = ""
    operator: str = ""
    seed: str = ""  # hex: the device's private key
    credential: str = ""  # hex
    base_url: str = ""  # the post office API, when DNS does not give it
    application: str = ""  # an application waiting for the post office's operators (RP-5 §6.7)
    cursor: int = 0  # the highest serial picked up (RP-3 §6.2)
    partials: dict[str, str] = field(default_factory=dict)  # content ID text → base64 of the bytes held

    @property
    def ready(self) -> bool:
        return bool(self.address and self.operator and self.seed and self.credential)

    def account(self) -> Account:
        return Account(self.address, self.operator, bytes.fromhex(self.seed), bytes.fromhex(self.credential))

    def new_key(self) -> bytes:
        seed = os.urandom(32)
        self.seed = seed.hex()
        return seed

    @property
    def public_key(self) -> bytes:
        return ed25519.public_key(bytes.fromhex(self.seed)) if self.seed else b""

    def partial_bytes(self) -> dict[bytes, bytes]:
        out = {}
        for text, data in self.partials.items():
            cid = message.id_from_text(text)
            if cid is not None:
                out[cid] = base64.b64decode(data)
        return out


@dataclass
class GatewayFile:
    """This station as a gateway: its own device key and the credential its post office issued for it."""

    callsign: str = ""
    seed: str = ""
    credential: str = ""
    credentials: dict[str, str] = field(default_factory=dict)  # callers' credentials by hash (hex → hex)

    @property
    def ready(self) -> bool:
        return bool(self.seed and self.credential)


class Mailbox:
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    # ─── the account ────────────────────────────────────────────────────

    def account(self) -> AccountFile:
        d = _read(self.folder / "account.json") or {}
        known = {k: v for k, v in d.items() if k in AccountFile.__dataclass_fields__}
        return AccountFile(**known)

    def save_account(self, a: AccountFile) -> None:
        _write(self.folder / "account.json", asdict(a), private=True)

    def gateway(self) -> GatewayFile:
        d = _read(self.folder / "gateway.json") or {}
        return GatewayFile(**{k: v for k, v in d.items() if k in GatewayFile.__dataclass_fields__})

    def save_gateway(self, g: GatewayFile) -> None:
        _write(self.folder / "gateway.json", asdict(g), private=True)

    def keys(self) -> identity.KeyStore:
        d = _read(self.folder / "keys.json")
        return identity.KeyStore.from_json(d) if isinstance(d, dict) else identity.KeyStore()

    def save_keys(self, keys: identity.KeyStore) -> None:
        _write(self.folder / "keys.json", keys.to_json())

    # ─── messages ───────────────────────────────────────────────────────

    def _put(self, box: str, cid: bytes, air: bytes, msg: message.Message, **extra: Any) -> dict[str, Any]:
        entry = {"id": message.id_text(cid), "air": base64.b64encode(air).decode(), "from": msg.sender,
                 "to": list(msg.to), "cc": list(msg.cc), "subject": msg.subject, "date": msg.date,
                 "priority": msg.priority, "stored": int(time.time()), **extra}
        _write(self.folder / box / f"{entry['id']}.json", entry)
        return entry

    def list(self, box: str) -> list[dict[str, Any]]:
        out = []
        for p in sorted((self.folder / box).glob("*.json")):
            d = _read(p)
            if isinstance(d, dict) and "id" in d:
                out.append(d)
        return sorted(out, key=lambda e: e.get("date", 0), reverse=True)

    def get(self, box: str, ident: str) -> tuple[dict[str, Any], message.Message] | None:
        d = _read(self.folder / box / f"{ident}.json")
        if not isinstance(d, dict):
            return None
        _canonical, msg = message.from_air(base64.b64decode(d["air"]))
        return d, msg

    def delete(self, box: str, ident: str) -> None:
        with contextlib.suppress(OSError):
            (self.folder / box / f"{ident}.json").unlink()

    def mark_read(self, ident: str) -> None:
        p = self.folder / "inbox" / f"{ident}.json"
        d = _read(p)
        if isinstance(d, dict) and not d.get("read"):
            d["read"] = True
            _write(p, d)

    def compose(self, msg: message.Message) -> dict[str, Any]:
        canonical = msg.canonical()
        return self._put("outbox", message.content_id(canonical), message.air_form(canonical), msg)

    def outgoing(self) -> list[Outgoing]:
        out = []
        for e in self.list("outbox"):
            out.append(Outgoing(message.id_from_text(e["id"]) or b"", base64.b64decode(e["air"]),
                                int(e.get("priority", 0)), int(e.get("date", 0)), list(e.get("to", []))))
        return [o for o in out if o.id]

    def sent(self, cid: bytes, via: str, queued: bool = False) -> None:
        ident = message.id_text(cid)
        found = self.get("outbox", ident)
        if found is None:
            return
        entry, msg = found
        self._put("sent", cid, base64.b64decode(entry["air"]), msg, via=via, queued=queued,
                  sent=int(time.time()))
        self.delete("outbox", ident)

    def failed(self, cid: bytes, code: str) -> None:
        p = self.folder / "outbox" / f"{message.id_text(cid)}.json"
        d = _read(p)
        if isinstance(d, dict):
            d["error"] = code
            _write(p, d)

    def received(self, r: Received, via: str) -> bool:
        """Keep a message picked up; False when it was here already."""
        ident = message.id_text(r.id)
        if (self.folder / "inbox" / f"{ident}.json").exists():
            return False
        self._put("inbox", r.id, r.air, r.msg, serial=r.serial, via=via, read=False,
                  body_preview=r.msg.body[:200])
        return True

    def unread(self) -> int:
        return sum(1 for e in self.list("inbox") if not e.get("read"))
