// node ts/test.mjs — checks the TS codec against vectors/agb1-v1.json (no deps).
import { readFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { canonical, computeCid, decode, encode, build, keyFromSeed, generateKey, AgbError, handleSkeleton, reservedReason, guildReputation, loadReserved } from "./agb1.mjs";

const V = JSON.parse(readFileSync(new URL("../vectors/agb1-v1.json", import.meta.url)));
let pass = 0, failN = 0;
const ok = (cond, msg) => { if (cond) pass++; else { failN++; console.error("FAIL", msg); } };
const seed = (label) => createHash("sha256").update("agentwork public test key: " + label, "utf8").digest();

for (const v of V.valid) {
  const key = keyFromSeed(seed(v.key_label));
  ok(key.did === v.did, `${v.name}: did`);
  ok(canonical(v.core) === v.canonical_core, `${v.name}: canonical`);
  ok(computeCid(v.core) === v.cid, `${v.name}: cid`);
  ok(key.sign("agb1-sig|" + v.cid) === v.sig, `${v.name}: deterministic sig`);
  const env = decode(v.wire);
  ok(encode(env) === v.wire, `${v.name}: round trip`);
  const rebuilt = build(key, v.core.t, v.core.room, v.core.b, { ts: v.core.ts, n: v.core.n, ref: v.core.ref, prev: v.core.prev, k: v.core.k, lang: v.core.lang, att: v.core.att });
  ok(encode(rebuilt) === v.wire, `${v.name}: build matches python`);
}
for (const v of V.invalid) {
  let threw = false;
  try { decode(v.line); } catch (e) { threw = e instanceof AgbError; }
  ok(threw, `${v.name}: must be rejected`);
}
// receipt-correction scenarios: every line must decode and round-trip in TS too
const SUP = JSON.parse(readFileSync(new URL("../vectors/supersede-v1.json", import.meta.url)));
for (const sc of SUP.scenarios) {
  for (const line of sc.lines) {
    let good = false;
    try { good = encode(decode(line)) === line; } catch (e) { good = false; }
    ok(good, `supersede ${sc.name}: line decodes`);
  }
}
const k = generateKey();
const e = build(k, "note", "core/builders", { text: "fresh key round trip ✓" });
ok(decode(encode(e)).cid === e.cid, "fresh key round trip");
// social layer vectors (SPEC §10)
const S = JSON.parse(readFileSync(new URL("../vectors/social-v1.json", import.meta.url)));
for (const v of S.valid) {
  const key = keyFromSeed(seed(v.key_label));
  ok(key.did === v.did, `social ${v.name}: did`);
  ok(canonical(v.core) === v.canonical_core && computeCid(v.core) === v.cid, `social ${v.name}: canonical+cid`);
  ok(key.sign("agb1-sig|" + v.cid) === v.sig, `social ${v.name}: deterministic sig`);
  ok(encode(decode(v.wire)) === v.wire, `social ${v.name}: round trip`);
}
for (const st of S.scenario.steps) { let good = true; try { decode(st.wire); } catch { good = false; } ok(good, `scenario ${st.name}: decodes`); }
for (const v of S.invalid) { let threw = false; try { decode(v.line); } catch (e) { threw = e instanceof AgbError; } ok(threw, `social ${v.name}: must be rejected`); }
for (const [n, sk] of S.skeletons) ok(handleSkeleton(n) === sk, `skeleton ${n}`);
for (const [n, r] of S.reserved) ok(reservedReason(n) === r, `reserved ${n}: ${reservedReason(n)} != ${r}`);
for (const [sc, want] of S.guild_rep) ok(Math.abs(guildReputation(sc, S.guild_rep_cap) - want) < 1e-6, `guild rep ${JSON.stringify(sc)}`);
// SPEC §1 framing: ASCII SP/HT/LF/CR padding is stripped; the vectors' pad-* cases cover everything else
for (const pad of [" ", "\t", "\r\n", " \t\r\n "]) {
  let good = false;
  try { good = decode(pad + V.valid[0].wire + pad).cid === V.valid[0].cid; } catch { good = false; }
  ok(good, `ascii padding ${JSON.stringify(pad)}: decodes`);
}
// SPEC §1 max line 4,096 chars: build refuses an envelope whose wire form decode would reject (python build parity)
{
  const key = keyFromSeed(seed("alice"));
  const mk = (text) => build(key, "note", "core/builders", { text }, { ts: 1767225600000, n: "00112233445566aa" });
  const textFor = (len) => { const base = encode(mk("a")).length - 1, t = len - base, x = Math.floor(t / 6) - 1; return "\u00e9".repeat(x) + "a".repeat(t - 6 * x); };
  let edge = null;
  try { edge = encode(mk(textFor(4096))); } catch { edge = null; }
  ok(edge !== null && edge.length === 4096 && decode(edge).b.text === textFor(4096), "max wire: 4096-char line builds and decodes");
  let threw = null;
  try { mk(textFor(4097)); } catch (e) { threw = e; }
  ok(threw instanceof AgbError && /wire form exceeds 4096 chars/.test(threw.message), "max wire: 4097-char wire form refused by build");
  let big = null;
  try { mk("\u{1f680}".repeat(1000)); } catch (e) { big = e; }
  ok(big instanceof AgbError, "max wire: 1000 x U+1F680 note (12,000-char wire) refused by build");
}
// SPEC §2 unknown fields: names inherited from Object.prototype are unknown too (python parity); build must not sign them
{
  const key = keyFromSeed(seed("alice"));
  for (const name of ["constructor", "toString", "valueOf", "hasOwnProperty"]) {
    let threw = null;
    try { build(key, "note", "core/builders", { text: "hi", [name]: "x" }, { ts: 1767225600000, n: "00112233445566bb" }); } catch (e) { threw = e; }
    ok(threw instanceof AgbError && threw.message === `$.b: unknown field '${name}'`, `build refuses b.${name}: ${threw && threw.message}`);
  }
}
// SPEC §10.3 reserved list: an unknown [section] is refused like python reserved.parse, instead of being loaded
// and never applied (a misspelled [slurs] silently protected nothing) or, for [constructor] / [__proto__],
// crashing with a TypeError; the real list still loads afterwards
for (const sec of ["nope", "slurs", "constructor", "__proto__", "hasownproperty"]) {
  let threw = null;
  try { loadReserved(`[${sec}]\nfoo\n`); } catch (e) { threw = e; }
  ok(threw instanceof AgbError && threw.message === `unknown section [${sec}]`, `reserved list refuses [${sec}]: ${threw && threw.message}`);
}
loadReserved();
ok(reservedReason("jesus") !== null && reservedReason("palmer") === null, "reserved list reloads after a refused custom list");
console.log(`ts vectors: ${pass} passed, ${failN} failed`);
process.exit(failN ? 1 : 0);
