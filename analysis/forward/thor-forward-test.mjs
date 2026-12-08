#!/usr/bin/env node
// =============================================================
// thor-forward-test.mjs
// =============================================================
// Forward test of the THOR 3-bar reversal, v1.pine BASELINE, short-only,
// AMD + MU 5m, Webull and Robinhood feeds.
//
//   in-sample : entries 2026-11-10 .. 2026-11-30 (14 sessions; the window
//               reported in analysis/candidates/thor-forward-extension-2026-11-30.json)
//   forward   : entries from 2026-12-01 onward (data/forward-2026-12-07/)
//
// Parameters are FROZEN at the baseline (volMult 1.25, body 50%, strict bar 3,
// 1.25 ATR stop, 2.00 ATR target, BE at 1.00 ATR, 12-bar time stop,
// session 0835-1455 America/Chicago, post-2026-12-01 session-exit rule).
// Friction: 0.01% commission per side + $0.02 slippage per side, adverse.
// Indicators run over the concatenated history; trades are partitioned by
// entry date afterwards, so the forward window starts with warm indicators.
//
// The signal/exit logic is copied verbatim from analysis/qa/verify-session-exit-fix.mjs
// (rule 'new') so in-sample numbers reproduce the prior artifacts exactly.
//
// Usage:  node analysis/forward/thor-forward-test.mjs [--json]
// =============================================================
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { flagUnderfilled } from '../qa/flag-underfilled-bars.mjs';

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..') + '/';
const FILES = [
  ['data/extended-2026-11-30/', '-extended-2026-11-30.json'],
  ['data/forward-2026-12-07/', '-forward-2026-12-07.json'],
];
const FORWARD_FROM = '2026-12-01';

function load(sym, src) {
  const seen = new Map();
  for (const [dir, suf] of FILES) {
    const doc = JSON.parse(fs.readFileSync(REPO + dir + sym + '-m5-' + src + suf, 'utf8'));
    for (const b of doc.bars) {
      const iso = new Date(Date.parse(b.t)).toISOString();
      if (seen.has(iso)) throw new Error('duplicate bar ' + iso + ' in ' + sym + ' ' + src);
      seen.set(iso, { t: Date.parse(iso), iso, o: b.o, h: b.h, l: b.l, c: b.c, v: b.v });
    }
  }
  return [...seen.values()].sort((a, b) => a.t - b.t);
}

const emaOf=(a,n)=>{const k=2/(n+1);let p=null;return a.map(v=>p=(p===null?v:v*k+p*(1-k)));};
const wild=(a,n)=>{let p=null;return a.map(v=>p=(p===null?v:(p*(n-1)+v)/n));};
const smaOf=(a,n)=>a.map((_,i)=>i<n-1?null:a.slice(i-n+1,i+1).reduce((x,y)=>x+y,0)/n);
function atrOf(b,n){const tr=b.map((x,i)=>i===0?x.h-x.l:Math.max(x.h-x.l,Math.abs(x.h-b[i-1].c),Math.abs(x.l-b[i-1].c)));return wild(tr,n);}
function sessVwap(b){let d0=null,pv=0,vv=0;return b.map(x=>{const d=x.iso.slice(0,10);
  if(d!==d0){d0=d;pv=0;vv=0;}const h3=(x.h+x.l+x.c)/3;pv+=h3*x.v;vv+=x.v;return vv?pv/vv:h3;});}
function htf15(b,n){const bk=[],ix=[];let cur=null;
  for(let i=0;i<b.length;i++){const m=new Date(b[i].t).getUTCMinutes();
    const k=b[i].iso.slice(0,13)+':'+(Math.floor(m/15)*15);
    if(!cur||cur.key!==k){cur={key:k,c:b[i].c};bk.push(cur);}else cur.c=b[i].c; ix[i]=bk.length-1;}
  const cl=bk.map(x=>x.c),e=emaOf(cl,n);
  return b.map((_,i)=>{const j=ix[i]-1;return j<0?{c:null,e:null}:{c:cl[j],e:e[j]};});}
const hhmm=s=>+s.slice(11,13)*100 + +s.slice(14,16);
// 0835-1455 America/Chicago; CST (UTC-6) holds for the whole Nov 10 - Dec 7 window
const IN_WINDOW=t=>t>=1435&&t<2055;
const P={volMult:1.25,minBody:0.50,riskATR:1.25,tgtATR:2.00,beATR:1.00,maxBars:12};
const FR={comm:0.0001,slip:0.02};

