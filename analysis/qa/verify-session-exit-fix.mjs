#!/usr/bin/env node
// =============================================================
// verify-session-exit-fix.mjs
// =============================================================
// Verifies the 2026-12-01 early-close session-exit bugfix in
// strategies/thor-3bar-reversal/v{1,2,3}.pine, in two directions:
//
//   1. REGRESSION - the new rule must not change any existing result.
//      Runs the v1 short-only logic over the committed 14-session
//      dataset under both the old and the new session-close rule and
//      compares signals, trades, exit reasons and P&L exactly.
//
//   2. EFFECTIVENESS - the new rule must actually close the hole.
//      Forces a short entry on the final bar of the 2026-11-27 half
//      session and checks that the old rule carries it into the next
//      session while the new rule flattens it the same day.
//
// Rules under test (UTC, session 0835-1455 America/Chicago = CST):
//   in-window bars open 14:35..20:50; the 20:55 bar is out-of-window
//   OLD: sessionEnd = leftWindow
//   NEW: sessionEnd = leftWindow or (inWindow and regularDayEnd)
//
// Expected output, as of the 14-session window:
//   regression  -> IDENTICAL for all four source/symbol combinations
//   effectiveness -> webull AMD fixed (69h carry removed, $3.74/share);
//                    the other three closed intraday anyway and so never
//                    exercised the bug
//
// Usage
//   node analysis/qa/verify-session-exit-fix.mjs
//
// NOTE: this uses the v1.pine BASELINE parameters, not the tuned
// configuration, which lives outside this repo.
// =============================================================

import fs from 'fs';
import { fileURLToPath } from 'url';
// Repo root resolved from this file's location (analysis/qa/ -> ../../).
const REPO=fileURLToPath(new URL('../../', import.meta.url));
const DIR=REPO+'data/extended-2026-11-30/';

const load=(sym,src)=>JSON.parse(fs.readFileSync(DIR+sym+'-m5-'+src+'-extended-2026-11-30.json','utf8'))
  .bars.map(b=>({t:Date.parse(b.t),iso:b.t,o:b.o,h:b.h,l:b.l,c:b.c,v:b.v}));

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
// session 0835-1455 America/Chicago, CST = UTC-6 -> in-window bars open 14:35..20:50 UTC
const IN_WINDOW=t=>t>=1435&&t<2055;
const P={volMult:1.25,minBody:0.50,riskATR:1.25,tgtATR:2.00,beATR:1.00,maxBars:12};
const FR={comm:0.0001,slip:0.02};

function run(bars,rule){
  const E=emaOf(bars.map(b=>b.c),50),A=atrOf(bars,14),V=sessVwap(bars),
        B=smaOf(bars.map(b=>b.v),20),H=htf15(bars,50);
  const inW=bars.map(b=>IN_WINDOW(hhmm(b.iso)));
  const dayEnd=bars.map((b,i)=>i===bars.length-1||bars[i+1].iso.slice(0,10)!==b.iso.slice(0,10));
  const leftW=bars.map((_,i)=>!inW[i] && (i>0?inW[i-1]:false));
  // OLD = v1.pine before the fix: only the first out-of-window bar
  // NEW = v1.pine after the fix: leftWindow OR (inWindow AND regularDayEnd)
  const sessEnd=i=> rule==='old' ? leftW[i] : (leftW[i] || (inW[i] && dayEnd[i]));

  const trades=[],sigs=[];let pos=null;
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
        trades.push({entry:pos.iso,exit:b.iso,why,held,
          pnl:+((eIn-eOut)-(eIn+eOut)*FR.comm).toFixed(6)}); pos=null;}
    }
    if(!pos&&B[i]!=null&&H[i].e!=null&&i>=50){
      const rng=b.h-b.l, body=rng>1e-8?Math.abs(b.c-b.o)/rng:0;
      if(bars[i-2].c>bars[i-2].o&&bars[i-1].h>bars[i-2].h&&b.c<b.o&&b.c<bars[i-1].l
        &&body>=P.minBody&&b.c<E[i]&&b.v>B[i]*P.volMult&&IN_WINDOW(t)&&H[i].c<H[i].e&&b.c<V[i]){
        sigs.push(b.iso); pos={i,iso:b.iso,entry:b.c,atr:A[i],be:false};}
    }
  }
  return {trades,sigs,openAtEnd:pos?pos.iso:null};
}

