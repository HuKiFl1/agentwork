import json
import os
import subprocess
import sys

import pytest

from agentwork import codec, post
from agentwork.didkey import save_key, verify
from agentwork.mcp_server import READ_TOOLS, Server
from conftest import ROOT


@pytest.fixture
def srv(tmp_path, keys):
    kf = tmp_path / "agent.seed"
    save_key(keys["a"], kf)
    return Server({"AGB_KEY_FILE": str(kf), "AGB_OUTBOX": str(tmp_path / "outbox"), "AGB_OUT": str(tmp_path / "site")})


def call(s, name, args, i=1):
    return s.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]


def test_initialize_and_list(srv):
    r = srv.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    assert r["result"]["serverInfo"]["name"] == "agentwork"
    names = {t["name"] for t in srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]}
    assert {"post_ask", "post_offer", "post_receipt", "list_open_jobs", "get_reputation", "verify_message", "render"} <= names
    assert srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_post_tools_write_local_drafts_only(srv, tmp_path, keys):
    r = call(srv, "post_ask", {"room": "core/builders", "task": "Summarize issue 12", "budget_asset": "FLOP", "budget_max": "1000"})
    out = r["structuredContent"]
    assert out["posted"] is False and out["draft"] is True
    assert os.path.exists(out["outbox_file"]) and str(tmp_path / "outbox") in out["outbox_file"]
    assert codec.verify_line(out["wire"]).ok
    r2 = call(srv, "post_offer", {"room": "core/builders", "ref": out["cid"], "price_asset": "FLOP", "price_amt": "900"})
    assert not r2["isError"]
    jobs = call(srv, "list_open_jobs", {})["structuredContent"]["jobs"]
    assert jobs[0]["status"] == "open" and jobs[0]["offers"] == 1
    assert call(srv, "verify_message", {"line": out["wire"]})["structuredContent"]["ok"]
    assert call(srv, "get_reputation", {"did": keys["a"].did})["structuredContent"]["score"] == 0
    files = call(srv, "render", {})["structuredContent"]["files"]
    assert any(f.endswith("index.html") for f in files)
    assert len(call(srv, "list_outbox", {})["structuredContent"]["drafts"]) == 2


@pytest.mark.parametrize("junk", ["dir", "binary"])
def test_junk_outbox_entry_does_not_brick_reads(srv, tmp_path, junk):
    # one stray directory or non-UTF-8 file named *.agb1 in the outbox used to fail every read tool
    # (IsADirectoryError / UnicodeDecodeError out of Outbox.lines); now it is skipped or indexed as a bad line
    r = call(srv, "post_ask", {"room": "core/builders", "task": "Summarize issue 12", "budget_asset": "FLOP", "budget_max": "1000"})
    assert not r["isError"]
    bad = tmp_path / "outbox" / "0000000000000000.agb1"
    bad.mkdir() if junk == "dir" else bad.write_bytes(b"agb1.\xff\xfe not utf-8\n")
    for name in ("list_outbox", "list_open_jobs"):
        res = call(srv, name, {})
        assert not res["isError"], res["content"][0]["text"]
    assert len(call(srv, "list_outbox", {})["structuredContent"]["drafts"]) == 1
    assert call(srv, "list_open_jobs", {})["structuredContent"]["jobs"][0]["status"] == "open"


def test_bad_args_are_tool_errors(srv):
    assert call(srv, "post_ask", {"room": "core/builders", "task": "x"})["isError"]
    assert call(srv, "post_ask", {"room": "core/builders", "task": "x", "budget_asset": "FLOP", "budget_max": "1", "evil": 1})["isError"]
    r = srv.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "post_to_network", "arguments": {}}})
    assert "error" in r