function run(bars){
  const E=emaOf(bars.map(b=>b.c),50),A=atrOf(bars,14),V=sessVwap(bars),
        B=smaOf(bars.map(b=>b.v),20),H=htf15(bars,50);
  const inW=bars.map(b=>IN_WINDOW(hhmm(b.iso)));
  const dayEnd=bars.map((b,i)=>i===bars.length-1||bars[i+1].iso.slice(0,10)!==b.iso.slice(0,10));
  const leftW=bars.map((_,i)=>!inW[i] && (i>0?inW[i-1]:false));
  const sessEnd=i=> leftW[i] || (inW[i] && dayEnd[i]);
  const trades=[];let pos=null;
  for(let i=2;i<bars.length;i++){
    const b=bars[i],t=hhmm(b.iso);
    if(pos){
      const held=i-pos.i;
      if(i>pos.i&&!pos.be&&b.l<=pos.entry-pos.atr*P.beATR)pos.be=true;
      const stop=pos.be?pos.entry:pos.entry+pos.atr*P.riskATR, tgt=pos.entry-pos.atr*P.tgtATR;
      let x=null,why=null;
      if(b.h>=stop){x=stop;why='stop';}
      else if(b.l<=tgt){x=tgt;why='target';}
      else if(held>=P.maxBars){x=b.c;why='time';}
      else if(sessEnd(i)){x=b.c;why='sessionClose';}
      if(x!==null){const eIn=pos.entry-FR.slip,eOut=x+FR.slip;
        const pnl=(eIn-eOut)-(eIn+eOut)*FR.comm, risk=pos.atr*P.riskATR;
        trades.push({entry:pos.iso,exit:b.iso,why,held,entryPx:pos.entry,exitPx:+x.toFixed(4),
          pnl:+pnl.toFixed(4),R:+(pnl/risk).toFixed(3),barsIdx:[pos.i,i]}); pos=null;}
    }
    if(!pos&&B[i]!=null&&H[i].e!=null&&i>=50){
      const rng=b.h-b.l, body=rng>1e-8?Math.abs(b.c-b.o)/rng:0;
      if(bars[i-2].c>bars[i-2].o&&bars[i-1].h>bars[i-2].h&&b.c<b.o&&b.c<bars[i-1].l
        &&body>=P.minBody&&b.c<E[i]&&b.v>B[i]*P.volMult&&IN_WINDOW(t)&&H[i].c<H[i].e&&b.c<V[i]){
        pos={i,iso:b.iso,entry:b.c,atr:A[i],be:false};}
    }
  }
  return {trades,openAtEnd:pos?pos.iso:null};
}

// Filter attrition in a date window: cumulative survivors through the v1 short chain.
function attrition(bars, from){
  const E=emaOf(bars.map(b=>b.c),50),B=smaOf(bars.map(b=>b.v),20),H=htf15(bars,50),V=sessVwap(bars);
  const names=['eligible','bar1 bull','bar2 higher high','bar3 bear','bar3 strict','body>=50%','close<EMA50','vol>1.25xSMA20','in session','HTF 15m bearish','close<VWAP'];
  const cnt=names.map(()=>0), nearMiss=[];
  for(let i=50;i<bars.length;i++){
    const b=bars[i]; if(b.iso<from||B[i]==null||H[i].e==null) continue;
    const rng=b.h-b.l, body=rng>1e-8?Math.abs(b.c-b.o)/rng:0;
    const tests=[true,bars[i-2].c>bars[i-2].o,bars[i-1].h>bars[i-2].h,b.c<b.o,b.c<bars[i-1].l,body>=P.minBody,b.c<E[i],
      b.v>B[i]*P.volMult,IN_WINDOW(hhmm(b.iso)),H[i].c<H[i].e,b.c<V[i]];
    for(let k=0;k<tests.length;k++){ if(!tests[k]) break; cnt[k]++; }
    if(tests.every((x,k)=>k===7||x)&&!tests[7]) nearMiss.push({t:b.iso,vol_ratio:+(b.v/B[i]).toFixed(2)});
  }
  return {stages:Object.fromEntries(names.map((n,k)=>[n,cnt[k]])),fail_only_volume_gate:nearMiss};
}

function stats(tr){
  const n=tr.length, wins=tr.filter(t=>t.pnl>0), losses=tr.filter(t=>t.pnl<=0);
  const gw=wins.reduce((s,t)=>s+t.pnl,0), gl=-losses.reduce((s,t)=>s+t.pnl,0);
  const sorted=[...tr].sort((a,b)=>a.exit<b.exit?-1:1);
  let eq=0,pk=0,dd=0,eqR=0,pkR=0,ddR=0;
  for(const t of sorted){eq+=t.pnl;pk=Math.max(pk,eq);dd=Math.max(dd,pk-eq);
    eqR+=t.R;pkR=Math.max(pkR,eqR);ddR=Math.max(ddR,pkR-eqR);}
  const r4=x=>+x.toFixed(4);
  return {trades:n,wins:wins.length,win_rate:n?r4(wins.length/n):null,
    net_usd_per_share:r4(eq),expectancy_usd_per_share:n?r4(eq/n):null,
    net_R:r4(eqR),expectancy_R:n?r4(eqR/n):null,
    profit_factor:gl>0?r4(gw/gl):(gw>0?'inf':null),
    max_drawdown_usd_per_share:r4(dd),max_drawdown_R:r4(ddR)};
}

