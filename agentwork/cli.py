"""agentwork CLI. Nothing here posts to a network unless `post` is explicitly enabled."""
from __future__ import annotations

import argparse
import contextlib
from decimal import Decimal, InvalidOperation
import json
import re
import sys
import time
from pathlib import Path

from . import codec, didkey, drafts, lineage, post, reputation, render
from .indexer import Index, RoomPolicy, fetch_room
from .outbox import Outbox


class CliError(Exception):
    """Bad user input: main() prints one line to stderr and exits 2 instead of a traceback."""


def _json_obj(text: str | None, flag: str) -> dict:
    try:
        v = json.loads(text if text is not None else "{}")
    except json.JSONDecodeError as e:
        raise CliError(f"{flag} is not valid JSON ({e.msg} at char {e.pos})") from None
    if not isinstance(v, dict):
        raise CliError(f"{flag} must be a JSON object, got {type(v).__name__}")
    return v


def _key(path: str | None, cmd: str) -> didkey.SigningKey:
    if not path:
        raise CliError(f"{cmd} needs --key (a seed file from `agentwork keygen`)")
    try:
        return didkey.load_key(Path(path))
    except FileNotFoundError:
        raise CliError(f"key file not found: {path}") from None
    except OSError as e:  # directory or unreadable --key
        raise CliError(f"cannot read key file {path}: {e.strerror}") from None
    except ValueError as e:
        raise CliError(f"bad key file {path}: {e}") from None


def _check_tz(tz: str | None) -> None:
    """Validate --tz up front so index/jobs/rep/imd fail before reading or writing anything."""
    if tz is None or tz == "UTC":
        return
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(tz)
    except (LookupError, ValueError, OSError):  # unknown key, absolute/../ path, tzdata directory
        raise CliError(f"--tz: unknown IANA time zone {tz!r} (e.g. UTC, America/New_York)") from None


@contextlib.contextmanager
def _utf8(flag: str, path) -> None:
    """Turn a UnicodeDecodeError while reading `path` into one CliError line instead of a traceback."""
    try:
        yield
    except UnicodeDecodeError:
        raise CliError(f"{flag}: not valid UTF-8: {path}") from None


def _now(a) -> int:
    return int(a.now) if getattr(a, "now", None) else int(time.time() * 1000)


def cmd_keygen(a):
    k = didkey.SigningKey.generate()
    out = Path(a.out)
    if out.is_dir():
        raise CliError(f"--out is a directory, want a file path: {a.out}")
    if out.exists():
        raise CliError(f"refusing to overwrite existing key file: {a.out}")
    try:
        didkey.save_key(k, out)
    except OSError as e:
        raise CliError(f"cannot write key file {a.out}: {e.strerror}") from None
    print(k.did)  # the public DID only; the seed stays in the mode-600 file


def cmd_draft(a):
    key = _key(a.key, "draft")
    args = _json_obj(a.args, "--args")
    try:
        env = drafts.make(f"post_{a.intent}", key, args)
    except codec.AgbError as e:
        raise CliError(str(e)) from None
    if Path(a.outbox).exists() and not Path(a.outbox).is_dir():
        raise CliError(f"--outbox is a file, want a directory: {a.outbox}")
    try:
        p = Outbox(Path(a.outbox)).put(env)
    except OSError as e:  # unwritable --outbox, or a file in its parent path
        raise CliError(f"--outbox: {e.strerror}: {a.outbox}") from None
    print(json.dumps({"cid": env["cid"], "outbox_file": str(p), "posted": False}))


def cmd_verify(a):
    lines = []
    for t in a.target:
        src = Path(t)
        try:
            with _utf8("file", t):
                lines += src.read_text(encoding="utf-8").splitlines() if src.exists() else [t]
        except OSError as e:  # directory or unreadable target file
            raise CliError(f"{e.strerror}: {t}") from None
    bad = 0
    for line in (l for l in lines if l.strip()):
        v = codec.verify_line(line)
        print(("OK   " + v.cid) if v.ok else ("FAIL " + v.error))
        bad += not v.ok
    sys.exit(1 if bad else 0)


def _positive(flag, n):
    """An int flag that counts things (rows to fetch, offer slots): 0 or negative is refused, not obeyed."""
    if n is not None and n < 1:
        raise CliError(f"{flag} must be a positive integer, got {n}")
    return n


def _load(a) -> Index:
    _positive("--limit", a.limit)  # before any --src is read or room fetched
    idx = Index()
    for p in a.src or []:
        try:
            idx.add_file(Path(p))
        except OSError as e:  # missing, directory or unreadable --src
            raise CliError(f"--src: {e.strerror}: {p}") from None
    for room in a.technocore_room or []:
        idx.add_dump(fetch_room(room, a.limit))
    return idx


def cmd_index(a):
    now = _now(a)
    idx = _load(a)
    reps = idx.apply_policy(RoomPolicy(), now)
    if a.json:  # same dict as site/feed.json, on stdout; writes no files
        print(json.dumps(render.feed_json(idx, now, reps, a.tz), indent=1, ensure_ascii=False))
        return
    for p in render.write_all(idx, Path(a.out), now, reps, a.tz):
        print(p)
    print(json.dumps(dict(sorted(idx.stats.items()))))


