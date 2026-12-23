#!/usr/bin/env node
// =============================================================
// pine-sanity-check.mjs
// =============================================================
// A lightweight offline sanity check for Pine Script v5/v6 files.
// It does NOT compile Pine. It catches the mistakes that are easy to
// introduce when patching a strategy by hand and that TradingView
// would only surface after a paste-and-save round trip:
//
//   1. missing/incorrect //@version tag
//   2. unbalanced (), [] or "" on a line
//   3. identifiers used before they are declared
//   4. a `:=` reassignment with no prior declaration (needs var/varip
//      or an earlier `=`)
//   5. duplicate top-level declarations of the same identifier
//   6. tab characters (Pine requires spaces for block indentation)
//   7. inconsistent indentation inside an if/for block
//   8. trailing whitespace (harmless, reported as info)
//
// Usage
//   node analysis/qa/pine-sanity-check.mjs <file.pine> [...] [--json]
//
// Exit codes
//   0  no errors (info-level notes may still be printed)
//   1  at least one error
//   2  bad invocation / unreadable input
// =============================================================

import fs from 'fs';

// Pine built-ins and namespaces we must not treat as undeclared.
const NAMESPACES = new Set([
  'ta', 'math', 'str', 'array', 'matrix', 'map', 'color', 'label', 'line', 'box',
  'table', 'plot', 'strategy', 'request', 'input', 'timeframe', 'syminfo',
  'session', 'barstate', 'dayofweek', 'time', 'chart', 'currency', 'display',
  'extend', 'format', 'hline', 'location', 'order', 'position', 'scale', 'shape',
  'size', 'text', 'xloc', 'yloc', 'alert', 'adjustment', 'barmerge', 'earnings',
  'dividends', 'splits', 'font', 'library', 'runtime', 'ticker', 'polyline',
]);

const KEYWORDS = new Set([
  'if', 'else', 'for', 'to', 'by', 'while', 'switch', 'var', 'varip', 'and',
  'or', 'not', 'true', 'false', 'na', 'int', 'float', 'bool', 'string', 'color',
  'line', 'label', 'box', 'table', 'array', 'matrix', 'map', 'series', 'simple',
  'const', 'input', 'export', 'import', 'as', 'type', 'method', 'enum',
  'continue', 'break', 'return', 'switch',
]);

// Bare built-in variables (no namespace prefix).
const BUILTIN_VARS = new Set([
  'open', 'high', 'low', 'close', 'volume', 'hl2', 'hlc3', 'ohlc4', 'hlcc4',
  'time', 'time_close', 'bar_index', 'last_bar_index', 'last_bar_time',
  'timenow', 'year', 'month', 'weekofyear', 'dayofmonth', 'dayofweek', 'hour',
  'minute', 'second', 'na', 'nz', 'fixnan', 'timestamp', 'max_bars_back',
]);

function stripStringsAndComments(line) {
  let out = '';
  let inStr = false, q = '';
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (inStr) {
      if (c === '\\') { i++; continue; }
      if (c === q) inStr = false;
      continue;
    }
    if (c === '"' || c === "'") { inStr = true; q = c; out += ' '; continue; }
    if (c === '/' && line[i + 1] === '/') break;
    out += c;
  }
  return out;
}

// Pine allows a single expression to span lines inside brackets, e.g. a
// multi-line strategy(...) or label.new(...) call. So bracket depth is tracked
// across the whole file: an error is only a depth that goes negative on some
// line, or a depth that has not returned to zero at end of file.
function bracketScan(lines) {
  const errors = [];
  let p = 0, b = 0;
  lines.forEach((raw, i) => {
    const s = stripStringsAndComments(raw);
    for (const c of s) {
      if (c === '(') p++; else if (c === ')') p--;
      else if (c === '[') b++; else if (c === ']') b--;
      if (p < 0) { errors.push({ line: i + 1, msg: 'closing ) with no matching (' }); p = 0; }
      if (b < 0) { errors.push({ line: i + 1, msg: 'closing ] with no matching [' }); b = 0; }
    }
  });
  if (p !== 0) errors.push({ line: lines.length, msg: `${p} unclosed ( at end of file` });
  if (b !== 0) errors.push({ line: lines.length, msg: `${b} unclosed [ at end of file` });
  return errors;
}

