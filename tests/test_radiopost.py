"""RadioPost (email by amateur radio): checked against the project's published test vectors.

The vectors (tests/radiopost_vectors/, from github.com/KK4ODA/RadioPost, CC BY 4.0) hold exact inputs and
outputs made by the RadioPost reference; an implementation that reproduces them agrees with every other one.
Their test keys are published there and good for nothing else.
"""

import asyncio
import json
import unittest
from pathlib import Path

from aprs_kiss_core.radiopost import api, cbor, client, crypto, dns, ed25519, gateway, identity, message, pdu

VECTORS = Path(__file__).parent / "radiopost_vectors"


def load(name: str) -> dict:
    return json.loads((VECTORS / name).read_text(encoding="utf-8"))


KEYS = {k["label"]: k for k in load("keys.json")["keys"]}
CREDS = {c["name"]: bytes.fromhex(c["credential_hex"]) for c in load("credentials.json")["credentials"]}
MESSAGES = {m["name"]: m for m in load("messages.json")["messages"]}


def seed(label: str) -> bytes:
    return bytes.fromhex(KEYS[label]["seed_hex"])


def store(known=("radiopost.org", "hampost.org"), dns_only=(), revoked=None) -> identity.KeyStore:
    s = identity.KeyStore()
    for label, k in KEYS.items():
        if not label.startswith("po:") or label.split(":")[1] not in known:
            continue
        if label.endswith(":new") and k["kid_hex"] not in dns_only:
            s.add(label.split(":")[1], bytes.fromhex(k["public_hex"]), k["not_before"], k["not_after"])
            continue
        period = (None, None) if k["kid_hex"] in dns_only else (k["not_before"], k["not_after"])
        s.add(label.split(":")[1], bytes.fromhex(k["public_hex"]), *period)
    for domain, r in (revoked or {}).items():
        s.revoked_serials[domain] = set(r.get("serials", []))
        s.revoked_kids[domain] = {bytes.fromhex(x) for x in r.get("kids", [])}
    return s


class CborTest(unittest.TestCase):
    def test_vectors(self):
        v = load("cbor.json")
        for case in v["valid"]:
            raw = bytes.fromhex(case["hex"])
            self.assertEqual(cbor.encode(cbor.decode(raw)), raw, case["what"])
        for case in v["invalid"]:
            with self.assertRaises(cbor.CborError, msg=case["why"]):
                cbor.decode(bytes.fromhex(case["hex"]))


class KeysTest(unittest.TestCase):
    def test_public_keys_and_ids(self):
        for k in KEYS.values():
            pub = ed25519.public_key(bytes.fromhex(k["seed_hex"]))
            self.assertEqual(pub.hex(), k["public_hex"])
            self.assertEqual(crypto.kid(pub).hex(), k["kid_hex"])

    def test_sign_and_verify(self):
        s = seed("device:facundo")
        sig = crypto.sign(s, crypto.CTX_SESSION, b"x")
        self.assertTrue(crypto.verify(ed25519.public_key(s), crypto.CTX_SESSION, b"x", sig))
        self.assertFalse(crypto.verify(ed25519.public_key(s), crypto.CTX_LOGIN, b"x", sig))  # another context


class MessageTest(unittest.TestCase):
    def test_vectors(self):
        v = load("messages.json")
        for m in v["messages"]:
            canonical = bytes.fromhex(m["canonical_hex"])
            self.assertEqual(message.decode_canonical(canonical).canonical(), canonical, m["name"])
            cid = message.content_id(canonical)
            self.assertEqual(cid.hex(), m["content_id_hex"])
            self.assertEqual(message.id_text(cid), m["content_id_text"])
            self.assertEqual(message.id_from_text(m["content_id_text"]), cid)
            for air in m["air"]:
                self.assertEqual(message.from_air(bytes.fromhex(air["hex"]))[0], canonical, m["name"])
        for case in v["invalid"]:
            with self.assertRaises(message.MessageError, msg=case["why"]) as ctx:
                message.from_air(bytes.fromhex(case["air_hex"]))
            self.assertEqual(ctx.exception.code, case["expect"], case["why"])
        for case in v["taken"]:
            canonical, _ = message.from_air(bytes.fromhex(case["air_hex"]))
            self.assertEqual(message.content_id(canonical).hex(), case["content_id_hex"], case["why"])
        for case in v["invalid_ids"]:
            self.assertIsNone(message.id_from_text(case["text"]), case["why"])

    def test_a_new_message(self):
        m = message.Message.new("Me@Example.org", ["You@Example.org"], "Hi", "line\r\nnext\r", date=1)
        self.assertEqual((m.sender, m.to, m.body), ("me@example.org", ["you@example.org"], "line\nnext\n"))
        air = message.air_form(m.canonical())
        self.assertEqual(message.check_air(air, m.id).body, m.body)