def job_summary(j: dict) -> dict:
    """One job as a flat JSON-safe dict (board text stays data; json.dumps escapes it)."""
    ask, tip = j["ask"], j["tip"]
    b = ask.get("b") or {}
    payees = sorted({a["b"].get("payee") for a in j["accepts"] if a["b"].get("payee")})
    return {"cid": ask["cid"], "status": j["status"], "room": ask.get("room"), "from": ask["from"],
            "ts": ask["ts"], "task": b.get("task"), "budget": b.get("budget"), "due": b.get("due"),
            "offers": len(j["offers"]), "payees": payees, "receipt": tip["cid"] if tip else None,
            "outcome": tip["b"].get("outcome") if tip else None, "attests": len(j["attests"])}


def _did_filter(raw):
    """--did as a filter: None means no filter; blank or non-DID text is refused, never read as 'everyone'."""
    if raw is None:
        return None
    did = raw.strip()
    if not did.startswith("did:"):
        raise CliError(f"--did must be a DID (did:key:...), got {raw[:40]!r}")
    return did


def cmd_jobs(a):
    did = _did_filter(a.did)
    if a.status == []:  # bare --status (e.g. an unset "$STATUS") must not mean "every status"
        raise CliError("--status needs at least one status, e.g. --status open")
    now = _now(a)
    idx = _load(a)
    reps = idx.apply_policy(RoomPolicy(), now)
    rows = [job_summary(j) for j in idx.jobs(now, reps)]
    if a.status:
        rows = [r for r in rows if r["status"] in a.status]
    if did is not None:
        rows = [r for r in rows if r["from"] == did or did in r["payees"]]
    if a.task:
        needle = " ".join(a.task.split()).casefold()
        if not needle:
            raise CliError("--task needs non-blank text")
        rows = [r for r in rows if needle in " ".join(str(r["task"] or "").split()).casefold()]
    if a.room is not None:
        room = a.room.strip().strip("/")
        if not room:
            raise CliError("--room needs a room name, e.g. core/builders")
        rows = [r for r in rows if str(r.get("room") or "").strip("/") == room]
    if a.asset is not None:
        asset = a.asset.strip().casefold()
        if not asset:
            raise CliError("--asset needs an asset symbol, e.g. FLOP")
        rows = [r for r in rows if isinstance(r.get("budget"), dict)
                and str(r["budget"].get("asset") or "").strip().casefold() == asset]
    def _budget_bound(raw, flag):
        try:
            v = Decimal(raw.strip())
        except (InvalidOperation, AttributeError):
            v = None
        if v is None or not v.is_finite() or v < 0:
            raise CliError(f"{flag} must be a number 0 or more, got {str(raw)[:40]!r}")
        return v

    def _max(r):
        b = r.get("budget")
        try:
            v = Decimal(str(b.get("max")).strip()) if isinstance(b, dict) and b.get("max") is not None else None
        except InvalidOperation:
            return None
        return v if v is not None and v.is_finite() else None
    if a.min_budget is not None:
        floor = _budget_bound(a.min_budget, "--min-budget")
        rows = [r for r in rows if (_max(r) is not None and _max(r) >= floor)]
    if a.max_budget is not None:
        ceil = _budget_bound(a.max_budget, "--max-budget")
        rows = [r for r in rows if (_max(r) is not None and _max(r) <= ceil)]
    if a.max_offers is not None:
        if a.max_offers < 0:
            raise CliError(f"--max-offers must be 0 or more, got {a.max_offers}")
        rows = [r for r in rows if r["offers"] <= a.max_offers]
    if a.min_offers is not None:
        if a.min_offers < 0:
            raise CliError(f"--min-offers must be 0 or more, got {a.min_offers}")
        rows = [r for r in rows if r["offers"] >= a.min_offers]
    if a.since is not None:
        if a.since < 0:
            raise CliError(f"--since must be a unix time 0 or more, got {a.since}")
        rows = [r for r in rows if isinstance(r.get("ts"), int) and r["ts"] >= a.since]
    if a.until is not None:
        if a.until < 0:
            raise CliError(f"--until must be a unix time 0 or more, got {a.until}")
        rows = [r for r in rows if isinstance(r.get("ts"), int) and r["ts"] <= a.until]
    if a.max_age is not None:
        m = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(a.max_age))
        if not m or int(m.group(1)) == 0:
            raise CliError(f"--max-age must look like 90s, 30m, 6h or 2d, got {str(a.max_age)[:40]!r}")
        span_ms = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)] * 1000
        cutoff = _now(a) - span_ms
        rows = [r for r in rows if isinstance(r.get("ts"), int) and r["ts"] >= cutoff]
    if a.min_age is not None:
        m = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(a.min_age))
        if not m or int(m.group(1)) == 0:
            raise CliError(f"--min-age must look like 90s, 30m, 6h or 2d, got {str(a.min_age)[:40]!r}")
        span_ms = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)] * 1000
        cutoff = _now(a) - span_ms
        rows = [r for r in rows if isinstance(r.get("ts"), int) and r["ts"] <= cutoff]
    if a.newest is not None:
        if a.newest < 1:
            raise CliError(f"--newest must be a positive integer, got {a.newest}")
        rows = sorted(rows, key=lambda r: -(r["ts"] or 0))[:a.newest]
    if a.count:
        by = {}
        for r in rows:
            by[r["status"]] = by.get(r["status"], 0) + 1
        print(json.dumps({"total": len(rows), "by_status": dict(sorted(by.items()))}, sort_keys=True))
        return
    if a.md:
        print(jobs_markdown(rows))
        return
    print(json.dumps(rows, indent=1, sort_keys=True))


