import json

import pytest

from agentwork import codec, didkey
from conftest import ROOT

V = json.loads((ROOT / "vectors" / "agb1-v1.json").read_text())


@pytest.mark.parametrize("v", V["valid"], ids=lambda v: v["name"])
def test_valid_vectors(v):
    from agentwork.testkeys import test_key
    key = test_key(v["key_label"])
    assert key.did == v["did"]
    assert codec.canonical(v["core"]) == v["canonical_core"]
    assert codec.compute_cid(v["core"]) == v["cid"]
    env = codec.decode(v["wire"])
    assert codec.encode(env) == v["wire"]
    c = v["core"]
    again = codec.build(key, c["t"], c["room"], c["b"], ts=c["ts"], n=c["n"], ref=c.get("ref"), prev=c.get("prev"),
                        k=c.get("k"), lang=c.get("lang"), att=c.get("att"))
    assert codec.encode(again) == v["wire"]  # Ed25519 is deterministic


@pytest.mark.parametrize("v", V["invalid"], ids=lambda v: v["name"])
def test_invalid_vectors(v):
    with pytest.raises(codec.AgbError):
        codec.decode(v["line"])


def test_fresh_key_round_trip(keys):
    k = keys["a"]
    env = codec.build(k, "ask", "app/demo/jobs", {"task": "naïve ✓ 🚀", "budget": {"asset": "FLOP", "max": "5"}}, k=["x"])
    line = codec.encode(env)
    assert line.isascii()
    assert codec.decode(line)["cid"] == env["cid"]
    assert repr(k).startswith("SigningKey(did=")


def test_other_key_cannot_sign_for_from(keys):
    env = codec.build(keys["a"], "note", "core/builders", {"text": "hi"})
    env["sig"] = keys["b"].sign(codec.SIG_DOMAIN + env["cid"].encode())
    with pytest.raises(codec.AgbError, match="signature"):
        codec.validate(env)


def test_swap_from_breaks_cid(keys):
    env = codec.build(keys["a"], "note", "core/builders", {"text": "hi"})
    env["from"] = keys["b"].did
    with pytest.raises(codec.AgbError):
        codec.validate(env)


@pytest.mark.parametrize("body", [
    {"task": "", "budget": {"asset": "FLOP", "max": "1"}},
    {"task": "x", "budget": {"asset": "flop", "max": "1"}},
    {"task": "x", "budget": {"asset": "FLOP", "max": "01"}},
    {"task": "x", "budget": {"asset": "FLOP", "max": 1}},
    {"task": "x", "budget": {"asset": "FLOP", "max": "1"}, "due": True},
    {"task": "x", "budget": {"asset": "FLOP", "max": "1"}, "due": 2**60},
    {"task": "x" * 1001, "budget": {"asset": "FLOP", "max": "1"}},
])
def test_bad_ask_bodies(keys, body):
    with pytest.raises(codec.AgbError):
        codec.build(keys["a"], "ask", "core/builders", body)


def test_refs_required_and_rooms(keys):
    with pytest.raises(codec.AgbError):
        codec.build(keys["a"], "claim", "core/builders", {"deliverable": "x"})
    with pytest.raises(codec.AgbError):
        codec.build(keys["a"], "note", "Core/Builders", {"text": "x"})
    with pytest.raises(codec.AgbError):
        codec.build(keys["a"], "note", "a/b/c/d/e", {"text": "x"})


def test_duplicate_keys_rejected(keys):
    line = codec.encode(codec.build(keys["a"], "note", "core/builders", {"text": "x"}))
    dup = line.replace('{"b":{"text":"x"}', '{"b":{"text":"x","text":"x"}')
    with pytest.raises(codec.AgbError):
        codec.decode(dup)


def test_wire_cap(keys):
    with pytest.raises(codec.AgbError):
        codec.build(keys["a"], "note", "core/builders", {"text": "\u00e9" * 1000})  # 6 chars each escaped


def test_wire_cap_boundary_matches_ts(keys):
    # same edge as ts/test.mjs "max wire": a 4,096-char line builds and decodes, 4,097 is refused by build
    def mk(text):
        return codec.build(keys["a"], "note", "core/builders", {"text": text}, ts=1767225600000, n="00112233445566aa")

    def text_for(length):
        t = length - (len(codec.encode(mk("a"))) - 1)
        x = t // 6 - 1
        return "\u00e9" * x + "a" * (t - 6 * x)

    edge = codec.encode(mk(text_for(codec.MAX_WIRE)))
    assert len(edge) == codec.MAX_WIRE
    assert codec.decode(edge)["b"]["text"] == text_for(codec.MAX_WIRE)
    with pytest.raises(codec.AgbError, match="wire form exceeds 4096 chars"):
        mk(text_for(codec.MAX_WIRE + 1))


def test_did_roundtrip(keys):
    did = keys["c"].did
    assert didkey.did_from_public(didkey.public_key(did)) == did
    assert not didkey.is_did("did:key:z6Mkbad")


# SPEC §1 framing: only ASCII SP/HT/LF/CR around a wire line are stripped. Python's str.strip()
# and JS String.trim() strip different Unicode sets (\x1c-\x1f/\x85 vs \ufeff), so the two codecs
# used to disagree on whether a padded line verified.
@pytest.mark.parametrize("pad", [" ", "\t", "\r\n", " \t\r\n "])
def test_ascii_whitespace_padding_still_decodes(pad):
    w0 = V["valid"][0]["wire"]
    assert codec.decode(pad + w0 + pad)["cid"] == V["valid"][0]["cid"]
    assert codec.looks_like_agb1(pad + w0)


@pytest.mark.parametrize("pad", ["\x1c", "\x85", "\u00a0", "\u2028", "\ufeff", "\x0b"])
def test_non_ascii_padding_is_not_agb1(pad):
    w0 = V["valid"][0]["wire"]
    assert not codec.looks_like_agb1(pad + w0)
    assert not codec.verify_line(pad + w0).ok


def test_index_file_does_not_strip_unicode_padding(tmp_path, keys):
    from agentwork.indexer import Index
    env = codec.build(keys["a"], "note", "core/x", {"text": "hi"})
    (tmp_path / "pad.agb1").write_text("\u00a0" + codec.encode(env) + "\u3000\n  " + codec.encode(env) + " \n", encoding="utf-8")
    idx = Index()
    idx.add_file(tmp_path / "pad.agb1")
    assert idx.stats["valid"] == 1 and idx.stats["duplicate"] == 0
