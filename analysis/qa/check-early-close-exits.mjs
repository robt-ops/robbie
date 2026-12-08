#!/usr/bin/env node
// =============================================================
// check-early-close-exits.mjs
// =============================================================
// Purpose
//   Flag sessions that end earlier than the normal RTH close, and
//   warn when a strategy's session-exit rule is pinned to a fixed
//   clock time, because on those days the rule never fires.
//
// The bug this guards against
//   v1.pine ends the day with:
//
//     sessionEnd = useSession
//       and na(time(timeframe.period, sessionRTH, "America/Chicago"))
//       and not na(time(timeframe.period, sessionRTH, "America/Chicago")[1])
//
//   On a normal RTH day the first out-of-session 5m bar is 20:55Z, so
//   the position is flattened at the close. On a US early close (the
//   day after Thanksgiving, Christmas Eve, 3 July) the session simply
//   runs out of bars: 2026-11-27 ended at 17:55Z. The next bar is the
//   NEXT session's open, so sessionEnd fires there instead and the
//   position is carried across the shutdown.
//
//   Confirmed on real data, 2026-11-27 AMD (Webull 5m), forced entry
//   on the 17:55Z bar:
//     fixed 20:55Z rule -> exit 2026-11-30T14:30Z via stop, held 69h
//     last-bar-of-day   -> exit 2026-11-27T17:55Z via sessionClose
//     difference: $3.74 per share, entirely gap risk over a closed market
//
// The fix
//   Trigger the session exit on the last bar of the session rather
//   than on a fixed clock time. In Pine:
//
//     isLastBarOfSession = session.islastbar        // or
//     isLastBarOfSession = na(time(timeframe.period, sessionRTH,
//                              "America/Chicago")[-1])   // needs lookahead care
//
//   The portable version is to flatten when the NEXT bar belongs to a
//   different calendar day, which is what lastBarOfDay() does here.
//
// Caveat
//   An IN-PROGRESS session also looks like an early close, because its
//   final bar is simply the latest one pulled so far. This gate cannot
//   tell the two apart from bar data alone. Keep in-progress sessions in
//   their own file (the *-partial.json convention, with
//   integrity.in_progress true) and do not read a flag on such a file as
//   an early close.
//
// Usage
//   node analysis/qa/check-early-close-exits.mjs <bars.json> [...] [--close 20:55] [--json]
//
// Exit codes
//   0  every session ends at the normal close
//   1  at least one early close found (listed)
//   2  bad invocation / unreadable input
// =============================================================

import fs from 'fs';

export const NORMAL_LAST_BAR = '20:55';   // last 5m RTH bar, UTC

/** True for each bar that is the final bar of its calendar day. */
export function lastBarOfDay(bars) {
  return bars.map((b, i) =>
    i === bars.length - 1 || bars[i + 1].t.slice(0, 10) !== b.t.slice(0, 10));
}

/**
 * @param {Array<{t:string}>} bars  thor.bars.v1 bars, ISO-8601 UTC `t`
 * @param {string} normalLastBar    HH:MM of the normal final bar
 */
export function findEarlyCloses(bars, normalLastBar = NORMAL_LAST_BAR) {
  const days = new Map();
  for (const b of bars) {
    const d = b.t.slice(0, 10);
    if (!days.has(d)) days.set(d, []);
    days.get(d).push(b);
  }
  const sessions = [...days.keys()].sort().map(d => {
    const arr = days.get(d);
    const last = arr[arr.length - 1].t.slice(11, 16);
    return {
      date: d,
      bars: arr.length,
      first: arr[0].t.slice(11, 16),
      last,
      early_close: last !== normalLastBar,
    };
  });
  return { sessions, early: sessions.filter(s => s.early_close) };
}

function isMain() {
  return process.argv[1] && import.meta.url === new URL(`file://${process.argv[1]}`).href;
}

if (isMain()) {
  const args = process.argv.slice(2);
  const files = args.filter(a => !a.startsWith('--'));
  const asJson = args.includes('--json');
  const ci = args.indexOf('--close');
  const normal = ci >= 0 && args[ci + 1] ? args[ci + 1] : NORMAL_LAST_BAR;

  if (!files.length) {
    console.error('usage: node check-early-close-exits.mjs <bars.json> [...] [--close 20:55] [--json]');
    process.exit(2);
  }

  let anyEarly = 0;
  const out = [];
  for (const f of files) {
    let d;
    try { d = JSON.parse(fs.readFileSync(f, 'utf8')); }
    catch (e) { console.error(`cannot read ${f}: ${e.message}`); process.exit(2); }
    const bars = d.bars ?? d;
    const { sessions, early } = findEarlyCloses(bars, normal);
    anyEarly += early.length;
    out.push({ file: f, symbol: d.symbol, source: d.source, sessions: sessions.length, early });

    if (!asJson) {
      console.log(`${d.symbol ?? f} (${d.source ?? '?'}): ${sessions.length} sessions, ${early.length} early close(s)`);
      for (const s of early) {
        console.log(`  EARLY CLOSE ${s.date}: ${s.bars} bars, ${s.first}->${s.last} (normal last bar ${normal})`);
        console.log('    A session exit pinned to ' + normal + ' will NOT fire on this day.');
        console.log('    Any position still open on the final bar is carried into the next session.');
      }
    }
  }
  if (asJson) console.log(JSON.stringify({ normal_last_bar: normal, results: out }, null, 1));
  process.exit(anyEarly > 0 ? 1 : 0);
}