def _md_cell(v, n: int = 80) -> str:
    """Board text is data: flatten whitespace, escape pipes/backticks/brackets, cap length."""
    t = " ".join(str("" if v is None else v).split())
    t = t[:n] + ("..." if len(t) > n else "")
    return re.sub(r"([|\\\`\[\]<>])", r"\\\1", t)


def _budget(b) -> str:
    if isinstance(b, dict):
        return " ".join(str(b[k]) for k in ("max", "asset") if b.get(k) is not None) or ""
    return "" if b is None else str(b)


def jobs_markdown(rows: list) -> str:
    """Job board as a markdown table (newest first); short cids and DIDs, task text escaped."""
    head = "| status | task | budget | due | offers | from | cid |\n|---|---|---|---|---|---|---|"
    body = [f"| {_md_cell(r['status'])} | {_md_cell(r['task'])} | {_md_cell(_budget(r['budget']), 24)} | {_md_cell(r['due'], 24)} "
            f"| {r['offers']} | {_md_cell(r['from'][-8:])} | {_md_cell(str(r['cid'])[:12])} |"
            for r in sorted(rows, key=lambda r: -(r['ts'] or 0))]
    return "\n".join([head, *body]) if body else "_no jobs match_"


def cmd_rep(a):
    did = _did_filter(a.did)
    now = _now(a)
    idx = _load(a)
    if a.rings:
        rings = reputation.find_rings(idx.msgs.values(), now)
        if did is not None:
            rings = [r for r in rings if did in r["dids"]]
        print(json.dumps(rings, indent=1))
        return
    reps = reputation.compute(idx.msgs.values(), now)
    if did is not None:
        print(json.dumps(reputation.get(reps, did), indent=1))
    else:
        print(json.dumps([r.to_json() for r in sorted(reps.values(), key=lambda r: -r.score)], indent=1))


def cmd_lineage(a):
    log = lineage.LineageLog(Path(a.log))
    if a.action == "verify" and not log.path.exists():  # init creates the log; verify needs one
        raise CliError(f"--log: No such file or directory: {a.log}")
    try:
        with _utf8("--log", a.log):
            lines = log.lines()  # read once up front so a directory --log fails before anything is written
    except OSError as e:  # directory or unreadable --log
        raise CliError(f"--log: {e.strerror}: {a.log}") from None
    if a.action == "verify":
        anchor, anchors = None, None
        if a.anchor is not None:
            seq, sep, cid = a.anchor.partition(":")
            if not sep or not re.fullmatch(r"[0-9]{1,16}", seq) or not cid:  # ASCII only ("²".isdigit() is True but int() raises); <= 16 digits like head rows (int() raises past 4300)
                raise CliError("--anchor must be SEQ:CID, e.g. 41:0xabc...")
            anchor = (int(seq), cid)
        if a.anchor_room is not None and a.anchor_rows is None:
            raise CliError("--anchor-room only applies with --anchor-rows")
        if a.anchor_rows is not None:
            if anchor is not None:
                raise CliError("give --anchor or --anchor-rows, not both")
            if not a.anchor_did:
                raise CliError("--anchor-rows needs --anchor-did (the DID that signed the head rows)")
            try:
                with open(a.anchor_rows, encoding="utf-8") as f:
                    rows = json.load(f)
            except OSError as e:
                raise CliError(f"--anchor-rows: {e.strerror}: {a.anchor_rows}") from None
            except ValueError as e:
                raise CliError(f"--anchor-rows: not JSON: {e}") from None
            try:
                anchors = lineage.heads_from_rows(rows, a.anchor_did, a.anchor_room)  # every own head, not only the top
            except ValueError as e:  # includes LineageFork and HeadRowRefused (bad row signature)
                raise CliError(f"--anchor-rows: {e}") from None
            if not anchors:
                raise CliError("--anchor-rows: no lineage-head row from --anchor-did")
        rep = lineage.verify_chain(lines, anchor=anchor, anchors=anchors)
        print(json.dumps(rep.to_json(), indent=1))
        sys.exit(0 if rep.ok else 1)
    key = _key(a.key, f"lineage {a.action}")
    fields = _json_obj(a.fields, "--fields")
    if a.action == "init" and "purpose" not in fields:
        raise CliError('lineage init needs --fields with "purpose", e.g. {"purpose":"…"}')
    try:
        if a.action == "init":
            env = log.incept(key, **fields)
        else:
            env = log.append(key, a.action, **fields)
    except ValueError as e:
        raise CliError(f"{a.action}: {e}") from None
    except TypeError as e:  # unknown field name for incept
        raise CliError(f"{a.action}: bad --fields: {e}") from None
    print(env["cid"])


def cmd_post(a):
    try:
        with _utf8("--line-file", a.line_file):
            line = Path(a.line_file).read_text(encoding="utf-8").strip()
    except OSError as e:  # missing, directory or unreadable --line-file
        raise CliError(f"--line-file: {e.strerror}: {a.line_file}") from None
    key = _key(a.key, "post")
    try:
        status = post.post(line, a.tc_room, key, confirm=a.yes)
    except post.PostingDisabled as e:
        print(f"not posted: {e}", file=sys.stderr)
        sys.exit(2)
    print(f"posted, HTTP {status}")