class CredentialTest(unittest.TestCase):
    def test_made_byte_for_byte(self):
        for c in load("credentials.json")["credentials"]:
            raw = crypto.cose_sign1(seed(c["signed_by"]), crypto.CTX_CREDENTIAL, bytes.fromhex(c["payload_hex"]))
            self.assertEqual(raw.hex(), c["credential_hex"], c["name"])
            self.assertEqual(identity.Credential.parse(raw).hash.hex(), c["credential_hash_hex"])

    def test_verification(self):
        for v in load("credentials.json")["verification"]:
            raw = bytes.fromhex(v["credential_hex"]) if v["credential_hex"] else CREDS[v["credential"]]
            try:
                identity.Credential.parse(raw).verify(store(v["known_post_offices"], v["dns_only_kids"],
                                                            v["revoked"]), v["now"], *v["need"])
                got = "ok"
            except identity.IdentityError as err:
                got = err.code
            self.assertEqual(got, v["expect"], v["what"])


class StatementTest(unittest.TestCase):
    def test_base_callsigns(self):
        for case in load("statements.json")["base_callsigns"]:
            self.assertEqual(identity.base_callsign(case["callsign"]), case["base"])

    def test_signed_byte_for_byte(self):
        s = load("statements.json")["statements"][0]
        st = identity.Statement.decode(bytes.fromhex(s["statement_hex"]))
        self.assertEqual(st.encode().hex(), s["statement_hex"])
        self.assertEqual(st.sign(seed("device:facundo")).hex(), s["signature_hex"])

    def test_verification(self):
        keys = store()
        for v in load("statements.json")["verification"]:
            replay = identity.ReplayCache()
            for address, nonce in v["seen"]:
                replay.add(address, bytes.fromhex(nonce), v["now"])
            try:
                identity.verify_statement(
                    identity.Statement.decode(bytes.fromhex(v["statement_hex"])), bytes.fromhex(v["signature_hex"]),
                    identity.Credential.parse(CREDS[v["credential"]]), keys, v["now"], v["verifier"],
                    v["verifier_role"], challenge=bytes.fromhex(v["challenge_hex"]) if v["challenge_hex"] else None,
                    replay=replay, sent_nonce=bytes.fromhex(v["sent_nonce_hex"]) if v["sent_nonce_hex"] else None)
                got = "ok"
            except identity.IdentityError as err:
                got = err.code
            self.assertEqual(got, v["expect"], v["what"])


class PduTest(unittest.TestCase):
    def test_vectors(self):
        v = load("pdus.json")
        for p in v["pdus"]:
            self.assertEqual(pdu.frame(pdu.decode(bytes.fromhex(p["pdu_hex"]))).hex(), p["frame_hex"], p["name"])
        for case in v["invalid"]:
            with self.assertRaises(pdu.PduError, msg=case["why"]) as ctx:
                pdu.Reader(1024).feed(bytes.fromhex(case["frame_hex"]))
            self.assertEqual(ctx.exception.code, case["expect"])
        for case in v["subjects"]:
            self.assertEqual(pdu.cut_subject(case["subject"]), case["cut"], case["what"])

    def test_reader_joins_pieces(self):
        frames = pdu.frame({0: pdu.DONE}) * 2
        r = pdu.Reader()
        self.assertEqual(r.feed(frames[:3]), [])
        self.assertEqual(len(r.feed(frames[3:])), 2)


class DnsTest(unittest.TestCase):
    def test_records(self):
        v = load("dns.json")
        for r in v["records"]:
            self.assertEqual(dns.parse_record(r["txt"]) is not None, r["result"] is not None, r["what"])
        for r in v["record_sets"]:
            self.assertEqual(dns.api_url(r["txts"]), r["api"], r["what"])

    def test_answer_parsing(self):
        q = dns._query("_radiopost.example.org", 7)
        txt = b"v=RP1; t=api; url=https://po.example.org/rp/v1"
        answer = (bytes.fromhex("0007818000010001 00000000".replace(" ", "")) + q[12:]
                  + b"\xc0\x0c" + bytes.fromhex("00100001 0000012c".replace(" ", ""))
                  + (len(txt) + 1).to_bytes(2, "big") + bytes([len(txt)]) + txt)
        self.assertEqual(dns._answers(answer, 7), ([txt.decode()], False))