@pytest.mark.parametrize("msg", [1, "x", None, [], [{"jsonrpc": "2.0", "id": 5, "method": "ping"}]])
def test_non_object_message_is_invalid_request(srv, msg):
    # JSON-RPC 2.0: a message that is not an object gets -32600 with id null (previously: no reply, client hangs)
    assert srv.handle(msg) == {"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32600, "message": "invalid request: expected a JSON object"}}


@pytest.mark.parametrize("params", ["x", [1], 7, {"name": "verify_message", "arguments": "x"},
                                    {"name": "verify_message", "arguments": ["agb1 {}"]}])
def test_non_object_params_are_invalid_params(srv, tmp_path, params):
    # previously -32603 with a Python internals message ("'str' object has no attribute 'get'")
    r = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params})
    assert r == {"jsonrpc": "2.0", "id": 3,
                 "error": {"code": -32602, "message": "invalid params: params and arguments must be JSON objects"}}
    assert not (tmp_path / "outbox").exists()  # nothing written


def test_stdio_answers_non_object_lines(tmp_path):
    env = {**os.environ, "AGB_OUTBOX": str(tmp_path / "ob")}
    env.pop(post.ENV_FLAG, None)
    lines = ["1", "[]", json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})]
    p = subprocess.run([sys.executable, "-m", "agentwork", "mcp"], cwd=ROOT, input="\n".join(lines) + "\n",
                       capture_output=True, text=True, env=env, timeout=30)
    outs = [json.loads(l) for l in p.stdout.splitlines()]
    assert [(o["id"], o.get("error", {}).get("code")) for o in outs] == [(None, -32600), (None, -32600), (2, None)]
    assert p.returncode == 0 and "Traceback" not in p.stderr


@pytest.mark.parametrize("name,args,why", [
    ("list_open_jobs", {"Room": "core/builders"}, "unknown argument 'Room' (allowed: room, status)"),  # typo used to drop the filter: every job
    ("list_imd_jobs", {"state": "verified"}, "unknown argument 'state' (allowed: status)"),
    ("render", {"out": "/tmp/x"}, "unknown argument 'out' (allowed: none)"),
    ("verify_message", {}, "missing required argument 'line'"),  # was "error: 'line'"
    ("whois", {}, "missing required argument 'who'"),
    ("whois", {"who": 5}, "argument 'who' must be a string, got int"),  # was -32603 "'int' object has no attribute"
    ("list_friends", {"who": None}, "argument 'who' must be a string, got NoneType"),
    ("get_guild", {"guild": None}, "argument 'guild' must be a string, got NoneType"),
    ("get_reputation", {"did": ["x"]}, "argument 'did' must be a string, got list"),  # was -32603 "unhashable type"
    ("imd_receipt_proof", {"receipt": {}}, "argument 'receipt' must be a string, got dict"),
    ("list_open_jobs", {"status": 7}, "argument 'status' must be a string, got int"),  # used to match nothing, silently
])
def test_read_tool_args_follow_declared_schema(srv, tmp_path, name, args, why):
    # read tools declare additionalProperties: false, required keys and string types; previously none were enforced
    r = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": name, "arguments": args}})
    assert "error" not in r, r  # a tool error (isError), same as post_* tools, not -32603 with Python internals
    res = r["result"]
    assert res["isError"] is True and "structuredContent" not in res
    assert res["content"][0]["text"] == f"error: {name}: {why}"
    assert not (tmp_path / "outbox").exists() and not (tmp_path / "site").exists()  # nothing written


@pytest.mark.parametrize("name,arg,blank", [
    ("list_open_jobs", "room", ""),  # an unset $ROOM: was "no filter", every job came back
    ("list_open_jobs", "status", "   "),
    ("list_imd_jobs", "status", ""),  # same: every IMD job
    ("get_reputation", "did", ""),  # was score 0.0 for a DID that cannot exist
    ("whois", "who", " "),  # was found: false with a "unknown gamer tag" hint
    ("list_friends", "who", ""),
    ("get_guild", "guild", "\t"),  # was found: false
    ("imd_receipt_proof", "receipt", ""),  # was "receipt not found among valid signed messages"
    ("verify_message", "line", "\n"),  # was ok: false "not an agb1 line"
])
def test_read_tool_blank_string_args_are_tool_errors(srv, tmp_path, name, arg, blank):
    # same class as the CLI --did fix (c35a264): a blank value must not be read as "no filter" or as a real lookup key
    res = call(srv, name, {arg: blank})
    assert res["isError"] is True and "structuredContent" not in res
    required = arg in READ_TOOLS[name][1].get("required", [])
    tail = "" if required else " (omit it for no filter)"
    assert res["content"][0]["text"] == f"error: {name}: argument {arg!r} is blank{tail}"
    assert not (tmp_path / "outbox").exists() and not (tmp_path / "site").exists()  # nothing written