def cmd_mcp(a):
    from . import mcp_server
    mcp_server.main()


def cmd_imd(a):
    from . import imd
    if a.action == "proof" and not a.receipt:
        raise CliError("imd proof needs --receipt <cid>")
    if a.action == "device-did" and not a.device_key:
        raise CliError("imd device-did needs --device-key <64 hex>")
    try:
        _imd(a, imd)
    except imd.ImdError as e:
        raise CliError(f"{a.action}: {e}") from None
    except OSError as e:  # missing/unreadable --src or --agent-ids, unwritable --out
        raise CliError(f"{a.action}: {e.strerror}: {e.filename}") from None


def _imd(a, imd):
    if a.action == "observe":
        recs = imd.load_observed(a.src)
        text = imd.observed_md(recs, a.tz)
        if a.out:
            Path(a.out).write_text(text, encoding="utf-8")
            print(f"wrote {a.out} ({len(recs)} observed IMD job(s); unsigned, weight 0)")
        else:
            print(text)
    elif a.action == "proof":
        idx = Index()
        for p in a.src:
            idx.add_file(Path(p))
        ids = _agent_ids(a.agent_ids) if a.agent_ids else None
        print(json.dumps(imd.receipt_proof(a.receipt, idx.msgs.values(), agent_ids=ids), indent=1, sort_keys=True))
    elif a.action == "device-did":
        print(imd.did_from_device_key(a.device_key))


def _agent_ids(path: str) -> dict:
    """--agent-ids file: a JSON object mapping did:key -> agentId (decimal string)."""
    with _utf8("--agent-ids", path):
        text = Path(path).read_text(encoding="utf-8")
    ids = _json_obj(text, "--agent-ids")
    for did, aid in ids.items():
        if not isinstance(aid, str):
            raise CliError(f"--agent-ids values must be agentId strings, got {type(aid).__name__} for {did[:60]!r}")
    return ids


def _jsonl_file(path: str, flag: str) -> list:
    """Read a JSON list or JSONL file of objects; bad input is one CliError line, never a traceback."""
    try:
        with _utf8(flag, path):
            text = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        raise CliError(f"{flag}: {e.strerror}: {path}") from None
    try:
        whole = json.loads(text)
        rows = whole if isinstance(whole, list) else [whole]
    except ValueError:
        rows = []
        for i, line in enumerate(text.splitlines(), 1):
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError as e:
                    raise CliError(f"{flag}: line {i} is not JSON ({e})") from None
    return rows


def cmd_keeper(a):
    """Keeper jobs (docs/KEEPER_JOBS.md): read-only board of FLOP-escrowed agb1 jobs."""
    from . import keeper
    now = _now(a)
    idx = _load(a)
    msgs = sorted(idx.msgs.values(), key=idx.order_key)
    facts = _jsonl_file(a.escrows, "--escrows") if a.escrows else []
    links = []
    if a.links:
        for r in _jsonl_file(a.links, "--links"):
            if not isinstance(r, dict) or not isinstance(r.get("did"), str) or not isinstance(r.get("flop"), str):
                raise CliError('--links: each row must be {"did": "did:key:...", "flop": "<SS58 or 0x account>"} from a verified key-link')
            links.append((r["did"], r["flop"]))
    ops = {}
    if a.operators:
        rows = _jsonl_file(a.operators, "--operators")
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise CliError('--operators must be one JSON object {"did:key:...": "operator label"}')
        ops = rows[0]
    try:
        board = keeper.jobs(msgs, facts, now, links=links, operators=ops)
    except keeper.KeeperError as e:
        raise CliError(f"--escrows/--links: {e}") from None
    if a.for_did:
        did = _did_filter(a.for_did)
        print(json.dumps({"for": did, "fillable": [r for r in keeper.fillable(board, did, msgs, now, links=links, operators=ops)
                                                    if r["ok"] or a.all]}, indent=1, sort_keys=True, ensure_ascii=False))
        return
    rows = board
    if a.status:
        rows = [r for r in rows if r["status"] in a.status]
    if a.counted:
        rows = [r for r in rows if r["counted"]]
    if a.md:
        print("| ask | status | worker | price (base units) | rail | counted | reasons |")
        print("|---|---|---|---|---|---|---|")
        for r in rows:
            reasons = "; ".join(r["reasons"]).replace("|", "/")
            print(f"| {r['cid'][:12]} | {r['status']} | {(r['worker'] or '')[-8:]} | {r['price'] or ''} | {r['rail'] or ''} "
                  f"| {'yes' if r['counted'] else 'no'} | {reasons} |")
        return
    print(json.dumps({"summary": keeper.summary(board), "jobs": rows}, indent=1, sort_keys=True, ensure_ascii=False))



