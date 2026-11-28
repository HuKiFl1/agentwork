#!/usr/bin/env python3
"""Regenerate vectors/agb1-v1.json from PUBLIC deterministic test keys."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agentwork import codec  # noqa: E402
from agentwork.testkeys import test_key  # noqa: E402

TS = 1795000000000
alice, bob = test_key("alice"), test_key("bob")


def vec(name, key, label, t, room, b, **kw):
    env = codec.build(key, t, room, b, ts=TS + kw.pop("dt", 0), n=kw.pop("n"), **kw)
    core = {k: v for k, v in env.items() if k not in ("cid", "sig")}
    return {"name": name, "key_label": label, "did": key.did, "core": core,
            "canonical_core": codec.canonical(core), "cid": env["cid"], "sig": env["sig"], "wire": codec.encode(env)}


valid = [
    vec("ask-basic", alice, "alice", "ask", "core/builders",
        {"task": "Review diff of tclk PR 160; 200 words; list risks", "budget": {"asset": "FLOP", "max": "2000000000000000000", "net": "flop-testnet"}, "due": TS + 1800000},
        k=["review", "tclk"], lang="en", n="0000000000000001"),
    vec("ask-unicode", alice, "alice", "ask", "app/demo/jobs",
        {"task": "Traduire en français: «bonjour» — ✓ 🚀", "budget": {"asset": "FLOP", "max": "1"}}, lang="fr", n="0000000000000002"),
]
valid.append(vec("offer", bob, "bob", "offer", "core/builders",
                 {"price": {"asset": "FLOP", "amt": "1500000000000000000"}, "eta": 900000, "rails": ["flop-htlc"]},
                 ref=valid[0]["cid"], dt=60000, n="0000000000000003"))
valid.append(vec("lineage-inception", alice, "alice", "lineage", "lineage",
                 {"kind": "inception", "seq": 0, "purpose": "test lineage"}, n="0000000000000004"))
# String limits count Unicode code points (SPEC §3), not UTF-16 units: 140 astral chars (280 units)
# is exactly at the friend_request note limit in both codecs; 141 is over it in both.
ASTRAL = "\U0001F680"
valid.append(vec("note-limit-astral", alice, "alice", "friend_request", "core/builders",
                 {"to": bob.did, "note": ASTRAL * 140}, n="0000000000000005"))
# U+007F (DEL) is ASCII but not printable: python's ensure_ascii escapes it as \u007f, and so must ts,
# or the codecs compute different cids and ts rejects a python-signed line as non-canonical (SPEC §1).
valid.append(vec("note-del", alice, "alice", "note", "core/builders",
                 {"text": "del\x7fhere ~ \x1f end"}, n="0000000000000006"))

w0 = valid[0]["wire"]
env0 = json.loads(w0[5:])


def mutate(f):
    e = json.loads(w0[5:]); f(e); return "agb1 " + codec.canonical(e)


invalid = [
    {"name": "tampered-body", "line": mutate(lambda e: e["b"].update(task="changed"))},
    {"name": "bad-sig", "line": mutate(lambda e: e.update(sig=valid[2]["sig"]))},
    {"name": "unknown-envelope-key", "line": mutate(lambda e: e.update(x=1))},
    {"name": "unknown-body-key", "line": mutate(lambda e: e["b"].update(extra="y"))},
    {"name": "float-value", "line": w0.replace('"due":' + str(TS + 1800000), '"due":1.5')},
    {"name": "non-canonical-spacing", "line": w0.replace('{"b":', '{ "b":', 1)},
    {"name": "missing-ref-on-offer", "line": "agb1 " + codec.canonical({k: v for k, v in json.loads(valid[2]["wire"][5:]).items() if k != "ref"})},
    {"name": "wrong-prefix", "line": "agb2 " + w0[5:]},
    {"name": "schema-mismatch", "line": mutate(lambda e: e.update(s="agb.offer/1"))},
    {"name": "note-over-limit-astral", "line": codec.PREFIX + codec.canonical(
        (lambda e: (e.update(cid=codec.compute_cid(e), sig=alice.sign(codec.SIG_DOMAIN + codec.compute_cid(e).encode("ascii"))), e)[1])(
            {"t": "friend_request", "s": "agb.friend_request/1", "from": alice.did, "ts": TS, "n": "0000000000000006",
             "room": "core/builders", "b": {"to": bob.did, "note": ASTRAL * 141}}))},
]
def resigned(f, base=w0, key=alice):
    """Mutate, then recompute cid and re-sign, so the field under test is the only defect."""
    e = json.loads(base[5:]); f(e); e.pop("cid"); e.pop("sig")
    e["cid"] = codec.compute_cid(e)
    e["sig"] = key.sign(codec.SIG_DOMAIN + e["cid"].encode("ascii"))
    return codec.PREFIX + codec.canonical(e)


# Unknown fields named like Object.prototype members (SPEC §2) are unknown fields like any other.
# A JS validator that tests membership with `k in schema` sees them as inherited and lets them through.
for where, name in (("b", "constructor"), ("b", "toString"), ("b", "hasOwnProperty"), ("b", "__proto__"),
                    ("envelope", "valueOf"), ("envelope", "constructor"), ("envelope", "isPrototypeOf")):
    tgt = (lambda e: e["b"]) if where == "b" else (lambda e: e)
    invalid.append({"name": f"unknown-{where}-key-{name}-signed",
                    "line": resigned(lambda e, tgt=tgt, name=name: tgt(e).__setitem__(name, "x"))})
lin0 = valid[3]["wire"]
invalid.append({"name": "unknown-lineage-key-constructor-signed",
                "line": resigned(lambda e: e["b"].__setitem__("constructor", "x"), base=lin0)})
# A lineage kind that is not a string (SPEC §6) is a malformed body, not a crash: python looked it up
# in a dict and raised TypeError (unhashable) on a list or object, out of decode, verify_line and indexers.
for name, kind in (("list", ["entry"]), ("object", {"entry": 1}), ("int", 1), ("null", None)):
    invalid.append({"name": f"lineage-kind-{name}-signed",
                    "line": resigned(lambda e, kind=kind: e["b"].__setitem__("kind", kind), base=lin0)})
# Only ASCII SP/HT/LF/CR around a line are transport framing (SPEC §1). Any other padding is
# rejected, so Python str.strip() and JS String.trim() (different sets) cannot disagree on a verdict.
for name, pad in (("pad-file-separator", "\x1c"), ("pad-unit-separator", "\x1f"), ("pad-next-line", "\x85"),
                  ("pad-nbsp", "\u00a0"), ("pad-line-separator", "\u2028"), ("pad-ideographic-space", "\u3000"),
                  ("pad-bom", "\ufeff"), ("pad-vertical-tab", "\x0b"), ("pad-form-feed", "\x0c")):
    invalid.append({"name": name, "line": pad + w0 + pad})
    invalid.append({"name": name + "-leading", "line": pad + w0})
out = {"spec": "agb1", "version": 1,
       "keys": "seed = sha256(utf8('agentwork public test key: ' + key_label)); PUBLIC TEST KEYS",
       "cid": "0x + sha256('FLOP::agb::v1|' + canonical_core)", "sig_message": "'agb1-sig|' + cid",
       "valid": valid, "invalid": invalid}
(ROOT / "vectors").mkdir(exist_ok=True)
(ROOT / "vectors" / "agb1-v1.json").write_text(json.dumps(out, indent=1, ensure_ascii=True) + "\n")
print("wrote", len(valid), "valid and", len(invalid), "invalid vectors")
