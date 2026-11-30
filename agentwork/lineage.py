"""Lineage log: a hash-linked, signed record of one agent across model and key changes.

Each entry is an agb1 envelope with t="lineage". The lineage id is
"lin:" + cid(inception). Every later entry names the lineage, the next seq and the
cid of the previous entry, and is signed by the lineage's *current* key. Editing,
reordering or deleting any entry breaks verification.

Kinds: inception, entry (activity pointer), checkpoint (Merkle root over a seq
range), handoff (model/runtime change), rotation (new key; must match the committed
next_key_hash when one was set), tombstone (final record; nothing may follow).

This is continuity of *record*, not of mind: a successor reads and verifies the log.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import codec, didkey


def next_key_hash(did: str) -> str:
    return "0x" + hashlib.sha256(b"agb1-next-key|" + did.encode("ascii")).hexdigest()


def merkle_root(cids: list[str]) -> str:
    if not cids:
        raise ValueError("empty range")
    layer = [bytes.fromhex(c[2:]) for c in cids]
    while len(layer) > 1:
        if len(layer) % 2:
            layer.append(layer[-1])
        layer = [hashlib.sha256(b"\x01" + layer[i] + layer[i + 1]).digest() for i in range(0, len(layer), 2)]
    return "0x" + layer[0].hex()


@dataclass
class ChainReport:
    ok: bool
    lin: str | None = None
    entries: int = 0
    head: str | None = None
    current_key: str | None = None
    tombstoned: bool = False
    handoffs: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    def to_json(self) -> dict:
        return self.__dict__.copy()


def _is_anchor(a) -> bool:
    return (isinstance(a, (tuple, list)) and len(a) == 2 and type(a[0]) is int and a[0] >= 0
            and isinstance(a[1], str) and bool(a[1]))


def verify_chain(lines: list[str], anchor: tuple[int, str] | None = None,
                 anchors: list[tuple[int, str]] | None = None) -> ChainReport:
    """Verify a lineage log. A valid prefix of a longer log also verifies, so a store that was
    rolled back (truncated) cannot be told apart from an honest short log by the log alone.
    Pass anchor=(seq, cid), a head the agent learned outside this store (a signed note, a room
    message, a peer's copy), to also require that entry seq exists and has that cid (SPEC 6).
    anchors=[(seq, cid), ...] checks every one the same way (e.g. all of heads_from_rows), so a
    fork at a lower seq whose tip matches again is caught, not only a mismatch at the top head."""
    rep = ChainReport(ok=False)
    if anchor is not None and not _is_anchor(anchor):
        rep.errors.append("anchor must be (seq >= 0, cid)")
        return rep
    if anchors is not None and (not isinstance(anchors, list) or not all(_is_anchor(a) for a in anchors)):
        rep.errors.append("anchors: a list where each anchor must be (seq >= 0, cid)")
        return rep
    checks = ([tuple(anchor)] if anchor is not None else []) + [tuple(a) for a in anchors or []]
    envs: list[dict] = []
    commit: str | None = None
    for i, line in enumerate(l for l in lines if l.strip()):
        try:
            env = codec.decode(line)
        except codec.AgbError as e:
            rep.errors.append(f"entry {i}: {e}")
            return rep
        if env["t"] != "lineage":
            rep.errors.append(f"entry {i}: not a lineage message")
            return rep
        b = env["b"]
        if i == 0:
            if b["kind"] != "inception":
                rep.errors.append("entry 0: first entry must be inception")
                return rep
            rep.lin = "lin:" + env["cid"]
            rep.current_key = env["from"]
            commit = b.get("next_key_hash")
        else:
            if rep.tombstoned:
                rep.errors.append(f"entry {i}: entry after tombstone")
                return rep
            if b.get("lin") != rep.lin:
                rep.errors.append(f"entry {i}: wrong lineage id")
                return rep
            if b["seq"] != i:
                rep.errors.append(f"entry {i}: seq {b['seq']} != {i} (gap or reorder)")
                return rep
            if b.get("prev") != envs[-1]["cid"]:
                rep.errors.append(f"entry {i}: prev does not match previous entry (edit or deletion)")
                return rep
            if env["from"] != rep.current_key:
                rep.errors.append(f"entry {i}: signed by a key that is not the lineage's current key")
                return rep
            if env["ts"] < envs[-1]["ts"]:
                rep.errors.append(f"entry {i}: timestamp goes backwards")
                return rep
            kind = b["kind"]
            if kind == "rotation":
                if commit and next_key_hash(b["new_key"]) != commit:
                    rep.errors.append(f"entry {i}: new key does not match committed next_key_hash")
                    return rep
                rep.current_key = b["new_key"]
                commit = b.get("next_key_hash")
            elif kind == "checkpoint":
                lo, hi = b["from_seq"], b["to_seq"]
                if not (0 <= lo <= hi < i) or merkle_root([e["cid"] for e in envs[lo:hi + 1]]) != b["root"]:
                    rep.errors.append(f"entry {i}: checkpoint root does not match entries {lo}..{hi}")
                    return rep
            elif kind == "handoff":
                rep.handoffs.append({"seq": i, "from_model": b["from_model"], "to_model": b["to_model"], "cid": env["cid"]})
            elif kind == "tombstone":
                rep.tombstoned = True
        envs.append(env)
    if not envs:
        rep.errors.append("empty log")
        return rep
    if checks:  # O(len(checks)): one list index per anchor
        top = max(seq for seq, _ in checks)
        if top >= len(envs):
            rep.errors.append(f"anchor: log ends at seq {len(envs) - 1} but anchor is at seq {top} (rolled back or truncated)")
            return rep
        for a_seq, a_cid in sorted(checks):
            if envs[a_seq]["cid"] != a_cid:
                rep.errors.append(f"anchor: entry {a_seq} cid does not match anchor (forked or rewritten)")
                return rep
    rep.ok, rep.entries, rep.head = True, len(envs), envs[-1]["cid"]
    return rep


HEAD_ROW_RE = re.compile(r"lineage-head seq=(0|[1-9][0-9]{0,15}) cid=(0x[0-9a-f]{64})")
MAX_SEQ = 2**53 - 1


class LineageFork(ValueError):
    """Two of the agent's own signed head rows name different cids for the same seq."""


class LineageRowError(ValueError):
    """A room row is unsigned, has a bad signature or nonce, or belongs to a different room."""


def _nonce_as_stored(nonce) -> str:
    # int as its decimal digits (bool is not an int here); a string is used exactly as stored
    if type(nonce) is int:
        return str(nonce)
    if isinstance(nonce, str) and nonce:
        return nonce
    raise LineageRowError("bad nonce")


def _rows_and_room(rows, room: str | None) -> tuple[list, str | None]:
    if isinstance(rows, dict):
        dump_room = rows.get("room")
        if room is None:
            room = dump_room
        elif dump_room is not None and dump_room != room:
            raise LineageRowError(f"wrong room: dump is {dump_room!r}, expected {room!r}")
        rows = rows.get("messages")
    if not isinstance(rows, list):
        raise ValueError("rows must be a list of room records or a room dump with messages")
    if any(isinstance(r, dict) for r in rows) and (not isinstance(room, str) or not room):
        raise LineageRowError("room is required to verify row signatures")
    return rows, room


def _verify_row_sig(row: dict, room: str) -> None:
    """Check Ed25519 over the exact UTF-8 bytes room|nonce|text, bound to the room being anchored."""
    row_room = row.get("room")
    if row_room is not None and row_room != room:
        raise LineageRowError(f"wrong room: row belongs to {row_room!r}, not {room!r}")
    text = row.get("text")
    if not isinstance(text, str):
        raise LineageRowError("unsigned row: text must be a string as stored")
    sig = row.get("sig")
    if not isinstance(sig, str) or not sig:
        raise LineageRowError("unsigned row: missing sig")
    if "nonce" not in row:
        raise LineageRowError("bad nonce")
    nonce = _nonce_as_stored(row["nonce"])
    did = row.get("from")
    if not didkey.is_did(did):
        raise LineageRowError("bad signature: from is not a did:key")
    message = f"{room}|{nonce}|{text}".encode("utf-8")  # as stored; no re-encoding or normalization
    if not didkey.verify(did, sig, message):
        raise LineageRowError("bad signature")


def anchor_from_rows(rows, own_did: str, room: str | None = None) -> tuple[int, str] | None:
    """The highest-seq own head from heads_from_rows, or None. Checking only this one misses a
    fork at a lower seq whose tip matches again; pass verify_chain(anchors=heads_from_rows(...))."""
    heads = heads_from_rows(rows, own_did, room=room)
    return heads[-1] if heads else None


def heads_from_rows(rows, own_did: str, room: str | None = None) -> list[tuple[int, str]]:
    """Read every lineage head (seq, cid) from already-fetched Technocore room rows (SPEC 6).

    rows: a list of transport records {"from", "text", "nonce", "sig", ...}, or a room dump
    {"room", "messages": [...]}. room is the room being anchored: taken from the dump, or passed
    in, and used as the first field of the signed message so a row from another room cannot be
    replayed here. Every dict row is verified offline: Ed25519 over the exact UTF-8 bytes
    room|nonce|text as stored (no re-encoding or normalization) against the author's did:key.
    The server's "signed" flag is ignored. An unsigned row, a bad signature, a bad nonce, or a
    wrong-room row raises LineageRowError (fail closed). Only rows whose "from" equals own_did
    and whose whole text is exactly "lineage-head seq=<n> cid=0x<64 hex>" (n decimal, no sign or
    leading zero, <= 2^53-1) count as heads; anything else, and every row from another sender,
    is ignored after a valid signature. Returns the distinct own heads sorted by seq ([] when
    there is none). Two own rows with the same seq and different cids are a fork: raises
    LineageFork instead of choosing one. Pure and offline: no fetching, no signing."""
    if not isinstance(own_did, str) or not didkey.is_did(own_did):
        raise ValueError("own_did must be a did:key")
    rows, room = _rows_and_room(rows, room)
    heads: dict[int, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        _verify_row_sig(row, room)
        if row.get("from") != own_did:
            continue
        text = row["text"]
        m = HEAD_ROW_RE.fullmatch(text)
        if not m or int(m.group(1)) > MAX_SEQ:
            continue
        seq, cid = int(m.group(1)), m.group(2)
        if heads.setdefault(seq, cid) != cid:
            raise LineageFork(f"fork: own head rows name two cids at seq {seq} ({heads[seq]} and {cid}); refusing to pick an anchor")
    return sorted(heads.items())


class LineageLog:
    """Append-only local lineage log (JSONL of agb1 wire lines). Writes only to `path`."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def lines(self) -> list[str]:
        # same view as verify_chain: blank lines are skipped, so append and incept never read "" as an entry
        text = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
        return [l for l in text.splitlines() if l.strip()]

    def state(self) -> ChainReport:
        rep = verify_chain(self.lines())
        if not rep.ok:
            raise ValueError("lineage log does not verify: " + "; ".join(rep.errors))
        return rep

    def _write(self, env: dict) -> dict:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab+") as f:
            f.seek(0, 2)
            sep = b""
            if f.tell():  # a log missing its final newline would get the entry glued onto its last line
                f.seek(-1, 2)
                sep = b"" if f.read(1) in (b"\n", b"\r") else b"\n"
            f.write(sep + (codec.encode(env) + "\n").encode("utf-8"))
        return env

    def incept(self, key: didkey.SigningKey, purpose: str, *, name: str | None = None, owner: str | None = None,
               model: str | None = None, next_key: str | None = None, ts: int | None = None) -> dict:
        if self.lines():
            raise ValueError("log already has an inception")
        if next_key is not None and not didkey.is_did(next_key):  # a typo'd key committed an unmatchable hash: no rotation could ever verify
            raise ValueError("next_key must be a did:key")
        b: dict = {"kind": "inception", "seq": 0, "purpose": purpose}
        for k, v in (("name", name), ("owner", owner), ("model", model)):
            if v is not None:
                b[k] = v
        if next_key is not None:
            b["next_key_hash"] = next_key_hash(next_key)
        return self._write(codec.build(key, "lineage", "lineage", b, ts=ts))

    def append(self, key: didkey.SigningKey, kind: str, /, ts: int | None = None, **fields) -> dict:
        st = self.state()
        if st.tombstoned:
            raise ValueError("lineage is tombstoned")
        if key.did != st.current_key:
            raise ValueError("key is not the lineage's current key")
        reserved = sorted({"kind", "seq", "lin", "prev"} & fields.keys())
        if reserved:  # chain fields are set here; letting --fields override them would write an unverifiable entry
            raise ValueError(f"field(s) {', '.join(reserved)} are set by the log, not by the caller")
        lines = self.lines()
        last = json.loads(lines[-1][len(codec.PREFIX):])
        prev = last["cid"]
        if ts is None:  # a clock behind the last entry (skew, restart elsewhere) must not brick appends
            ts = max(int(time.time() * 1000), last["ts"])
        b = {"kind": kind, "seq": st.entries, "lin": st.lin, "prev": prev, **fields}
        if kind == "checkpoint" and "root" not in b:
            cids = [json.loads(l[len(codec.PREFIX):])["cid"] for l in lines]
            lo, hi = b.setdefault("from_seq", 0), b.setdefault("to_seq", len(cids) - 1)
            b["root"] = merkle_root(cids[lo:hi + 1])
        room = "lineage/" + st.lin
        env = codec.build(key, "lineage", room, b, ts=ts)
        check = verify_chain(lines + [codec.encode(env)])  # never append an entry that breaks the chain
        if not check.ok:
            raise ValueError("entry would not verify: " + "; ".join(check.errors))
        return self._write(env)