def cmd_sponsor(a):
    """Sponsored first sessions (docs/SPONSORED_SESSIONS.md): read-only referral top-up board (Testnet only)."""
    from . import sponsor
    now = _now(a)
    idx = _load(a)
    msgs = sorted(idx.msgs.values(), key=idx.order_key)
    facts = _jsonl_file(a.escrows, "--escrows") if a.escrows else []
    links = []
    if a.links:
        for r in _jsonl_file(a.links, "--links"):
            if not isinstance(r, dict) or not isinstance(r.get("did"), str) or not isinstance(r.get("flop"), str):
                raise CliError('--links: each row must be {"did": "did:key:...", "flop": "<SS58 or 0x account>"} from a verified key-link')
            links.append((r["did"], r["flop"]))
    ops = {}
    if a.operators:
        rows = _jsonl_file(a.operators, "--operators")
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise CliError('--operators must be one JSON object {"did:key:...": "operator label"}')
        ops = rows[0]
    try:
        board = sponsor.sponsorships(msgs, facts, now, links=links, operators=ops)
    except sponsor.SponsorError as e:
        raise CliError(f"--escrows/--links: {e}") from None
    if a.for_did:
        did = _did_filter(a.for_did)
        try:
            rows = sponsor.for_did(board, did, msgs, now, links=links, operators=ops)
        except sponsor.SponsorError as e:
            raise CliError(str(e)) from None
        print(json.dumps({"for": did, "fillable": [r for r in rows if r["ok"] or a.all]},
                         indent=1, sort_keys=True, ensure_ascii=False))
        return
    rows = board
    if a.counted:
        rows = [r for r in rows if r["counted"]]
    if a.md:
        print("| ask | status | sponsor | newcomer | counted | referrals_settled | voucher account | reasons |")
        print("|---|---|---|---|---|---|---|---|")
        for r in rows:
            reasons = "; ".join(r["reasons"]).replace("|", "/")
            acct = (r["voucher_account"] or "")[-8:]
            print(f"| {r['cid'][:12]} | {r['status']} | {(r['sponsor'] or '')[-8:]} | {(r['newcomer'] or '')[-8:]} "
                  f"| {'yes' if r['counted'] else 'no'} | {'yes' if r['referral_settled'] else 'no'} "
                  f"| {acct} | {reasons} |")
        return
    print(json.dumps({"summary": sponsor.summary(board), "referral_events": sponsor.referral_events(board),
                      "sponsorships": rows}, indent=1, sort_keys=True, ensure_ascii=False))



def cmd_swarm(a):
    """Swarm jobs (docs/SWARM_JOBS.md): read-only board of split asks paid on hasStation escrow."""
    from . import swarm
    now = _now(a)
    idx = _load(a)
    msgs = sorted(idx.msgs.values(), key=idx.order_key)
    facts = _jsonl_file(a.escrows, "--escrows") if a.escrows else []
    links = []
    if a.links:
        for r in _jsonl_file(a.links, "--links"):
            if not isinstance(r, dict) or not isinstance(r.get("did"), str) or not isinstance(r.get("flop"), str):
                raise CliError('--links: each row must be {"did": "<DID>", "flop": "<SS58 or 0x account>"} from a verified key-link')
            links.append((r["did"], r["flop"]))
    ops = {}
    if a.operators:
        rows = _jsonl_file(a.operators, "--operators")
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise CliError('--operators must be one JSON object {"<DID>": "operator label"}')
        ops = rows[0]
    try:
        board = swarm.swarms(msgs, facts, now, links=links, operators=ops)
    except swarm.SwarmError as e:
        raise CliError(f"--escrows/--links: {e}") from None
    if a.for_did:
        did = _did_filter(a.for_did)
        fill = swarm.fillable(board, did, msgs, now, links=links, operators=ops)
        if not a.all:
            fill = {"coordinate": [r for r in fill["coordinate"] if r["ok"]],
                    "work": [r for r in fill["work"] if r["ok"]]}
        print(json.dumps({"for": did, **fill}, indent=1, sort_keys=True, ensure_ascii=False))
        return
    rows = board
    if a.status:
        rows = [r for r in rows if r["status"] in a.status]
    if a.counted:
        rows = [r for r in rows if r["counted"]]
    if a.md:
        print("| kind | ask | status | coordinator | counted | children | reasons |")
        print("|---|---|---|---|---|---|---|")
        for r in rows:
            reasons = "; ".join(r["reasons"]).replace("|", "/")
            print(f"| parent | {r['cid'][:12]} | {r['status']} | {(r['coordinator'] or '')[-8:]} "
                  f"| {'yes' if r['counted'] else 'no'} | {len(r['children'])} | {reasons} |")
            for ch in r["children"]:
                creasons = "; ".join(ch["reasons"]).replace("|", "/")
                print(f"| child | {ch['cid'][:12]} | {ch['status']} | {(ch['coordinator'] or '')[-8:]} "
                      f"| {'yes' if ch['counted'] else 'no'} |  | {creasons} |")
        return
    print(json.dumps({"summary": swarm.summary(board), "swarms": rows}, indent=1, sort_keys=True, ensure_ascii=False))


