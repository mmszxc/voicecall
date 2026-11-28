// SUB1 protocol and playback ordering regressions; no network or browser required.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { test } from 'node:test';

const src = fs.readFileSync(new URL('../main.js', import.meta.url), 'utf8');
function app() {
  const els = new Map();
  const el = (id) => {
    if (!els.has(id)) els.set(id, { textContent: '', hidden: true, classList: {add(){},remove(){},toggle(){}},
      addEventListener(){}, style:{}, value:'', appendChild(){} });
    return els.get(id);
  };
  const sends = [];
  const listeners = {};
  class FakeWebSocket {
    static OPEN = 1;
    constructor() { this.readyState = 1; }
    addEventListener(name, handler) { listeners[name] = handler; }
    close() { this.readyState = 3; listeners.close?.(); }
    send(x) { sends.push(JSON.parse(x)); }
  }
  const ctx = {
    document: {getElementById:el, createElement:()=>el('created')},
    window: {location:{protocol:'http:',host:'localhost'}, addEventListener(){}},
    location: {protocol:'http:',host:'localhost'},
    localStorage: {getItem(){return null},setItem(){}},
    navigator: {}, console,
    requestAnimationFrame:()=>1, cancelAnimationFrame(){},
    setInterval:()=>1, clearInterval(){},setTimeout:()=>1,clearTimeout(){},
    WebSocket: FakeWebSocket,
  };
  vm.createContext(ctx);
  vm.runInContext(src + '\n;globalThis.testHooks = {handleTextMessage,handlePlaybackMessage,clearSubtitles,connectWs};',ctx);
  vm.runInContext(`ws={readyState:1,send:(x)=>globalThis.testSends.push(JSON.parse(x))};
    playbackCtx={currentTime:0,close(){}}; playbackNode={disconnect(){},port:{postMessage(x){globalThis.testPorts.push(x)}}};`,ctx);
  ctx.testSends = sends;ctx.testPorts=[];
  return {ctx,el,sends,ports:ctx.testPorts,
    disconnect:()=>{ ctx.testHooks.connectWs(); listeners.close?.(); },
    message:(x)=>ctx.testHooks.handleTextMessage(x),
    playback:(x)=>ctx.testHooks.handlePlaybackMessage({data:x})};
}

test('sentence timeline begins only at rendered audio; unsupported protocol ignored',()=>{
  const a=app();
  a.message({type:'audio_start',response_id:1});
  a.message({type:'subtitle',version:2,response_id:1,text:'wrong',start_s:0,end_s:1});
  a.message({type:'subtitle',version:1,response_id:1,text:'first',start_s:0,end_s:1});
  assert.equal(a.el('subtitle').textContent,'');
  a.playback({type:'playback_clock_start',response_id:1,at:0});
  assert.equal(a.el('subtitle').textContent,'first');
  vm.runInContext('playbackCtx.currentTime=1.2',a.ctx);
  a.playback({type:'playback_clock',response_id:1,seconds:1.2,at:1.2});
  a.message({type:'subtitle',version:1,response_id:1,text:'third',start_s:1.2,end_s:2});
  assert.equal(a.el('subtitle').textContent,'third');
  a.ctx.testHooks.clearSubtitles();
  assert.equal(a.el('subtitle').textContent,'');
});

test('old drained(A) cannot clear or ack response B',()=>{
  const a=app();
  a.message({type:'audio_start',response_id:'A'});
  a.message({type:'audio_start',response_id:'B'});
  a.message({type:'subtitle',version:1,response_id:'B',text:'B',start_s:0,end_s:1});
  a.playback({type:'playback_clock_start',response_id:'B',at:0});
  a.playback({type:'drained',response_id:'A'});
  assert.equal(a.el('subtitle').textContent,'B');
  assert.equal(a.sends.length,0);
  a.playback({type:'drained',response_id:'B'});
  assert.equal(a.el('subtitle').textContent,'');
  assert.equal(a.sends.length,1);
  assert.equal(a.sends[0].response_id,'B');
});

test('audio_end retains subtitle until drained; cancel and disconnect clear immediately',()=>{
  const a=app();
  a.message({type:'audio_start',response_id:3});
  a.message({type:'subtitle',version:1,response_id:3,text:'cue',start_s:0,end_s:1});
  a.playback({type:'playback_clock_start',response_id:3,at:0});
  a.message({type:'audio_end',response_id:3});
  assert.equal(a.el('subtitle').textContent,'cue');
  a.message({type:'cancelled'});
  assert.equal(a.el('subtitle').textContent,'');
  a.message({type:'audio_start',response_id:4});
  a.message({type:'subtitle',version:1,response_id:4,text:'next',start_s:0,end_s:1});
  a.playback({type:'playback_clock_start',response_id:4,at:0});
  a.disconnect();
  assert.equal(a.el('subtitle').textContent,'');
});

test('worklet emits frame-based clock and response-bound drained',()=>{
  const source=fs.readFileSync(new URL('../worklets/audio-playback.js',import.meta.url),'utf8');
  const events=[];
  const scope={sampleRate:24000,currentTime:0,
    AudioWorkletProcessor:class { constructor() { this.port={postMessage:(msg)=>events.push(msg)}; } },
    registerProcessor:(_name,cls)=>{scope.Processor=cls}};
  vm.createContext(scope);
  vm.runInContext(source,scope);
  const p=new scope.Processor();
  p._active=true; p._responseId='A'; p._buffering=false;
  p._enqueue(new Int16Array(2400).buffer);
  p.process([],[ [new Float32Array(128)] ]);
  assert.ok(events.some(e=>e.type==='playback_clock_start'&&e.response_id==='A'));
  assert.ok(events.some(e=>e.type==='playback_clock'&&e.seconds>0));
  p._endPending=true; p._filled=0;
  p.process([],[ [new Float32Array(128)] ]);
  assert.ok(events.some(e=>e.type==='drained'&&e.response_id==='A'));
});