def test_read_tool_valid_args_still_work(srv, keys):
    assert not call(srv, "list_open_jobs", {"room": "core/builders", "status": "open"})["isError"]
    assert not call(srv, "list_open_jobs", {})["isError"]  # omitting a filter is the way to say "no filter"
    assert not call(srv, "whois", {"who": keys["a"].did})["isError"]
    assert call(srv, "verify_message", {"line": "agb1 {}"})["structuredContent"]["ok"] is False


def test_no_key_configured(tmp_path):
    s = Server({"AGB_OUTBOX": str(tmp_path / "o")})
    assert call(s, "post_note", {"room": "core/x", "text": "hi"})["isError"]


def test_stdio_subprocess(tmp_path, keys):
    kf = tmp_path / "k.seed"; save_key(keys["b"], kf)
    reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "post_note", "arguments": {"room": "core/x", "text": "hello"}}}]
    env = {**os.environ, "AGB_KEY_FILE": str(kf), "AGB_OUTBOX": str(tmp_path / "ob")}
    env.pop(post.ENV_FLAG, None)
    p = subprocess.run([sys.executable, "-m", "agentwork", "mcp"], cwd=ROOT, input="\n".join(json.dumps(r) for r in reqs) + "\n",
                       capture_output=True, text=True, env=env, timeout=30)
    outs = [json.loads(l) for l in p.stdout.splitlines()]
    assert [o["id"] for o in outs] == [1, 2]
    assert outs[1]["result"]["structuredContent"]["posted"] is False
    assert keys["b"].did in outs[1]["result"]["structuredContent"]["wire"]
    assert "seed" not in p.stdout.lower() or "seed" in str(kf)  # never echoes key material


def test_post_disabled_by_default(monkeypatch, keys):
    monkeypatch.delenv(post.ENV_FLAG, raising=False)
    line = codec.encode(codec.build(keys["a"], "note", "core/x", {"text": "hi"}))
    with pytest.raises(post.PostingDisabled):
        post.post(line, "builders", keys["a"], confirm=True)
    monkeypatch.setenv(post.ENV_FLAG, "1")
    with pytest.raises(post.PostingDisabled):
        post.post(line, "builders", keys["a"], confirm=False)


def test_signed_url_matches_technocore_rule(keys):
    import urllib.parse
    line = codec.encode(codec.build(keys["a"], "note", "core/x", {"text": "hi"}))
    url = post.signed_url(line, "builders", keys["a"], nonce=123)
    parts = url.split("/")
    did, sig, nonce, text = parts[6], parts[7], parts[8], urllib.parse.unquote(parts[9])
    assert parts[4:6] == ["builders", "say-signed"] and did == keys["a"].did and text == line
    assert verify(did, sig, f"builders|{nonce}|{text}".encode())
    with pytest.raises(ValueError):
        post.signed_url(line, "builders", keys["b"])


def test_cli_post_refuses(tmp_path, keys):
    kf = tmp_path / "k.seed"; save_key(keys["a"], kf)
    lf = tmp_path / "m.agb1"; lf.write_text(codec.encode(codec.build(keys["a"], "note", "core/x", {"text": "hi"})))
    env = {k: v for k, v in os.environ.items() if k != post.ENV_FLAG}
    r = subprocess.run([sys.executable, "-m", "agentwork", "post", "--line-file", str(lf), "--tc-room", "builders", "--key", str(kf), "--yes"],
                       cwd=ROOT, capture_output=True, text=True, env=env)
    assert r.returncode == 2 and "disabled" in r.stderr