class ApiSigningTest(unittest.TestCase):
    """The bytes a client and a gateway sign for the post office API (RP-5 §3, §6)."""

    def test_vectors(self):
        v = load("api.json")
        sent = []

        class Answer:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return self.body

        def opener(answers):
            def open_(req, timeout):
                sent.append(json.loads(req.data) if req.data else None)
                return Answer(json.dumps(answers.pop(0)).encode())
            return open_

        login = v["login"]
        po = api.PostOffice(login["base_url"], opener=opener([
            {"nonce": crypto.b64url(bytes.fromhex(login["nonce_hex"])), "expires": 1},
            {"token": "tok_x", "expires": 9e9}]))
        po.login(bytes.fromhex(login["credential_hex"]), seed(login["device"]))
        self.assertEqual(crypto.unb64url(sent[-1]["signature"]).hex(), login["signature_hex"])
        self.assertEqual(po.token, "tok_x")

        e = v["enroll"]
        po = api.PostOffice(e["base_url"], opener=opener([{"credential": crypto.b64url(b"c")}]))
        self.assertEqual(po.enroll(e["address"], e["operator"], e["code"], seed(e["device"])), b"c")
        self.assertEqual(crypto.unb64url(sent[-1]["signature"]).hex(), e["signature_hex"])
        self.assertEqual(crypto.unb64url(sent[-1]["device"]).hex(), e["device_public_hex"])

        r = v["register_gateway"]
        po = api.PostOffice(r["base_url"], opener=opener([{"credential": crypto.b64url(b"g")}]))
        po.register_gateway({"callsign": r["callsign"]}, seed(r["device"]))
        self.assertEqual(crypto.unb64url(sent[-1]["signature"]).hex(), r["signature_hex"])

        ap = v["apply"]
        po = api.PostOffice(ap["base_url"], opener=opener([{"application": "ap_1", "status": "pending"}]))
        po.apply(ap["address"], ap["operator"], "Name", "contact@example.org", seed(ap["device"]))
        self.assertEqual(crypto.unb64url(sent[-1]["signature"]).hex(), ap["signature_hex"])

    def test_problem(self):
        err = api._problem(422, json.dumps({"code": 4, "name": "credential-expired"}).encode())
        self.assertEqual(err.code, "credential-expired")
        self.assertEqual(api._problem(429, b"<html>").code, "busy")


def session01():
    s = load("session-01.json")
    ctx = s["context"]
    account = client.Account("facundo@radiopost.org", "KK4ODA", seed("device:facundo"), CREDS["facundo"])
    outbox = []
    for o in ctx["outgoing"]:
        canonical = bytes.fromhex(MESSAGES[o["message"]]["canonical_hex"])
        m = message.decode_canonical(canonical)
        outbox.append(client.Outgoing(message.content_id(canonical), b"\x00" + canonical, m.priority, m.date, m.to))
    return s, ctx, account, outbox


class FakePostOffice:
    """A post office as RP-5 §5 answers a gateway, checking statements as one would."""

    def __init__(self, ctx, me="N1CALL-10"):
        self.ctx, self.me, self.keys = ctx, me, store()
        self.picked, self.handed, self.closed = [], [], False

    async def open(self, *, statement, signature, credential, started, gateway_session, cursor, partials, renew):
        st = identity.Statement.decode(statement)
        try:
            identity.verify_statement(st, signature, identity.Credential.parse(credential), self.keys, started,
                                      self.me, challenge=st.challenge)
        except identity.IdentityError as err:
            raise gateway.BackendError(err.code) from err
        waiting = []
        for w in self.ctx["waiting"]:
            m = message.decode_canonical(bytes.fromhex(MESSAGES[w["message"]]["canonical_hex"]))
            waiting.append({"serial": w["serial"], "id": bytes.fromhex(w["content_id_hex"]), "from": m.sender,
                            "subject": m.subject, "size": w["air_bytes"], "priority": m.priority,
                            "held": False, "third_party": m.sender.endswith("@example.com")})
        return gateway.Opened("s_1", waiting, [(cid, 0) for cid in st.messages], [])

    async def message(self, session, serial):
        w = next(w for w in self.ctx["waiting"] if w["serial"] == serial)
        return b"\x00" + bytes.fromhex(MESSAGES[w["message"]]["canonical_hex"])

    async def hand_in(self, session, messages):
        self.handed += messages
        return [(cid, "accepted", "") for cid, _ in messages]

    async def pickups(self, session, serials):
        self.picked += serials

    async def files(self, session, files):
        return "asked"

    async def waiting_page(self, session, after, limit):
        return [], 0

    async def close(self, session):
        self.closed = True


