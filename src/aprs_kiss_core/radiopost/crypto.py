"""RadioPost's cryptography (RP-0 §5): signatures with a context, key IDs, COSE_Sign1 and JWS.

RadioPost signs and never encrypts: everything on the air can be read by anyone.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from typing import Any

from . import cbor, ed25519

# the signature contexts (RP-0 §9.2)
CTX_CREDENTIAL = "RadioPost-credential-v1"
CTX_SESSION = "RadioPost-session-v1"
CTX_LOGIN = "RadioPost-api-login-v1"
CTX_ENROLL = "RadioPost-api-enroll-v1"
CTX_GATEWAY = "RadioPost-api-gateway-v1"
CTX_APPLY = "RadioPost-api-apply-v1"

ALG_ED25519 = -19  # COSE's alg for Ed25519 (RFC 9864)


class SignatureError(ValueError):
    """A signature or a signed object that does not check."""

    def __init__(self, code: str, text: str = "") -> None:
        super().__init__(text or code)
        self.code = code


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def kid(public: bytes) -> bytes:
    """A key's ID: the first 4 bytes of SHA-256 of its public key (written as 8 hex digits)."""
    return sha256(public)[:4]


def sign(seed: bytes, context: str, data: bytes) -> bytes:
    """The device key's signature over `context || 0x00 || data`."""
    return ed25519.sign(seed, context.encode("ascii") + b"\x00" + data)


def verify(public: bytes, context: str, data: bytes, signature: bytes) -> bool:
    return ed25519.verify(public, context.encode("ascii") + b"\x00" + data, signature)


def b64url(data: bytes) -> str:
    """base64url without padding (RP-0 §4.2)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text: str) -> bytes:
    if not isinstance(text, str) or "=" in text:
        raise ValueError("not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as err:
        raise ValueError("not base64url") from err


# ─── COSE_Sign1 (credentials, placements) ─────────────────────────────────


def cose_protected(key_id: bytes) -> bytes:
    return cbor.encode({1: ALG_ED25519, 4: key_id})


def cose_to_be_signed(protected: bytes, context: str, payload: bytes) -> bytes:
    """COSE's Sig_structure with the object's context as the external data (RP-0 §5)."""
    return cbor.encode(["Signature1", protected, context.encode("ascii"), payload])


def cose_sign1(seed: bytes, context: str, payload: bytes) -> bytes:
    """An untagged COSE_Sign1 of `payload`, signed by the key of `seed`."""
    protected = cose_protected(kid(ed25519.public_key(seed)))
    signature = ed25519.sign(seed, cose_to_be_signed(protected, context, payload))
    return cbor.encode([protected, {}, payload, signature])


def cose_open(raw: bytes) -> tuple[bytes, bytes, bytes, bytes]:
    """(protected, key ID, payload, signature) of an untagged COSE_Sign1 in RP-0 §5's form; ValueError
    otherwise (any other alg or header, a non-empty unprotected map, a tag)."""
    obj = cbor.decode(raw)
    if not isinstance(obj, list) or len(obj) != 4:
        raise ValueError("not a COSE_Sign1")
    protected, unprotected, payload, signature = obj
    if not (isinstance(protected, bytes) and isinstance(payload, bytes) and isinstance(signature, bytes)):
        raise ValueError("not a COSE_Sign1")
    if unprotected != {} or len(signature) != 64:
        raise ValueError("not RadioPost's COSE_Sign1")
    header = cbor.decode(protected)
    if not isinstance(header, dict) or set(header) != {1, 4} or header[1] != ALG_ED25519:
        raise ValueError("not RadioPost's COSE_Sign1 header")
    key_id = header[4]
    if not isinstance(key_id, bytes) or len(key_id) != 4:
        raise ValueError("not RadioPost's COSE_Sign1 header")
    return protected, key_id, payload, signature


def cose_verify(public: bytes, context: str, protected: bytes, payload: bytes, signature: bytes) -> bool:
    return ed25519.verify(public, cose_to_be_signed(protected, context, payload), signature)


# ─── JWS (the post office's public documents) ─────────────────────────────


def jws_open(text: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    """(header, payload, signing input, signature) of a compact JWS; SignatureError `malformed` when it is not
    three base64url parts with a JSON header and payload."""
    parts = text.strip().split(".") if isinstance(text, str) else []
    if len(parts) != 3:
        raise SignatureError("malformed", "not a JWS")
    try:
        header = json.loads(unb64url(parts[0]))
        payload = json.loads(unb64url(parts[1]))
        signature = unb64url(parts[2])
    except ValueError as err:
        raise SignatureError("malformed", "not a JWS") from err
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise SignatureError("malformed", "not a JWS")
    return header, payload, f"{parts[0]}.{parts[1]}".encode("ascii"), signature


def jws_verify(text: str, keys: dict[str, bytes]) -> dict[str, Any]:
    """The payload of a JWS signed by one of `keys` (kid in hex → public key)."""
    header, payload, signing_input, signature = jws_open(text)
    if header.get("alg") != "EdDSA" or "crit" in header:
        raise SignatureError("signature-invalid", "not an EdDSA JWS")
    public = keys.get(str(header.get("kid", "")))
    if public is None or not ed25519.verify(public, signing_input, signature):
        raise SignatureError("signature-invalid", "the JWS does not verify")
    return payload


def jws_sign(seed: bytes, payload: dict[str, Any]) -> str:
    """A compact JWS (for tests and a station's own documents)."""
    header = {"alg": "EdDSA", "kid": kid(ed25519.public_key(seed)).hex()}
    first = b64url(json.dumps(header, separators=(",", ":")).encode()) + "." + b64url(
        json.dumps(payload, separators=(",", ":")).encode())
    return first + "." + b64url(ed25519.sign(seed, first.encode("ascii")))
