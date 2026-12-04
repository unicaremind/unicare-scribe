const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const listeners = {};
function element(id) {
  if (!elements.has(id)) elements.set(id, {value:'', checked:false, disabled:false,
    textContent:'', replaceChildren(){}, append(){}, after(){}});
  return elements.get(id);
}
let calls = 0;
const context = vm.createContext({
  document:{getElementById:element,querySelectorAll:()=>[],createElement:()=>({})},
  window:{addEventListener:(name,fn)=>{listeners[name]=fn;},confirm:()=>false},
  navigator:{}, ScribePrivacy:{}, ScribeVault:class {},
  fetch:async()=>{calls++;throw new Error('unexpected request');},
  Blob, setTimeout, clearTimeout, crypto:Object.assign(require('node:crypto').webcrypto,{randomUUID:undefined}),
});
vm.runInContext(fs.readFileSync('services/core/unicare_scribe/web/app.js','utf8'),context);
vm.runInContext("current = {state:'confirmed',findings:[],body_text:'masked'}; buttons();",context);
assert.equal(element('copy').disabled,false);
element('transcript').value='尚未提交的更正';
element('reviewed').checked=true;
element('transcript').oninput();
assert.equal(element('copy').disabled,true);
assert.equal(element('confirm').disabled,true);
assert.equal(element('reviewed').checked,false);
let prevented=false;
listeners.beforeunload({preventDefault(){prevented=true;}});
assert.equal(prevented,true);
(async()=>{
  await element('confirm').onclick();
  await element('copy').onclick();
  await element('create').onclick();
  await element('record').onclick();
  assert.equal(calls,0);
  element('transcript').value=''; element('transcript').oninput();
  assert.equal(element('copy').disabled,false);
  vm.runInContext("vault={key:true,name:'test-vault',lock(){this.key=null;}}",context);
  element('body').textContent='restored private text';
  listeners.storage({key:'test-vault'});
  assert.equal(element('body').textContent,'masked');
  assert.equal(vm.runInContext('vault.key',context),null);
  let stopped = 0;
  context.navigator.mediaDevices = {getUserMedia:async()=>({getTracks:()=>[{stop(){stopped++;}}]})};
  context.MediaRecorder = class {start(){throw new Error('device unavailable');}};
  vm.runInContext("current.draft_id='draft-a'",context);
  await element('record').onclick();
  assert.equal(stopped,1);
  assert.equal(vm.runInContext('recorder',context),null);
  assert.equal(vm.runInContext('stream',context),null);
  vm.runInContext("pendingAudio={audio:new Blob(['audio'],{type:'audio/webm'}),draftId:'draft-a'}; buttons();",context);
  assert.equal(element('copy').disabled,true);
  assert.equal(element('record').disabled,true);
  await vm.runInContext('retryAudio.onclick()',context);
  assert.equal(vm.runInContext('pendingAudio.audio.size',context),5);
  context.fetch = async()=>({ok:true,json:async()=>({text:'咳嗽三天'})});
  await vm.runInContext('retryAudio.onclick()',context);
  assert.equal(element('transcript').value,'咳嗽三天');
  assert.equal(vm.runInContext('pendingAudio',context),null);
  vm.runInContext("pendingAudio={audio:new Blob(['audio']),draftId:'other-draft'}",context);
  await vm.runInContext('retryAudio.onclick()',context);
  assert.equal(element('transcript').value,'咳嗽三天');
  assert.equal(vm.runInContext('pendingAudio.draftId',context),'other-draft');
  context.window.confirm = ()=>true;
  vm.runInContext('discardAudio.onclick()',context);
  assert.equal(vm.runInContext('pendingAudio',context),null);
  console.log('Browser state: pending dictation blocks confirmation/copy and storage changes clear restored text OK');
  console.log('Audio recovery: start failure releases microphone; failed upload retained; retry, case binding and discard OK');
})().catch(error=>{console.error(error);process.exitCode=1;});