class SessionTest(unittest.TestCase):
    def test_client_byte_for_byte(self):
        s, ctx, account, outbox = session01()
        hello = pdu.decode(bytes.fromhex(s["transmissions"][0]["pdus"][0]["pdu_hex"]))
        c = client.ClientSession(account, "N1CALL-10", outbox, now=ctx["client_clock"], cursor=hello[9],
                                 auto=hello[10], send_credential=False, nonce=hello[7], compressions=(0, 1, 2),
                                 choose=lambda waiting: [420] if any(w[0] == 420 for w in waiting) else [])
        ts = s["transmissions"]
        self.assertEqual(c.start().hex(), ts[0]["bytes_hex"])
        for i in range(1, len(ts), 2):
            answer = c.feed(bytes.fromhex(ts[i]["bytes_hex"]))
            if i + 1 < len(ts):
                self.assertEqual(answer.hex(), ts[i + 1]["bytes_hex"], f"transmission {i + 2}")
        self.assertTrue(c.finished)
        self.assertEqual([r.serial for r in c.received], [419, 420])
        self.assertEqual(len(c.sent), 2)

    def test_gateway_byte_for_byte(self):
        s, ctx, _account, _outbox = session01()
        po = FakePostOffice(ctx)
        state = gateway.GatewayState()
        cred = identity.Credential.parse(CREDS["facundo"])
        state.credentials[cred.hash] = cred.raw  # it holds his credential from an earlier visit

        async def run():
            gw = gateway.GatewaySession("N1CALL-10", po, state, clock=lambda: ctx["gateway_clock"],
                                        session_id=bytes.fromhex(ctx["session_id_hex"]))
            ts = s["transmissions"]
            for i in range(0, len(ts), 2):
                answer = await gw.feed(bytes.fromhex(ts[i]["bytes_hex"]))
                if i + 1 < len(ts):
                    self.assertEqual(answer.hex(), ts[i + 1]["bytes_hex"], f"transmission {i + 2}")
            await gw.link_lost()

        asyncio.run(run())
        self.assertEqual(po.picked, s["after"]["gateway_reports_picked_up"])
        self.assertEqual([cid.hex() for cid, _ in po.handed], s["after"]["gateway_hands_in"])
        self.assertTrue(po.closed)

    def test_client_and_gateway_together(self):
        """Our client against our gateway, the credential not held and the clock off: a challenge."""
        _s, ctx, account, outbox = session01()
        po = FakePostOffice(ctx)

        async def run():
            gw = gateway.GatewaySession("N1CALL-10", po, gateway.GatewayState(), clock=lambda: ctx["gateway_clock"])
            c = client.ClientSession(account, "N1CALL-10", outbox, now=ctx["client_clock"] - 3600,
                                     send_credential=False, choose=lambda w: [x[0] for x in w])
            data = c.start()
            for _ in range(10):
                data = await gw.feed(data)
                data = c.feed(data)
                if c.finished:
                    break
            return c

        c = asyncio.run(run())
        self.assertTrue(c.finished, c.log)
        self.assertIsNone(c.error)
        self.assertEqual(sorted(r.serial for r in c.received), [419, 420, 421])
        self.assertEqual(len(c.sent), 2)
        self.assertIn("→ AUTH", c.log)
        self.assertIn("→ CREDENTIAL", c.log)

    def test_station_to_station_caller(self):
        """Facundo calls Ana's client: it proves itself, he sends only the message addressed to her."""
        s = load("session-03.json")
        ctx = s["context"]
        account = client.Account("facundo@radiopost.org", "KK4ODA", seed("device:facundo"), CREDS["facundo"])
        hello = pdu.decode(bytes.fromhex(s["transmissions"][0]["pdus"][0]["pdu_hex"]))
        outbox = []
        for o in ctx["outgoing"]:
            canonical = bytes.fromhex(MESSAGES[o["message"]]["canonical_hex"])
            m = message.decode_canonical(canonical)
            outbox.append(client.Outgoing(message.content_id(canonical), b"\x00" + canonical, m.priority, m.date,
                                          m.to))
        c = client.ClientSession(account, hello[5], outbox, now=hello[6], cursor=0, auto=hello[10],
                                 send_credential=13 in hello, nonce=hello[7], keys=store(),
                                 compressions=tuple(hello.get(12, {}).get(1, (0, 1))))
        ts = s["transmissions"]
        self.assertEqual(c.start().hex(), ts[0]["bytes_hex"])
        self.assertEqual(c.feed(bytes.fromhex(ts[1]["bytes_hex"])).hex(), ts[2]["bytes_hex"])
        c.feed(bytes.fromhex(ts[3]["bytes_hex"]))
        self.assertTrue(c.finished)
        self.assertEqual(c.peer.address, "ana@hampost.org")
        self.assertEqual(len(c.received), 1)
        self.assertEqual(len(c.sent), 1)