/** True when this line ends inside an open bracket (continuation follows). */
function depthAfter(lines, idx) {
  let p = 0, b = 0;
  for (let i = 0; i <= idx; i++) {
    const s = stripStringsAndComments(lines[i]);
    for (const c of s) {
      if (c === '(') p++; else if (c === ')') p--;
      else if (c === '[') b++; else if (c === ']') b--;
    }
  }
  return p + b;
}

function quotesBalanced(line) {
  // count unescaped double quotes outside of a comment
  let n = 0, i = 0;
  for (; i < line.length; i++) {
    if (line[i] === '/' && line[i + 1] === '/' && n % 2 === 0) break;
    if (line[i] === '\\') { i++; continue; }
    if (line[i] === '"') n++;
  }
  return n % 2 === 0;
}

export function checkPine(text, name = '<input>') {
  const lines = text.split('\n');
  const errors = [], info = [];

  // 1. version tag
  const vLine = lines.findIndex(l => /^\s*\/\/@version\s*=\s*\d+/.test(l));
  if (vLine === -1) errors.push({ line: 1, msg: 'no //@version tag found' });
  else {
    const v = Number(lines[vLine].match(/=\s*(\d+)/)[1]);
    if (v < 5) errors.push({ line: vLine + 1, msg: `//@version=${v}; this checker targets v5/v6` });
    if (vLine !== 0) info.push({ line: vLine + 1, msg: '//@version is not the first line' });
  }

  // declarations: `name =`, `name :=`, `var [type] name =`, and function params
  const declaredAt = new Map();   // identifier -> first declaration line (1-based)
  const assignedAt = new Map();   // identifier -> first `:=` line
  const dupes = [];

  const declRe = /^(\s*)(?:(var|varip)\s+)?(?:(?:int|float|bool|string|color|line|label|box|table|array<[^>]*>|matrix<[^>]*>|map<[^>]*>)\s+)?([A-Za-z_]\w*)\s*=(?!=)/;
  const reassignRe = /^\s*([A-Za-z_]\w*)\s*:=/;

  // depthBefore[i] > 0 means line i continues an expression opened earlier, so
  // `name=value` on it is a named argument, not a declaration.
  const depthBefore = [];
  {
    let d = 0;
    lines.forEach((raw, i) => {
      depthBefore[i] = d;
      for (const c of stripStringsAndComments(raw)) {
        if (c === '(' || c === '[') d++;
        else if (c === ')' || c === ']') d = Math.max(0, d - 1);
      }
    });
  }

  errors.push(...bracketScan(lines));

  lines.forEach((raw, i) => {
    const ln = i + 1;
    const code = stripStringsAndComments(raw);
    if (!code.trim()) return;

    if (!quotesBalanced(raw)) errors.push({ line: ln, msg: 'unbalanced double quote on this line' });
    if (/\t/.test(raw)) errors.push({ line: ln, msg: 'tab character; Pine wants spaces' });
    if (/[ \t]+$/.test(raw)) info.push({ line: ln, msg: 'trailing whitespace' });

    const d = depthBefore[i] === 0 ? code.match(declRe) : null;
    if (d) {
      const id = d[3];
      if (!KEYWORDS.has(id)) {
        if (declaredAt.has(id) && d[1].length === 0) dupes.push({ id, line: ln, first: declaredAt.get(id) });
        if (!declaredAt.has(id)) declaredAt.set(id, ln);
      }
    }
    const r = code.match(reassignRe);
    if (r && !assignedAt.has(r[1])) assignedAt.set(r[1], ln);
  });

  for (const d of dupes)
    info.push({ line: d.line, msg: `'${d.id}' re-declared at top level (first at line ${d.first})` });

  // 4. `:=` with no declaration
  for (const [id, ln] of assignedAt)
    if (!declaredAt.has(id))
      errors.push({ line: ln, msg: `'${id}' reassigned with := but never declared (needs var/varip or an earlier =)` });
    else if (declaredAt.get(id) > ln)
      errors.push({ line: ln, msg: `'${id}' reassigned at line ${ln} but declared later at line ${declaredAt.get(id)}` });

  // 3. use before declaration
  const identRe = /\b([A-Za-z_]\w*)\b/g;
  lines.forEach((raw, i) => {
    const ln = i + 1;
    const code = stripStringsAndComments(raw);
    if (!code.trim()) return;
    // ignore the declaration target itself on this line
    const d = depthBefore[i] === 0 ? code.match(declRe) : null;
    const target = d ? d[3] : null;
    let m;
    identRe.lastIndex = 0;
    while ((m = identRe.exec(code))) {
      const id = m[1];
      if (id === target) continue;
      if (KEYWORDS.has(id) || NAMESPACES.has(id) || BUILTIN_VARS.has(id)) continue;
      // skip namespaced member access (preceded by a dot) and named args (followed by =)
      const before = code.slice(0, m.index);
      if (/\.\s*$/.test(before)) continue;
      const after = code.slice(m.index + id.length);
      if (/^\s*=(?!=)/.test(after) && /[(,]\s*$/.test(before)) continue;  // named argument
      if (!declaredAt.has(id)) continue;                                   // unknown: assume built-in
      if (declaredAt.get(id) > ln)
        errors.push({ line: ln, msg: `'${id}' used at line ${ln} but declared later at line ${declaredAt.get(id)}` });
    }
  });

  // 7. indentation consistency inside blocks
  lines.forEach((raw, i) => {
    if (!/^\s*(if|else|for|while)\b/.test(stripStringsAndComments(raw))) return;
    const base = raw.match(/^(\s*)/)[1].length;
    for (let j = i + 1; j < lines.length; j++) {
      const nxt = lines[j];
      if (!nxt.trim() || /^\s*\/\//.test(nxt)) continue;
      const ind = nxt.match(/^(\s*)/)[1].length;
      if (ind <= base) break;
      if ((ind - base) % 4 !== 0 && (ind - base) % 2 !== 0)
        info.push({ line: j + 1, msg: `block indent ${ind - base} from line ${i + 1}; Pine conventionally uses 4` });
      break;
    }
  });

  errors.sort((a, b) => a.line - b.line);
  info.sort((a, b) => a.line - b.line);
  return { file: name, lines: lines.length, errors, info };
}

function isMain() {
  return process.argv[1] && import.meta.url === new URL(`file://${process.argv[1]}`).href;
}

if (isMain()) {
  const args = process.argv.slice(2);
  const files = args.filter(a => !a.startsWith('--'));
  const asJson = args.includes('--json');
  if (!files.length) {
    console.error('usage: node pine-sanity-check.mjs <file.pine> [...] [--json]');
    process.exit(2);
  }
  const results = [];
  let errs = 0;
  for (const f of files) {
    let t;
    try { t = fs.readFileSync(f, 'utf8'); }
    catch (e) { console.error(`cannot read ${f}: ${e.message}`); process.exit(2); }
    const r = checkPine(t, f);
    results.push(r);
    errs += r.errors.length;
    if (!asJson) {
      const tag = r.errors.length ? `${r.errors.length} ERROR(S)` : 'OK';
      console.log(`${f}: ${r.lines} lines, ${tag}${r.info.length ? `, ${r.info.length} note(s)` : ''}`);
      for (const e of r.errors) console.log(`  ERROR line ${e.line}: ${e.msg}`);
      for (const n of r.info) console.log(`  note  line ${n.line}: ${n.msg}`);
    }
  }
  if (asJson) console.log(JSON.stringify({ results }, null, 1));
  process.exit(errs ? 1 : 0);
}
