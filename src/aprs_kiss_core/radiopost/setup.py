"""Setting RadioPost up: an account on this device (an enrollment code, or an application), and this station's
gateway registered with the user's post office. Blocking (HTTPS): run in a thread.
"""

from __future__ import annotations

import os
from typing import Any

from . import api, crypto, dns, identity
from .store import AccountFile, GatewayFile, Mailbox


def office_for(address: str, base_url: str = "") -> api.PostOffice:
    """The post office of an address: the base URL given, else the one its domain's DNS records name."""
    if base_url.strip():
        return api.PostOffice(base_url.strip())
    domain = identity.address_domain(address)
    try:
        url = dns.api_url(dns.records(domain))
    except OSError as err:
        raise api.ApiError("post-office-unreachable", f"No DNS answer for {domain}: {err}") from err
    if not url:
        raise api.ApiError("unknown-post-office", f"{domain} has no RadioPost post office")
    return api.PostOffice(url)


def _check(address: str, operator: str) -> tuple[str, str]:
    address, operator = address.strip().lower(), operator.strip().upper()
    if "@" not in address:
        raise ValueError("The address is name@post-office, e.g. ok1abc@radiopost.org")
    if not identity.valid_callsign(identity.base_callsign(operator)):
        raise ValueError(f"{operator!r} is not a callsign")
    return address, operator


def enroll(box: Mailbox, address: str, operator: str, code: str, base_url: str = "") -> AccountFile:
    """A new device key and its credential, from the one-time code the post office's operators gave."""
    address, operator = _check(address, operator)
    office = office_for(address, base_url)
    a = AccountFile(address=address, operator=operator, base_url=base_url.strip())
    seed = a.new_key()
    a.credential = office.enroll(address, operator, code.strip(), seed).hex()
    _verify_issued(a)
    box.save_account(a)
    return a


def apply(box: Mailbox, address: str, operator: str, name: str, contact: str, base_url: str = "") -> AccountFile:
    """Ask the post office for an account; its operators decide (or a test post office approves it at once)."""
    address, operator = _check(address, operator)
    office = office_for(address, base_url)
    a = AccountFile(address=address, operator=identity.base_callsign(operator), base_url=base_url.strip())
    seed = a.new_key()
    answer = office.apply(address, a.operator, name.strip(), contact.strip(), seed)
    a.application = str(answer.get("application", ""))
    _take_decision(a, answer)
    box.save_account(a)
    return a


def application_status(box: Mailbox) -> str:
    """Ask how the application stands; takes the credential when approved. pending/approved/declined/postcard."""
    a = box.account()
    if not a.application:
        return "approved" if a.ready else ""
    answer = office_for(a.address, a.base_url).application(a.application)
    status = _take_decision(a, answer)
    box.save_account(a)
    return status


def _take_decision(a: AccountFile, answer: dict[str, Any]) -> str:
    status = str(answer.get("status", "pending"))
    if status == "approved" and answer.get("credential"):
        a.credential = crypto.unb64url(answer["credential"]).hex()
        _verify_issued(a)
        a.application = ""
    elif status == "declined":
        a.application = ""
    return status


def _verify_issued(a: AccountFile) -> None:
    cred = identity.Credential.parse(bytes.fromhex(a.credential))
    if cred.device != a.public_key:
        raise api.ApiError("credential-invalid", "The post office issued a credential for another key")
    if not identity.same_address(cred.address, a.address):
        raise api.ApiError("credential-invalid", f"The credential is for {cred.address}")


def register_gateway(box: Mailbox, callsign: str, *, grid: str = "", place: str = "", dial_hz: int = 0,
                     mode: str = "FM", bandwidth_hz: int = 12500, hours: str = "always") -> GatewayFile:
    """Register this station as a gateway with the user's post office (RP-5 §6.4): a new gateway key, and the
    credential issued for it with the `gateway` flag."""
    a = box.account()
    if not a.ready:
        raise ValueError("Set up the RadioPost account first")
    office = office_for(a.address, a.base_url)
    office.login(bytes.fromhex(a.credential), bytes.fromhex(a.seed))
    g = box.gateway()
    g.callsign = callsign.strip().upper()
    seed = bytes.fromhex(g.seed) if g.seed else None
    if seed is None:
        seed = os.urandom(32)
        g.seed = seed.hex()
    channel: dict[str, Any] = {"mode": mode, "modem": "ax25", "bandwidth_hz": int(bandwidth_hz)}
    if dial_hz:
        channel["dial_hz"] = int(dial_hz)
    record: dict[str, Any] = {"callsign": g.callsign, "operator": a.operator, "channels": [channel],
                              "hours": hours or "always", "internet": True}
    if grid:
        record["grid"] = grid.strip()[:6]
    if place:
        record["place"] = place.strip()
    g.credential = office.register_gateway(record, seed).hex()
    box.save_gateway(g)
    return g