if __name__ == "__main__":
    unittest.main()


class OverAx25Test(unittest.TestCase):
    """A client station calls a gateway station over a simulated AX.25 channel; the post office is a fake."""

    def test_call(self):
        import tempfile
        from unittest import mock

        from aprs_kiss_core import session as session_mod
        from aprs_kiss_core.ax25 import Address, Frame
        from aprs_kiss_core.radiopost import service, store

        _s, ctx, account, outbox = session01()
        po = FakePostOffice(ctx)

        async def run(tmp):
            stations = {}

            def sender(me):
                async def send(raw):
                    frame = Frame.decode(raw)
                    other = stations["gw"] if me == "client" else stations["client"]
                    await asyncio.sleep(0.01)
                    if me == "client":
                        other.handle_gateway_frame(frame, [], True)
                    else:
                        other.handle_call_frame(frame)
                return send

            c = service.RadioPost(Path(tmp) / "c", Address.parse("N0CALL"), sender("client"))
            g = service.RadioPost(Path(tmp) / "g", Address.parse("N1CALL"), sender("gw"))
            stations.update(client=c, gw=g)
            g.start_gateway(Address.parse("N1CALL-10"), backend=po)
            a = store.AccountFile(account.address, account.operator, account.seed.hex(), account.credential.hex())
            c.mailbox.save_account(a)
            for o in outbox:
                c.mailbox.compose(message.decode_canonical(o.air[1:]))
            c.start_call("N1CALL-10", [])
            for _ in range(400):
                await asyncio.sleep(0.05)
                if c.call.state == "done" and not g.gateway_links:
                    break
            return c, g

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(session_mod, "T2", 0.02):
            c, g = asyncio.run(run(tmp))
            self.assertEqual(c.call.state, "done", c.log)
            self.assertEqual(c.last_result["received"], 3, c.log)
            self.assertEqual(c.last_result["sent"], 2)
            self.assertFalse(c.last_result["error"], c.log)
            self.assertEqual(len(c.mailbox.list("inbox")), 3)
            self.assertEqual(c.mailbox.list("outbox"), [])
            self.assertEqual(c.mailbox.account().cursor, 421)
            self.assertEqual(sorted(po.picked), [419, 420, 421])
            self.assertEqual(len(po.handed), 2)
            self.assertTrue(po.closed)


class EngineRoutingTest(unittest.IsolatedAsyncioTestCase):
    """The station engine passes frames for the gateway's SSID to RadioPost, and the gateway answers."""

    async def test_gateway_ssid(self):
        import tempfile

        from aprs_kiss_core.ax25 import PF, U_SABM, U_UA, Address, Frame
        from aprs_kiss_core.config import Config
        from aprs_kiss_core.engine import Engine, TransmitRefused

        _s, ctx, _a, _o = session01()
        with tempfile.TemporaryDirectory() as tmp:
            conf = Config(callsign="OK1SIM-7", host="127.0.0.1", port=9, radiopost_gateway=True).validate()
            engine = Engine(conf, Path(tmp))
            sent = []

            async def send_frame(raw):
                sent.append(Frame.decode(raw))

            engine.send_frame = send_frame
            engine.radiopost.send_frame = send_frame
            self.assertEqual(engine.exclusive_mode, "radiopost")  # like BBS SERVER: nothing else runs
            self.assertFalse(engine.accept_incoming)
            with self.assertRaises(TransmitRefused):
                engine.connect("N0CALL")
            self.assertIn("not registered", engine.radiopost.gateway_error)  # no gateway.json yet
            engine.radiopost.start_gateway(Address.parse("OK1SIM-10"), backend=FakePostOffice(ctx))
            engine.set_tx(True)
            sabm = Frame(Address.parse("OK1SIM-10"), Address.parse("N0CALL"), [], b"", U_SABM | PF, None, True)
            engine._on_frame(sabm.encode())
            await asyncio.sleep(0.1)
            self.assertIn("N0CALL", engine.radiopost.gateway_links)
            self.assertTrue(any(f.control & ~PF == U_UA and f.source == Address.parse("OK1SIM-10") for f in sent))
            engine.radiopost.stop_gateway()