console.log('===== REGRESSION: does the fix change any existing result? =====');
console.log('  dataset: 14 complete sessions, 2026-11-10..2026-11-30, both feeds, AMD+MU\n');
let anyDiff=false;
for(const src of ['webull','robinhood']){
  for(const sym of ['AMD','MU']){
    const bars=load(sym,src);
    const o=run(bars,'old'), n=run(bars,'new');
    const same=JSON.stringify(o.trades)===JSON.stringify(n.trades)
            && JSON.stringify(o.sigs)===JSON.stringify(n.sigs)
            && o.openAtEnd===n.openAtEnd;
    if(!same)anyDiff=true;
    console.log('  '+src.padEnd(10)+sym.padEnd(4)+': old '+o.trades.length+' trades / '+o.sigs.length+' signals'+
      '  |  new '+n.trades.length+' trades / '+n.sigs.length+' signals  ->  '+(same?'IDENTICAL':'DIFFERS'));
    if(!same){
      for(let k=0;k<Math.max(o.trades.length,n.trades.length);k++){
        const a=o.trades[k],b=n.trades[k];
        if(JSON.stringify(a)!==JSON.stringify(b))
          console.log('      trade '+k+':  old '+JSON.stringify(a)+'\n                new '+JSON.stringify(b));
      }
    }
  }
}
console.log('\n  => '+(anyDiff
  ? 'the fix CHANGES existing results; every prior number must be re-derived'
  : 'the fix is a NO-OP on all existing data; no prior result is invalidated'));

// ---- and does it actually close the hole? ----
console.log('\n===== DOES THE FIX CLOSE THE EARLY-CLOSE HOLE? =====');
console.log('  forced short entry on the final bar of the 2026-11-27 half session (17:55Z)\n');
function forced(bars,rule,entryIso){
  const A=atrOf(bars,14);
  const i0=bars.findIndex(b=>b.iso===entryIso);
  if(i0<0)return{err:'entry bar not found'};
  const inW=bars.map(b=>IN_WINDOW(hhmm(b.iso)));
  const dayEnd=bars.map((b,i)=>i===bars.length-1||bars[i+1].iso.slice(0,10)!==b.iso.slice(0,10));
  const leftW=bars.map((_,i)=>!inW[i] && (i>0?inW[i-1]:false));
  const sessEnd=i=> rule==='old' ? leftW[i] : (leftW[i] || (inW[i] && dayEnd[i]));
  const pos={i:i0,entry:bars[i0].c,atr:A[i0],be:false};
  for(let i=i0;i<bars.length;i++){
    const b=bars[i],held=i-i0;
    if(i>i0&&!pos.be&&b.l<=pos.entry-pos.atr*P.beATR)pos.be=true;
    const stop=pos.be?pos.entry:pos.entry+pos.atr*P.riskATR, tgt=pos.entry-pos.atr*P.tgtATR;
    let x=null,why=null;
    if(b.h>=stop){x=stop;why='stop';}
    else if(b.l<=tgt){x=tgt;why='target';}
    else if(held>=P.maxBars){x=b.c;why='time';}
    else if(sessEnd(i)){x=b.c;why='sessionClose';}
    if(x!==null)return{exit:b.iso,why,held,carried:b.iso.slice(0,10)!==entryIso.slice(0,10),pnl:pos.entry-x};
  }
  return{exit:null,why:'never closed'};
}
const ENTRY='2026-11-27T17:55:00.000Z';
for(const src of ['webull','robinhood']){
  for(const sym of ['AMD','MU']){
    const bars=load(sym,src);
    const o=forced(bars,'old',ENTRY), n=forced(bars,'new',ENTRY);
    console.log('  '+src.padEnd(10)+sym.padEnd(4));
    console.log('      old rule: exit '+(o.exit?o.exit.slice(0,16):'NEVER')+'  via '+o.why+'  held '+o.held+'  carriedOvernight='+o.carried);
    console.log('      new rule: exit '+(n.exit?n.exit.slice(0,16):'NEVER')+'  via '+n.why+'  held '+n.held+'  carriedOvernight='+n.carried);
    if(o.carried&&!n.carried)
      console.log('      >>> FIXED: '+((Date.parse(o.exit)-Date.parse('2026-11-27T18:00:00Z'))/3600000).toFixed(0)+
                  'h of closed-market gap exposure removed, $'+(n.pnl-o.pnl).toFixed(2)+'/share recovered');
    else if(!o.carried)
      console.log('      (already closed intraday under the old rule - this combination never exercised the bug)');
  }
}