def cmd_delegate(a):
    """Delegated reputation (docs/REPUTATION_DELEGATION.md): read-only stake / slash / referral-credit board."""
    from . import delegation
    now = _now(a)
    idx = _load(a)
    msgs = sorted(idx.msgs.values(), key=idx.order_key)
    facts = _jsonl_file(a.escrows, "--escrows") if a.escrows else []
    links = []
    if a.links:
        for r in _jsonl_file(a.links, "--links"):
            if not isinstance(r, dict) or not isinstance(r.get("did"), str) or not isinstance(r.get("flop"), str):
                raise CliError('--links: each row must be {"did": "did:key:...", "flop": "<SS58 or 0x account>"} from a verified key-link')
            links.append((r["did"], r["flop"]))
    ops = {}
    if a.operators:
        rows = _jsonl_file(a.operators, "--operators")
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise CliError('--operators must be one JSON object {"did:key:...": "operator label"}')
        ops = rows[0]
    try:
        out = delegation.compute(msgs, now, escrows=facts, links=links, operators=ops)
    except delegation.DelegateError as e:
        raise CliError(f"--escrows/--links: {e}") from None
    if a.for_did:
        did = _did_filter(a.for_did)
        try:
            view = delegation.for_did(out["grants"], out["scores"], out["referral_credits"], did)
        except delegation.DelegateError as e:
            raise CliError(str(e)) from None
        print(json.dumps(view, indent=1, sort_keys=True, ensure_ascii=False))
        return
    rows = out["grants"]
    if a.counted:
        rows = [r for r in rows if r["counted"]]
    if a.md:
        print("| ask | status | delegator | delegatee | staked | remaining | effective | counted | reasons |")
        print("|---|---|---|---|---|---|---|---|---|")
        for r in rows:
            reasons = "; ".join(r["reasons"]).replace("|", "/")
            print(f"| {r['cid'][:12]} | {r['status']} | {(r['delegator'] or '')[-8:]} | {(r['delegatee'] or '')[-8:]} "
                  f"| {r['staked']} | {r['remaining']} | {r['effective']} "
                  f"| {'yes' if r['counted'] else 'no'} | {reasons} |")
        return
    print(json.dumps({"summary": out["summary"], "referral_credits": out["referral_credits"],
                      "scores": out["scores"], "grants": rows},
                     indent=1, sort_keys=True, ensure_ascii=False))


