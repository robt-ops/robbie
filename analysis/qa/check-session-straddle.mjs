#!/usr/bin/env node
// =============================================================
// check-session-straddle.mjs
// =============================================================
// Detects 3-bar patterns whose lookback crosses a session boundary.
//
// The bug
//   The THOR 3-bar pattern reads bar1 = [i-2], bar2 = [i-1], bar3 = [i].
//   Nothing in the original condition requires all three to belong to the
//   same trading session. On an early in-session bar the lookback reaches
//   into the PREVIOUS trading day, so "bar2 makes a higher high than bar1"
//   and "bar3 closes below bar2's low" describe an overnight gap rather
//   than an intraday reversal.
//
//   Confirmed on real data: AMD 2026-12-08T14:35Z, a cross-source
//   confirmed forward short event on both feeds, has
//     bar1 = 2026-12-07T20:55Z  (the previous session's closing-auction bar)
//     bar2 = 2026-12-08T14:30Z  (this session's opening bar)
//     bar3 = 2026-12-08T14:35Z
//   a span of 17.7 hours, most of it a closed market. bar1 being the
//   auction bar makes it worse: that bar's range is dominated by the
//   closing cross, not by continuous trading.
//
// The fix (applied in v1/v2/v3 as "Require 3-Bar Pattern Within Session")
//   Pine: patternInSession = ta.barssince(session.isfirstbar_regular) >= 2
//   The session window starts at 0835 CT while the regular session starts
//   0830 CT, so the first in-window bar is the regular session's 2nd bar
//   (barssince == 1) and is correctly rejected; the earliest admissible
//   signal becomes 0840 CT.
//
// Usage
//   node analysis/qa/check-session-straddle.mjs [dataDir]
//     dataDir defaults to data/extended-2026-12-21
//
// Exit codes
//   0  no straddling patterns found
//   1  at least one found (listed)
//   2  bad invocation / unreadable input
// =============================================================

import fs from 'fs';
import path from 'path';

const dataDir = process.argv[2] ?? 'data/extended-2026-12-21';
const STAMP = path.basename(dataDir).replace('extended-', '');
const SYMBOLS = ['AMD', 'MU'];
const SOURCES = ['webull', 'robinhood'];

function load(sym, src) {
  const f = path.join(dataDir, `${sym}-m5-${src}-extended-${STAMP}.json`);
  return JSON.parse(fs.readFileSync(f, 'utf8')).bars
    .map(b => ({ t: Date.parse(b.t), iso: b.t, o: b.o, h: b.h, l: b.l, c: b.c, v: b.v }));
}

const emaOf = (a, n) => { const k = 2 / (n + 1); let p = null; return a.map(v => p = (p === null ? v : v * k + p * (1 - k))); };
const smaOf = (a, n) => a.map((_, i) => i < n - 1 ? null : a.slice(i - n + 1, i + 1).reduce((x, y) => x + y, 0) / n);
const wild = (a, n) => { let p = null; return a.map(v => p = (p === null ? v : (p * (n - 1) + v) / n)); };
function atrOf(b, n) {
  const tr = b.map((x, i) => i === 0 ? x.h - x.l : Math.max(x.h - x.l, Math.abs(x.h - b[i - 1].c), Math.abs(x.l - b[i - 1].c)));
  return wild(tr, n);
}
function sessVwap(b) {
  let d0 = null, pv = 0, vv = 0;
  return b.map(x => { const d = x.iso.slice(0, 10); if (d !== d0) { d0 = d; pv = 0; vv = 0; } const h3 = (x.h + x.l + x.c) / 3; pv += h3 * x.v; vv += x.v; return vv ? pv / vv : h3; });
}
function htf15(b, n) {
  const bk = [], ix = []; let cur = null;
  for (let i = 0; i < b.length; i++) {
    const m = new Date(b[i].t).getUTCMinutes();
    const k = b[i].iso.slice(0, 13) + ':' + (Math.floor(m / 15) * 15);
    if (!cur || cur.key !== k) { cur = { key: k, c: b[i].c }; bk.push(cur); } else cur.c = b[i].c;
    ix[i] = bk.length - 1;
  }
  const cl = bk.map(x => x.c), e = emaOf(cl, n);
  return b.map((_, i) => { const j = ix[i] - 1; return j < 0 ? { c: null, e: null } : { c: cl[j], e: e[j] }; });
}
const hhmm = s => +s.slice(11, 13) * 100 + +s.slice(14, 16);
const IN_W = t => t >= 1435 && t < 2055;
const P = { volMult: 1.25, minBody: 0.50, riskATR: 1.25, tgtATR: 2.00, beATR: 1.00, maxBars: 12 };
const FR = { comm: 0.0001, slip: 0.02 };

/** Index of the first bar of each bar's calendar session. */
function barsIntoSession(bars) {
  const out = []; let day = null, n = 0;
  for (const b of bars) {
    const d = b.iso.slice(0, 10);
    if (d !== day) { day = d; n = 0; } else n++;
    out.push(n);
  }
  return out;
}

