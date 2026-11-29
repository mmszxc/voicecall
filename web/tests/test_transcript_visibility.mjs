// SUB2: STT remains in the protocol/LLM pipeline but is never rendered on the call screen.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { test } from 'node:test';

const source = fs.readFileSync(new URL('../main.js', import.meta.url), 'utf8');
const html = fs.readFileSync(new URL('../index.html', import.meta.url), 'utf8');
const css = fs.readFileSync(new URL('../style.css', import.meta.url), 'utf8');

function createApp() {
  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, {
      hidden: id === 'transcript', textContent: '', children: [], scrollHeight: 0,
      classList: { add(){}, remove(){}, toggle(){} }, style: {},
      addEventListener(){}, appendChild(child){this.children.push(child)},
      removeChild(){this.children.shift()}, get firstChild(){return this.children[0]},
    });
    return elements.get(id);
  };
  const ctx = {
    document: {getElementById: element, createElement: () => ({textContent:'', className:''})},
    window: {location: {protocol:'http:', host:'localhost'},addEventListener(){}},
    location: {protocol:'http:',host:'localhost'},
    localStorage: {getItem(){return null},setItem(){}},
    navigator: {}, console, WebSocket: {OPEN:1},
    requestAnimationFrame:()=>1, cancelAnimationFrame(){},
    setInterval:()=>1, clearInterval(){}, setTimeout:()=>1, clearTimeout(){},
  };
  vm.createContext(ctx);
  vm.runInContext(source + '\n;globalThis.testHandleTextMessage=handleTextMessage;',ctx);
  vm.runInContext('playbackCtx={currentTime:0}; playbackNode={port:{postMessage(){}}};',ctx);
  return {ctx, element, message:(msg)=>ctx.testHandleTextMessage(msg)};
}

test('normal page has no empty transcript card, with independent subtitle available',()=>{
  assert.match(html, /id="transcript"[^>]*hidden/);
  assert.match(css, /#transcript\[hidden\]\s*\{\s*display:\s*none/);
  assert.match(html, /id="subtitle"/);
});

test('user and assistant transcript events do not render STT text or duplicate AI reply',()=>{
  const app=createApp();
  const transcript=app.element('transcript');
  const subtitle=app.element('subtitle');
  for (const msg of [
    {type:'transcript',role:'user',text:'用户保密识别文字',final:false},
    {type:'transcript',role:'user',text:'用户保密识别文字',final:true},
    {type:'transcript',role:'assistant',text:'AI回复文字',final:true},
  ]) app.message(msg);
  assert.equal(transcript.hidden,true);
  assert.equal(transcript.children.length,0);
  app.message({type:'audio_start',response_id:7});
  app.message({type:'subtitle',version:1,response_id:7,text:'AI按句字幕',start_s:0,end_s:1});
  vm.runInContext('handlePlaybackMessage({data:{type:"playback_clock_start",response_id:7,at:0}})',app.ctx);
  assert.equal(subtitle.textContent,'AI按句字幕');
  assert.equal(transcript.children.length,0);
});

test('error notices remain visible and never contain STT transcript',()=>{
  const app=createApp();
  app.message({type:'transcript',role:'user',text:'隐私口述',final:true});
  app.message({type:'error',message:'网络暂时不可用'});
  const notices=app.element('transcript');
  assert.equal(notices.hidden,false);
  assert.equal(notices.children.length,1);
  assert.equal(notices.children[0].textContent,'[错误] 网络暂时不可用');
  assert.ok(!notices.children[0].textContent.includes('隐私口述'));
});