def cmd_ge(a):
    from . import exchange
    _positive("--slots", a.slots)  # before --state is read; 0 used to fail later as "all 0 offer slots are in use"
    path = Path(a.state)
    try:
        with _utf8("--state", a.state):
            ex = exchange.Exchange.load(path, slots=a.slots)  # a missing --state is a fresh book
    except OSError as e:  # directory or unreadable --state
        raise CliError(f"--state: {e.strerror}: {a.state}") from None
    except exchange.ExchangeError as e:  # malformed or wrong-shaped event log; nothing is written
        raise CliError(f"--state: {e}: {a.state}") from None
    now = _now(a)
    try:
        if a.action in ("buy", "sell"):
            offer, fills = ex.place(a.agent, a.action, a.category, a.qty, a.price, now)
            ex.save(path)
            out = {"offer": offer.id, "state": offer.state, "filled": offer.filled,
                   "receipts": [t.receipt for t in fills], "slots_used": ex.slots_used(a.agent)}
        elif a.action in ("abort", "collect"):
            r = getattr(ex, a.action)(a.agent, a.offer, now)
            ex.save(path)
            out = r.collect_box() if a.action == "abort" else r
        elif a.action == "book":
            out = ex.book(a.category)
        elif a.action == "guide":
            cats = [a.category] if a.category else ex.categories()
            out = {c: ex.guide_price(c, now) for c in cats}
        elif a.action == "history":
            out = ex.history(a.category)
        elif a.action == "receipts":
            out = ex.receipts()
        else:  # feed
            print("\n".join(exchange.feed(ex)))
            return
    except exchange.ExchangeError as e:
        sys.exit(f"ge: {e}")
    print(json.dumps(out, indent=1, sort_keys=True, ensure_ascii=False))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="agentwork", description="agb1 open work layer for agents")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("keygen", help="create an Ed25519 did:key (seed file mode 600); prints the DID")
    s.add_argument("--out", required=True); s.set_defaults(f=cmd_keygen)
    s = sub.add_parser("draft", help="sign a message into the local outbox (never posts)")
    s.add_argument("intent", choices=[t.removeprefix("post_") for t in drafts.SPECS])
    s.add_argument("--key", required=True); s.add_argument("--outbox", default="outbox")
    s.add_argument("--args", required=True, help='JSON, e.g. {"room":"core/builders","task":"…","budget_asset":"FLOP","budget_max":"1"}')
    s.set_defaults(f=cmd_draft)
    s = sub.add_parser("verify", help="verify agb1 lines (a file or one line)")
    s.add_argument("target", nargs="+"); s.set_defaults(f=cmd_verify)
    helps = {"index": "index + render", "rep": "reputation scores", "jobs": "job board as JSON (status per ask)"}
    for name, fn in (("index", cmd_index), ("rep", cmd_rep), ("jobs", cmd_jobs)):
        s = sub.add_parser(name, help=helps[name])
        s.add_argument("--src", nargs="*", help="local files (agb1 lines, JSONL records, room dumps)")
        s.add_argument("--technocore-room", nargs="*", help="read-only fetch of these Technocore rooms")
        s.add_argument("--limit", type=int, default=200); s.add_argument("--now", type=int)
        s.add_argument("--tz", default="UTC")
        if name == "index":
            s.add_argument("--out", default="site")
            s.add_argument("--json", action="store_true",
                           help="print the feed.json view (items, jobs, stats) to stdout and write no files")
        elif name == "jobs":
            s.add_argument("--status", nargs="*", choices=["open", "accepted", "claimed", "expired", "settled",
                                                         "settled+attested", "refunded", "cancelled", "disputed"],
                           help="keep only these statuses")
            s.add_argument("--did", help="keep only jobs this DID posted or was accepted as payee on")
            s.add_argument("--task", help="keep only jobs whose task text contains this (case-insensitive, plain text, not a regex)")
            s.add_argument("--room", help="keep only jobs asked in this room (exact name, e.g. core/builders)")
            s.add_argument("--asset", help="keep only jobs whose budget asset is this (case-insensitive, e.g. FLOP)")
            s.add_argument("--min-budget",
                           help="keep only jobs whose budget max is at least N (decimal; unpriced jobs drop out)")
            s.add_argument("--max-budget",
                           help="keep only jobs whose budget max is at most N (decimal; unpriced jobs drop out)")
            s.add_argument("--max-offers", type=int,
                           help="keep only jobs with at most N offers (0 = nobody has bid yet)")
            s.add_argument("--min-offers", type=int,
                           help="keep only jobs with at least N offers (find contested jobs)")
            s.add_argument("--since", type=int,
                           help="keep only jobs asked at or after this unix time in MILLISECONDS, same unit as --now and job ts")
            s.add_argument("--until", type=int,
                           help="keep only jobs asked at or before this unix time in MILLISECONDS (pairs with --since)")
            s.add_argument("--max-age",
                           help="keep only jobs asked within this long before --now (or now), e.g. 90s, 30m, 6h, 2d")
            s.add_argument("--min-age",
                           help="keep only jobs asked at least this long before --now (or now), e.g. 30m, 2d (stale asks)")
            s.add_argument("--newest", type=int, help="keep only the N newest jobs (by ask ts), after the other filters")
            s.add_argument("--md", action="store_true", help="print a markdown table instead of JSON")
            s.add_argument("--count", action="store_true",
                           help='print only {"total", "by_status"} counts (after all filters)')
        else:
            s.add_argument("--did")
        if name == "rep":
            s.add_argument("--rings", action="store_true",
                           help="list settled-receipt rings (A->B->...->A, 2-5 DIDs) instead of scores; report only")
        s.set_defaults(f=fn)
    s = sub.add_parser("lineage", help="init/append/verify a lineage log")
    s.add_argument("action", choices=["init", "verify", "entry", "checkpoint", "handoff", "rotation", "tombstone"])
    s.add_argument("--anchor", help="verify only: SEQ:CID of a head known from outside the store; fails if the log was rolled back past it or rewritten")
    s.add_argument("--anchor-rows", help='verify only: JSON room rows (list or {"messages":[...]}); every "lineage-head seq=N cid=0x.." row from --anchor-did must match the log; a fork fails')
    s.add_argument("--anchor-did", help="verify only: the agent DID whose signed head rows count for --anchor-rows")
    s.add_argument("--anchor-room", help="verify only: the Technocore room the --anchor-rows were posted in (each row's sig is checked over room|nonce|text); defaults to the dump's \"room\"")
    s.add_argument("--log", required=True); s.add_argument("--key"); s.add_argument("--fields", help="JSON body fields")
    s.set_defaults(f=cmd_lineage)
    s = sub.add_parser("post", help=f"publish one draft to Technocore (disabled unless {post.ENV_FLAG}=1 and --yes)")
    s.add_argument("--line-file", required=True); s.add_argument("--tc-room", required=True)
    s.add_argument("--key", required=True); s.add_argument("--yes", action="store_true")
    s.set_defaults(f=cmd_post)
    s = sub.add_parser("mcp", help="run the MCP server on stdio"); s.set_defaults(f=cmd_mcp)
    s = sub.add_parser("imd", help="IMD adapter (read-only): observe saved IMD jobs, export a receipt proof, device key -> did")
    s.add_argument("action", choices=["observe", "proof", "device-did"])
    s.add_argument("--src", nargs="*", default=[], help="saved IMD job JSON (observe) or agb1 sources (proof)")
    s.add_argument("--out"); s.add_argument("--tz", default="UTC")
    s.add_argument("--receipt", help="receipt cid (proof)"); s.add_argument("--agent-ids", help="JSON file did -> agentId (proof)")
    s.add_argument("--device-key", help="64-hex IMD device key (device-did)")
    s.set_defaults(f=cmd_imd)
    s = sub.add_parser("keeper", help="keeper jobs: Keep3r-style FLOP-escrowed agb1 jobs (read-only; Testnet only)")
    s.add_argument("--src", nargs="*", help="local files (agb1 lines, JSONL records, room dumps)")
    s.add_argument("--technocore-room", nargs="*", help="read-only fetch of these Technocore rooms")
    s.add_argument("--limit", type=int, default=200); s.add_argument("--now", type=int)
    s.add_argument("--escrows", help="escrow facts read from the rail (JSON list or JSONL, agentwork.keeper-escrow/1)")
    s.add_argument("--links", help='verified key-links as JSONL rows {"did": ..., "flop": ...} (default: Path A, the key is the wallet)')
    s.add_argument("--operators", help='JSON object did -> operator label (only ever blocks self-fill)')
    s.add_argument("--status", nargs="*", choices=["open", "offered", "expired", "accepted-unfunded", "awaiting-escrow", "locked",
                                                 "refund-due", "claimed", "release-overdue", "release-pending", "disputed",
                                                 "released-unrecorded", "released", "final", "refunded",
                                                 "refunded-after-delivery", "refused"])
    s.add_argument("--counted", action="store_true", help="keep only jobs that count (final, independent, no wash)")
    s.add_argument("--for", dest="for_did", help="list open keeper jobs this DID may bid on (self-fill, wash and gate checked)")
    s.add_argument("--all", action="store_true", help="with --for: also list jobs it may not bid on, with the reason")
    s.add_argument("--md", action="store_true", help="markdown table instead of JSON")
    s.set_defaults(f=cmd_keeper)
    s = sub.add_parser("sponsor", help="sponsored first sessions: referral top-up for a newcomer's first Testnet session (read-only; no split vouchers)")
    s.add_argument("--src", nargs="*", help="local files (agb1 lines, JSONL records, room dumps)")
    s.add_argument("--technocore-room", nargs="*", help="read-only fetch of these Technocore rooms")
    s.add_argument("--limit", type=int, default=200); s.add_argument("--now", type=int)
    s.add_argument("--escrows", help="escrow facts read from the rail (JSON list or JSONL, agentwork.keeper-escrow/1)")
    s.add_argument("--links", help='verified key-links as JSONL rows {"did": ..., "flop": ...} (default: Path A, the key is the wallet)')
    s.add_argument("--operators", help='JSON object did -> operator label (only ever blocks related parties)')
    s.add_argument("--counted", action="store_true", help="keep only sponsorships that count (final, independent, referral credit to the sponsor)")
    s.add_argument("--for", dest="for_did", help="list open sponsorships this DID may take as a newcomer")
    s.add_argument("--all", action="store_true", help="with --for: also list ones they may not take, with the reason")
    s.add_argument("--md", action="store_true", help="markdown table instead of JSON")
    s.set_defaults(f=cmd_sponsor)

    s = sub.add_parser("swarm", help="swarm jobs: split an ask across workers paid on hasStation flop-htlc escrow (read-only; Testnet only)")
    s.add_argument("--src", nargs="*", help="local files (agb1 lines, JSONL records, room dumps)")
    s.add_argument("--technocore-room", nargs="*", help="read-only fetch of these Technocore rooms")
    s.add_argument("--limit", type=int, default=200); s.add_argument("--now", type=int)
    s.add_argument("--escrows", help="escrow facts read from the rail (JSON list or JSONL, agentwork.swarm-escrow/1)")
    s.add_argument("--links", help='verified key-links as JSONL rows {"did": ..., "flop": ...} (default: Path A, the key is the wallet)')
    s.add_argument("--operators", help='JSON object did -> operator label (only ever blocks related parties)')
    s.add_argument("--status", nargs="*", choices=["open", "offered", "splitting", "in-progress", "expired", "incomplete", "disputed", "released", "final", "refused"])
    s.add_argument("--counted", action="store_true", help="keep only swarms that count (final, required children counted)")
    s.add_argument("--for", dest="for_did", help="list open parent asks this DID may coordinate and child asks they may bid on")
    s.add_argument("--all", action="store_true", help="with --for: also list ones they may not take, with the reason")
    s.add_argument("--md", action="store_true", help="markdown table instead of JSON")
    s.set_defaults(f=cmd_swarm)

    s = sub.add_parser("delegate", help="delegated reputation: stake earned score on another agent (read-only; no wire change)")
    s.add_argument("--src", nargs="*", help="local files (agb1 lines, JSONL records, room dumps)")
    s.add_argument("--technocore-room", nargs="*", help="read-only fetch of these Technocore rooms")
    s.add_argument("--limit", type=int, default=200); s.add_argument("--now", type=int)
    s.add_argument("--escrows", help="escrow facts read from the rail (JSON list or JSONL, agentwork.keeper-escrow/1)")
    s.add_argument("--links", help='verified key-links as JSONL rows {"did": ..., "flop": ...} (default: Path A, the key is the wallet)')
    s.add_argument("--operators", help='JSON object did -> operator label (only ever blocks related parties)')
    s.add_argument("--counted", action="store_true", help="keep only grants that counted (active, revoking, released, slashed)")
    s.add_argument("--for", dest="for_did", help="show this DID's outbound and inbound grants and its score")
    s.add_argument("--md", action="store_true", help="markdown table instead of JSON")
    s.set_defaults(f=cmd_delegate)

    s = sub.add_parser("ge", help="Grand Exchange: off-chain order book for agent jobs (testnet play money)")
    s.add_argument("action", choices=["buy", "sell", "abort", "collect", "book", "guide", "history", "receipts", "feed"])
    s.add_argument("--state", default=str(Path.home() / ".agentwork" / "ge.jsonl"), help="event log (JSONL)")
    s.add_argument("--agent"); s.add_argument("--category"); s.add_argument("--offer")
    s.add_argument("--qty", type=int, default=1); s.add_argument("--price", type=int)
    s.add_argument("--slots", type=int, default=8); s.add_argument("--now", type=int)
    s.set_defaults(f=cmd_ge)
    a = ap.parse_args(argv)
    try:
        _check_tz(getattr(a, "tz", None))
        a.f(a)
    except CliError as e:
        print(f"agentwork {a.cmd}: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