/** Full run with position management; guard=true applies the within-session rule. */
export function run(bars, guard) {
  const E = emaOf(bars.map(b => b.c), 50), A = atrOf(bars, 14), V = sessVwap(bars),
    B = smaOf(bars.map(b => b.v), 20), H = htf15(bars, 50), BIS = barsIntoSession(bars);
  const inW = bars.map(b => IN_W(hhmm(b.iso)));
  const dayEnd = bars.map((b, i) => i === bars.length - 1 || bars[i + 1].iso.slice(0, 10) !== b.iso.slice(0, 10));
  const leftW = bars.map((_, i) => !inW[i] && (i > 0 ? inW[i - 1] : false));
  const sessEnd = i => leftW[i] || (inW[i] && dayEnd[i]);

  const sigs = [], trades = []; let pos = null;
  for (let i = 2; i < bars.length; i++) {
    const b = bars[i], t = hhmm(b.iso);
    if (pos) {
      const held = i - pos.i;
      if (i > pos.i && !pos.be && b.l <= pos.entry - pos.atr * P.beATR) pos.be = true;
      const stop = pos.be ? pos.entry : pos.entry + pos.atr * P.riskATR, tgt = pos.entry - pos.atr * P.tgtATR;
      let x = null, why = null;
      if (b.h >= stop) { x = stop; why = 'stop'; }
      else if (b.l <= tgt) { x = tgt; why = 'target'; }
      else if (held >= P.maxBars) { x = b.c; why = 'time'; }
      else if (sessEnd(i)) { x = b.c; why = 'sessionClose'; }
      if (x !== null) {
        const eIn = pos.entry - FR.slip, eOut = x + FR.slip;
        trades.push({ entry: pos.iso, exit: b.iso, why, held, pnl: (eIn - eOut) - (eIn + eOut) * FR.comm });
        pos = null;
      }
    }
    if (!pos && B[i] != null && H[i].e != null && i >= 50) {
      const rng = b.h - b.l, body = rng > 1e-8 ? Math.abs(b.c - b.o) / rng : 0;
      const ok = bars[i - 2].c > bars[i - 2].o && bars[i - 1].h > bars[i - 2].h
        && b.c < b.o && b.c < bars[i - 1].l && body >= P.minBody && b.c < E[i]
        && b.v > B[i] * P.volMult && IN_W(t) && H[i].c < H[i].e && b.c < V[i]
        && (!guard || BIS[i] >= 2);
      if (ok) {
        const d2 = b.iso.slice(0, 10);
        sigs.push({
          iso: b.iso, px: b.c, bar1: bars[i - 2].iso, bar2: bars[i - 1].iso,
          straddles: bars[i - 2].iso.slice(0, 10) !== d2 || bars[i - 1].iso.slice(0, 10) !== d2,
          spanHours: (b.t - bars[i - 2].t) / 3600000,
        });
        pos = { i, iso: b.iso, entry: b.c, atr: A[i], be: false };
      }
    }
  }
  return { sigs, trades };
}
const stat = tr => {
  const w = tr.filter(t => t.pnl > 0), l = tr.filter(t => t.pnl <= 0);
  const gp = w.reduce((s, t) => s + t.pnl, 0), gl = Math.abs(l.reduce((s, t) => s + t.pnl, 0));
  return { n: tr.length, w: w.length, pf: gl > 0 ? gp / gl : (gp > 0 ? Infinity : 0), net: gp - gl };
};
const pf = v => v === Infinity ? 'inf' : v.toFixed(3);

function isMain() {
  return process.argv[1] && import.meta.url === new URL(`file://${process.argv[1]}`).href;
}

if (isMain()) {
  let found = 0;
  console.log('===== SESSION-STRADDLING 3-BAR PATTERNS =====\n');
  for (const src of SOURCES) {
    for (const sym of SYMBOLS) {
      let bars;
      try { bars = load(sym, src); }
      catch (e) { console.error(`cannot read ${sym}/${src}: ${e.message}`); process.exit(2); }
      const off = run(bars, false), on = run(bars, true);
      const strad = off.sigs.filter(s => s.straddles);
      found += strad.length;
      const a = stat(off.trades), c = stat(on.trades);
      console.log(`  ${src.padEnd(10)}${sym.padEnd(4)}  guard OFF: ${off.sigs.length} signals, ${a.n} trades, PF ${pf(a.pf)}, net $${a.net.toFixed(2)}`);
      console.log(`  ${''.padEnd(14)}  guard ON : ${on.sigs.length} signals, ${c.n} trades, PF ${pf(c.pf)}, net $${c.net.toFixed(2)}`);
      for (const s of strad)
        console.log(`      STRADDLE ${s.iso.slice(0, 16)} @ $${s.px.toFixed(2)}  bar1 ${s.bar1.slice(0, 16)}  bar2 ${s.bar2.slice(0, 16)}  span ${s.spanHours.toFixed(1)}h`);
    }
  }
  console.log(`\n  total straddling signals: ${found}`);
  process.exit(found > 0 ? 1 : 0);
}