const out={combos:{},pooled:{}};
const pool={in:[],fwd:[]};
const bars={};
for(const src of ['webull','robinhood']) for(const sym of ['AMD','MU']) bars[src+'_'+sym]=load(sym,src);
for(const sym of ['AMD','MU']){
  // cross-source under-fill gate on the forward window (Robinhood vs Webull)
  const f=b=>b.iso>=FORWARD_FROM;
  const g=flagUnderfilled(bars['robinhood_'+sym].filter(f).map(b=>({...b,t:b.iso})),
                          bars['webull_'+sym].filter(f).map(b=>({...b,t:b.iso})));
  out['underfill_forward_'+sym]={matched:g.matched,flagged:g.flagged.map(x=>x.t??x)};
}
for(const src of ['webull','robinhood']) for(const sym of ['AMD','MU']){
  const k=src+'_'+sym, b=bars[k], r=run(b);
  const tin=r.trades.filter(t=>t.entry<FORWARD_FROM), tf=r.trades.filter(t=>t.entry>=FORWARD_FROM);
  pool.in.push(...tin.map(t=>({...t,k}))); pool.fwd.push(...tf.map(t=>({...t,k})));
  out.combos[k]={in_sample:stats(tin),forward:stats(tf),forward_trades:tf.map(({barsIdx,...t})=>t),
    forward_attrition:attrition(b,FORWARD_FROM),
    in_sample_trades:tin.map(({barsIdx,...t})=>t),open_at_end:r.openAtEnd,
    forward_sessions:[...new Set(b.filter(x=>x.iso>=FORWARD_FROM).map(x=>x.iso.slice(0,10)))].length};
}
out.pooled={in_sample:stats(pool.in),forward:stats(pool.fwd)};
// Cross-source deduplicated events: same symbol + same entry bar on both feeds
const key=t=>t.k.split('_')[1]+'@'+t.entry;
const conf=(arr)=>{const m={};for(const t of arr){(m[key(t)]??=new Set()).add(t.k.split('_')[0]);}
  return {unique_events:Object.keys(m).length,confirmed_on_both_feeds:Object.values(m).filter(s=>s.size===2).length};};
out.dedup={in_sample:conf(pool.in),forward:conf(pool.fwd)};

if(process.argv.includes('--json')){console.log(JSON.stringify(out,null,1));process.exit(0);}
const row=(l,s)=>console.log('  '+l.padEnd(18)+String(s.trades).padStart(3)+' tr  win '+(s.win_rate==null?'  -  ':(s.win_rate*100).toFixed(0).padStart(3)+'%')+
  '  exp '+(s.expectancy_usd_per_share==null?'   -   ':s.expectancy_usd_per_share.toFixed(2).padStart(7))+' $/sh '+(s.expectancy_R==null?'  -  ':s.expectancy_R.toFixed(2).padStart(6))+'R'+
  '  net '+s.net_usd_per_share.toFixed(2).padStart(7)+'  PF '+String(s.profit_factor).padStart(6)+'  maxDD '+s.max_drawdown_usd_per_share.toFixed(2).padStart(6)+' $/sh '+s.max_drawdown_R.toFixed(2)+'R');
for(const [k,v] of Object.entries(out.combos)){
  console.log(k+'  (forward sessions: '+v.forward_sessions+')');
  row('in-sample',v.in_sample); row('forward',v.forward);
  console.log('     attrition '+Object.values(v.forward_attrition.stages).join(' > ')+'   failed only volume: '+JSON.stringify(v.forward_attrition.fail_only_volume_gate));
  for(const t of v.forward_trades) console.log('     fwd trade '+t.entry.slice(0,16)+' -> '+t.exit.slice(11,16)+' '+t.why.padEnd(12)+' '+t.pnl.toFixed(2)+' $/sh  '+t.R+'R');
}
console.log('POOLED'); row('in-sample',out.pooled.in_sample); row('forward',out.pooled.forward);
console.log('dedup', JSON.stringify(out.dedup));
for(const s of ['AMD','MU']) console.log('underfill fwd '+s, JSON.stringify(out['underfill_forward_'+s]));
