// Behavior tests for the shipped script, using Node's built-in runner and a minimal DOM.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../services/core/unicare_scribe/adapters/http/static/app.js'),'utf8');
function harness(realRender=false){
 const elements=new Map();
 const element=tag=>({tag,children:[],value:'',hidden:false,disabled:false,textContent:'',append(...items){this.children.push(...items);},replaceChildren(){this.children=[];this.textContent='';},setAttribute(){},focus(){},remove(){this.removed=true;}});
 const get=id=>{if(!elements.has(id))elements.set(id,element());return elements.get(id);};
 const calls=[],responses=[];
 const context=vm.createContext({
  document:{getElementById:get,createElement:element,querySelectorAll:()=>[]},
  window:{addEventListener(){},confirm:()=>true},navigator:{},setInterval(){},AbortSignal,
  crypto:{randomUUID:()=> 'request-1'},
  fetch:async(url,options)=>{calls.push({url,...options});const next=responses.shift();if(next instanceof Error)throw next;return {ok:next.status<400,status:next.status,json:async()=>next.body};}
 });
 vm.runInContext(source,context);
 const run=code=>vm.runInContext(code,context);
 run("ident='draft-1';token='token';current={snapshot:{revision:2}};");
 if(!realRender)run('render=()=>{};');
 return {get,calls,responses,run};
}
test('acknowledged write plus failed read retries only GET and gates stale writes',async()=>{
 const h=harness();
 h.responses.push({status:200,body:{revision:3}},new Error('offline'));
 await h.run("action(()=>change('edit',{edits:[]}))");
 assert.match(h.get('status').textContent,/已保存/);
 assert.equal(h.run('pending'),null);
 assert.equal(h.run('needsRefresh'),true);
 assert.equal(h.get('retry').hidden,true);
 await h.run("action(()=>change('edit',{edits:[]}))");
 assert.equal(h.calls.length,2);
 h.responses.push({status:200,body:{snapshot:{revision:3}}});
 await h.get('refresh').onclick();
 assert.deepEqual(h.calls.map(c=>c.method),['POST','GET','GET']);
 assert.equal(h.run('needsRefresh'),false);
 assert.equal(h.run('current.snapshot.revision'),3);
});
test('unknown write retries identical request before refreshing',async()=>{
 const h=harness();
 h.responses.push(new Error('response lost'));
 await h.run("action(()=>change('edit',{edits:[]}))");
 assert.equal(h.get('retry').hidden,false);
 await h.get('refresh').onclick();
 assert.equal(h.calls.length,1);
 h.responses.push({status:200,body:{}},{status:200,body:{snapshot:{revision:3}}});
 await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);
 assert.deepEqual(h.calls.map(c=>c.method),['POST','POST','GET']);
});
for(const code of ['output_expired','confirmation_expired','recording_expired','draft_expired']){
 test(code+' clears only the appropriate state',async()=>{
  const h=harness();
  h.run("prepared={prepared_output_id:'p'};");
  h.get('body').textContent='existing note';
  h.responses.push({status:410,body:{error:{code}}});
  await h.run("action(()=>mutate('/api/drafts/draft-1/confirm',{},async()=>{}))");
  assert.equal(h.run('ident'),code==='draft_expired'?'':'draft-1');
  assert.equal(h.get('body').textContent,code==='draft_expired'?'':'existing note');
  if(code==='output_expired'||code==='confirmation_expired'){
   assert.equal(h.run('prepared'),null);
   assert.equal(h.get('confirm').disabled,true);
  }
 });
}
test('expiry during follow-up read is not reported as recoverable saved state',async()=>{
 const h=harness();
 h.responses.push({status:200,body:{}},{status:410,body:{error:{code:'draft_expired'}}});
 await h.run("action(()=>change('edit',{edits:[]}))");
 assert.equal(h.run('ident'),'');
 assert.equal(h.run('needsRefresh'),false);
 assert.match(h.get('status').textContent,/草稿已过期/);
});

function editorHarness(){
 const h=harness(true);
 h.run(`boot={devices:[]};current={snapshot:{revision:2,expires_at:'2099-01-01',body:'original',
 facts:['a','b'].map(id=>({fact_id:id,field_key:'past_history',item_id:null,value:{kind:'text',text:id},polarity:'affirmed',certainty:'stated',temporal_context:'current',evidence:[]})),sources:[]},qc:{findings:[]}};render();`);
 return h;
}
test('one open editor protects input from refresh, second edit and output',async()=>{
 const h=editorHarness(),cards=h.get('facts').children;
 cards[0].children.find(e=>e.textContent==='修改').onclick();
 const form=cards[0].children.find(e=>e.tag==='form');
 const input=form.children[0];input.value='unsaved';
 cards[1].children.find(e=>e.textContent==='修改').onclick();
 assert.equal(cards[1].children.some(e=>e.tag==='form'),false);
 await h.get('refresh').onclick();
 await h.get('prepare').onclick();
 assert.equal(h.calls.length,0);
 assert.equal(input.value,'unsaved');
 form.children.find(e=>e.textContent==='取消').onclick();
 assert.equal(h.run('activeEditor'),null);
 assert.equal(h.get('add-value').disabled,false);
});
test('failed write retains editor and unknown write locks until same-request recovery',async()=>{
 const h=editorHarness(),card=h.get('facts').children[0];
 card.children.find(e=>e.textContent==='修改').onclick();
 const form=card.children.find(e=>e.tag==='form'),input=form.children[0];
 input.value='retained';
 h.responses.push(new Error('offline'));
 form.onsubmit({preventDefault(){}});
 // The DOM event dispatch does not await its async action.
 await new Promise(resolve=>setImmediate(resolve));
 assert.equal(input.value,'retained');
 assert.equal(input.disabled,true);
 assert.notEqual(h.run('activeEditor'),null);
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});
 await h.get('retry').onclick();
 assert.equal(input.disabled,false);
 assert.equal(input.value,'retained');
 assert.equal(h.get('add-value').disabled,true);
 assert.equal(h.calls[0].body,h.calls[1].body);
});
test('unsaved addition prevents refresh and is cleared only after acknowledgement',async()=>{
 const h=harness();h.get('add-value').value='new fact';
 await h.get('refresh').onclick();
 assert.equal(h.calls.length,0);
 h.responses.push({status:200,body:{}},new Error('read failed'));
 h.get('add-form').onsubmit({preventDefault(){}});
 await new Promise(resolve=>setImmediate(resolve));
 assert.equal(h.get('add-value').value,'');
 assert.equal(h.run('needsRefresh'),true);
});
test('expiry discards local editor without leaving next task inputs locked',()=>{
 const h=editorHarness();
 h.get('facts').children[0].children.find(e=>e.textContent==='修改').onclick();
 h.run('clearDraft()');
 assert.equal(h.run('activeEditor'),null);
 assert.equal(h.get('add-value').disabled,false);
});
async function conflictHarness(){
 const h=editorHarness(),card=h.get('facts').children[0];
 card.children.find(e=>e.textContent==='修改').onclick();
 const form=card.children.find(e=>e.tag==='form');
 form.children[0].value='doctor text';
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});
 form.onsubmit({preventDefault(){}});
 await new Promise(resolve=>setImmediate(resolve));
 return {h,form,input:form.children[0]};
}
function freshDraft(h,deleted=false){
 const data=JSON.parse(h.run('JSON.stringify(current)'));
 data.snapshot.revision=3;
 if(deleted)data.snapshot.facts=data.snapshot.facts.filter(f=>f.fact_id!=='a');
 else {data.snapshot.facts[0].value.text='server text';data.snapshot.facts[0].polarity='denied';}
 return data;
}
test('conflict refresh preserves local semantics and requires acknowledgement before resubmission',async()=>{
 const {h,form,input}=await conflictHarness();
 const fresh=freshDraft(h);
 h.responses.push({status:200,body:fresh});
 await h.get('refresh').onclick();
 assert.equal(input.value,'doctor text');
 assert.equal(h.run('activeEditor.save.disabled'),true);
 form.onsubmit({preventDefault(){}});
 assert.equal(h.calls.length,2);
 h.run("activeEditor.notice.children.find(e=>e.tag==='button').onclick()");
 assert.equal(h.run('activeEditor.save.disabled'),false);
 h.responses.push({status:200,body:{}},{status:200,body:fresh});
 form.onsubmit({preventDefault(){}});
 await new Promise(resolve=>setImmediate(resolve));
 const payload=JSON.parse(h.calls[2].body);
 assert.equal(payload.base_revision,3);
 assert.equal(payload.edits[0].replacement.value.text,'doctor text');
 assert.equal(payload.edits[0].replacement.polarity,'affirmed');
 assert.equal(h.run('activeEditor'),null);
});
test('deleted conflict target cannot be resurrected by preserved input',async()=>{
 const {h,form,input}=await conflictHarness();
 h.responses.push({status:200,body:freshDraft(h,true)});
 await h.get('refresh').onclick();
 assert.equal(input.value,'doctor text');
 assert.equal(h.run('activeEditor.save.disabled'),true);
 assert.equal(h.run("activeEditor.notice.children.some(e=>e.tag==='button')"),false);
 form.onsubmit({preventDefault(){}});
 assert.equal(h.calls.length,2);
});
test('failed conflict refresh retains form and can retry reading',async()=>{
 const {h,input}=await conflictHarness();
 h.responses.push(new Error('offline'));
 await h.get('refresh').onclick();
 assert.equal(input.value,'doctor text');
 assert.equal(h.run('activeEditor.conflicted'),true);
 h.responses.push({status:200,body:freshDraft(h)});
 await h.get('refresh').onclick();
 assert.deepEqual(h.calls.map(c=>c.method),['POST','GET','GET']);
});
const settle=()=>new Promise(resolve=>setImmediate(resolve));
test('addition conflict preserves field and text, reads before explicit resubmission',async()=>{
 const h=editorHarness();
 h.get('add-field').value='past_history';
 h.get('add-value').onfocus();h.get('add-value').value='supplement';
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});
 h.get('add-form').onsubmit({preventDefault(){}});await settle();
 const fresh=freshDraft(h);
 h.responses.push({status:200,body:fresh});
 await h.get('refresh').onclick();
 assert.equal(h.get('add-value').value,'supplement');
 assert.equal(h.get('add-field').value,'past_history');
 assert.equal(h.get('add-save').disabled,true);
 assert.match(h.get('add-notice').children[0].textContent,/server text/);
 h.get('add-form').onsubmit({preventDefault(){}});await settle();
 assert.equal(h.calls.length,2);
 h.get('add-notice').children.find(e=>e.tag==='button').onclick();
 h.responses.push({status:200,body:{}},{status:200,body:fresh});
 h.get('add-form').onsubmit({preventDefault(){}});await settle();
 assert.equal(JSON.parse(h.calls[2].body).base_revision,3);
 assert.equal(JSON.parse(h.calls[2].body).facts[0].value.text,'supplement');
 assert.equal(h.get('add-value').value,'');
 assert.equal(h.run('activeEditor'),null);
});
function exclusionHarness(){
 const h=editorHarness();
 h.run(`current.snapshot.sources=[{source_id:'s',source_revision:1,segments:[{segment_id:'t',text:'some source'}]}];
 current.snapshot.source_coverage=[{status:'unassigned',evidence:{draft_id:'draft-1',source_id:'s',source_revision:1,segment_id:'t',start:0,end:4}}];render();`);
 const box=h.get('coverage').children[0];
 box.children.find(e=>e.textContent==='填写排除理由').onclick();
 const form=box.children.find(e=>e.tag==='form');
 form.children[0].value='not this encounter';
 return {h,form,input:form.children[0]};
}
async function exclusionConflict(){
 const context=exclusionHarness();
 context.h.responses.push({status:409,body:{error:{code:'stale_revision'}}});
 context.form.onsubmit({preventDefault(){}});await settle();
 return context;
}
test('exclusion reason prevents unrelated operations and survives unknown request retry',async()=>{
 const {h,form,input}=exclusionHarness();
 await h.get('refresh').onclick();
 await h.get('prepare').onclick();
 h.get('facts').children[0].children.find(e=>e.textContent==='修改').onclick();
 assert.equal(h.calls.length,0);
 assert.equal(h.run('activeEditor.kind'),'exclude');
 h.responses.push(new Error('lost'));
 form.onsubmit({preventDefault(){}});await settle();
 assert.equal(input.disabled,true);
 assert.equal(input.value,'not this encounter');
 const fresh=freshDraft(h);fresh.snapshot.source_coverage=[];
 h.responses.push({status:200,body:{}},{status:200,body:fresh});
 await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);
 assert.equal(h.run('activeEditor'),null);
});
test('unchanged exclusion conflict requires acknowledgement and uses current revision',async()=>{
 const {h,form,input}=await exclusionConflict();
 const fresh=freshDraft(h);h.responses.push({status:200,body:fresh});
 await h.get('refresh').onclick();
 assert.equal(input.value,'not this encounter');
 assert.equal(h.run('activeEditor.save.disabled'),true);
 h.run("activeEditor.notice.children.find(e=>e.tag==='button').onclick()");
 h.responses.push({status:200,body:{}},{status:200,body:fresh});
 form.onsubmit({preventDefault(){}});await settle();
 const payload=JSON.parse(h.calls[2].body);
 assert.equal(payload.base_revision,3);
 assert.equal(payload.reason,'not this encounter');
 assert.equal(payload.evidence.source_revision,1);
});
for(const change of ['status','range','sourceRevision','sourceText']){
 test('changed exclusion '+change+' cannot reuse old reason automatically',async()=>{
  const {h,form,input}=await exclusionConflict(),fresh=freshDraft(h);
  if(change==='status')fresh.snapshot.source_coverage[0].status='assigned';
  if(change==='range')fresh.snapshot.source_coverage[0].evidence.end=5;
  if(change==='sourceRevision')fresh.snapshot.sources[0].source_revision=2;
  if(change==='sourceText')fresh.snapshot.sources[0].segments[0].text='different source';
  h.responses.push({status:200,body:fresh});await h.get('refresh').onclick();
  assert.equal(input.value,'not this encounter');
  assert.equal(h.run('activeEditor.save.disabled'),true);
  assert.equal(h.run("activeEditor.notice.children.some(e=>e.tag==='button')"),false);
  form.onsubmit({preventDefault(){}});await settle();
  assert.equal(h.calls.length,2);
 });
}
test('addition read failure retains input, while draft expiry clears it',async()=>{
 const h=editorHarness();h.get('add-value').onfocus();h.get('add-value').value='retained';
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});
 h.get('add-form').onsubmit({preventDefault(){}});await settle();
 h.responses.push(new Error('offline'));await h.get('refresh').onclick();
 assert.equal(h.get('add-value').value,'retained');
 h.responses.push({status:410,body:{error:{code:'draft_expired'}}});
 await h.get('refresh').onclick();
 assert.equal(h.get('add-value').value,'');
 assert.equal(h.run('activeEditor'),null);
 assert.equal(h.get('add-save').disabled,false);
});
test('cancel exclusion removes only local editor and sends no request',()=>{
 const {h,form}=exclusionHarness();
 form.children.find(e=>e.textContent==='取消').onclick();
 assert.equal(h.run('activeEditor'),null);
 assert.equal(h.get('add-value').disabled,false);
 assert.equal(h.calls.length,0);
 assert.equal(h.run("current.snapshot.source_coverage[0].status"),'unassigned');
});
function recoveryHarness(available=true){
 const h=harness(true);
 h.run(`boot={devices:[]};current={draft_id:'draft-1',revision:1,expires_at:'2099-01-01',initial_recovery:{available:${available},sources:[{segments:[{text:'saved transcript'}]}]}};render();`);
 return h;
}
test('initial failure shows saved transcript and recovery only on explicit click',async()=>{
 const h=recoveryHarness();
 assert.equal(h.get('sources').children[0].textContent,'saved transcript');
 assert.equal(h.get('recover-initial').hidden,false);
 assert.equal(h.calls.length,0);
 const fresh={snapshot:{revision:2,expires_at:'2099-01-01',body:'',facts:[],sources:[],source_coverage:[]},qc:{findings:[]}};
 h.responses.push({status:200,body:fresh},{status:200,body:fresh});
 await h.get('recover-initial').onclick();
 assert.deepEqual(JSON.parse(h.calls[0].body),{request_id:'request-1',base_revision:1});
 assert.equal(h.calls[0].url,'/api/drafts/draft-1/recover-initial');
 assert.equal(h.get('recover-initial').hidden,true);
 assert.equal(h.get('add-form').hidden,false);
});
test('pending initial processing does not offer manual recovery',async()=>{
 const h=recoveryHarness(false);
 assert.equal(h.get('recover-initial').hidden,true);
 await h.get('recover-initial').onclick();
 assert.equal(h.calls.length,0);
});
test('unknown recovery reuses original request; acknowledged recovery only rereads',async()=>{
 const h=recoveryHarness();h.responses.push(new Error('lost'));
 await h.get('recover-initial').onclick();
 h.responses.push({status:200,body:{}},new Error('read failed'));
 await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);
 assert.equal(h.run('needsRefresh'),true);
 assert.match(h.get('status').textContent,/已保存/);
 h.responses.push({status:200,body:{revision:2,expires_at:'2099-01-01'}});
 await h.get('refresh').onclick();
 assert.deepEqual(h.calls.map(c=>c.method),['POST','POST','GET','GET']);
});
function assignmentHarness(){
 const {h,form:exclusion}=exclusionHarness();
 exclusion.children.find(e=>e.textContent==='取消').onclick();
 const box=h.get('coverage').children[0];box.children.find(e=>e.textContent==='整理为事实').onclick();
 const form=box.children.filter(e=>e.tag==='form'&&!e.removed).at(-1);
 const field=form.children.find(e=>e.tag==='select');field.value='chief_complaint';
 return {h,form,field};
}
test('source assignment sends reference and explicit semantics, never invented text',async()=>{
 const {h,form}=assignmentHarness();
 const selects=form.children.filter(e=>e.tag==='select');selects[1].value='denied';
 h.responses.push({status:200,body:{}},{status:200,body:freshDraft(h)});
 form.onsubmit({preventDefault(){}});await settle();
 const request=JSON.parse(h.calls[0].body);
 assert.equal(h.calls[0].url,'/api/drafts/draft-1/assign-source');
 assert.equal(request.field_key,'chief_complaint');assert.equal(request.polarity,'denied');
 assert.equal(request.evidence.segment_id,'t');assert.equal('value' in request,false);
 assert.equal(h.run('activeEditor'),null);
});
test('source assignment conflicts retain chosen field but changed coverage cannot apply',async()=>{
 const {h,form,field}=assignmentHarness();
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});
 form.onsubmit({preventDefault(){}});await settle();
 const fresh=freshDraft(h);fresh.snapshot.source_coverage[0].status='extracted';
 h.responses.push({status:200,body:fresh});await h.get('refresh').onclick();
 assert.equal(field.value,'chief_complaint');assert.equal(h.run('activeEditor.save.disabled'),true);
 assert.equal(h.run("activeEditor.notice.children.some(e=>e.tag==='button')"),false);
 form.onsubmit({preventDefault(){}});await settle();assert.equal(h.calls.length,2);
});
test('source assignment does not overwrite occupied narrative field',async()=>{
 const {h,form,field}=assignmentHarness();field.value='past_history';
 form.onsubmit({preventDefault(){}});await settle();
 assert.equal(h.calls.length,0);assert.match(h.get('status').textContent,/已有内容/);
});
function semanticEditor(){
 const h=editorHarness(),card=h.get('facts').children[0];
 card.children.find(e=>e.textContent==='修改').onclick();
 const form=card.children.find(e=>e.tag==='form');
 return {h,form,input:form.children[0],selectors:form.children.filter(e=>e.tag==='select')};
}
test('existing fact edits submit text and all semantic choices in one request',async()=>{
 const {h,form,input,selectors}=semanticEditor();
 assert.deepEqual(selectors.map(e=>e.value),['affirmed','stated','current']);
 input.value='既往无发热，原因待排除';
 for(const [i,value] of ['denied','rule_out','historical'].entries())selectors[i].value=value;
 h.responses.push({status:200,body:{}},{status:200,body:freshDraft(h)});
 form.onsubmit({preventDefault(){}});await settle();
 const replacement=JSON.parse(h.calls[0].body).edits[0].replacement;
 assert.equal(replacement.value.text,input.value);
 assert.deepEqual([replacement.polarity,replacement.certainty,replacement.temporal_context],['denied','rule_out','historical']);
 assert.deepEqual(h.calls.map(c=>c.method),['POST','GET']);
});
test('semantic selections remain locked on unknown writes and unchanged on retry',async()=>{
 const {h,form,selectors}=semanticEditor();selectors[0].value='denied';selectors[1].value='suspected';selectors[2].value='historical';
 h.responses.push(new Error('lost'));form.onsubmit({preventDefault(){}});await settle();
 assert.ok(selectors.every(e=>e.disabled));
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);
 const fresh=freshDraft(h);fresh.snapshot.facts[0].temporal_context='planned';
 h.responses.push({status:200,body:fresh});await h.get('refresh').onclick();
 assert.deepEqual(selectors.map(e=>e.value),['denied','suspected','historical']);
 assert.equal(h.run('activeEditor.save.disabled'),true);
 assert.match(h.run("activeEditor.notice.children.map(e=>e.textContent).join(' ')"),/计划/);
 h.run("activeEditor.notice.children.find(e=>e.tag==='button').onclick()");
 h.responses.push({status:200,body:{}},{status:200,body:fresh});
 form.onsubmit({preventDefault(){}});await settle();
 assert.equal(JSON.parse(h.calls[3].body).edits[0].replacement.temporal_context,'historical');
});
test('cancel discards only local semantic changes without altering snapshot',()=>{
 const {h,form,selectors}=semanticEditor();selectors[0].value='denied';
 form.children.find(e=>e.textContent==='取消').onclick();
 assert.equal(h.run('current.snapshot.facts[0].polarity'),'affirmed');assert.equal(h.calls.length,0);
});
test('addition submits explicit semantics with text and resets them after acknowledgement',async()=>{
 const h=editorHarness(),controls=h.get('add-semantics').children.filter(e=>e.tag==='select');
 assert.deepEqual(controls.map(e=>e.value),['unspecified','unspecified','unspecified']);
 controls[0].onfocus();
 for(const [i,value] of ['denied','stated','historical'].entries())controls[i].value=value;
 h.get('add-value').value='既往无发热';h.get('add-field').value='past_history';
 h.responses.push({status:200,body:{}},new Error('refresh failed'));
 h.get('add-form').onsubmit({preventDefault(){}});await settle();
 const fact=JSON.parse(h.calls[0].body).facts[0];
 assert.deepEqual([fact.polarity,fact.certainty,fact.temporal_context],['denied','stated','historical']);
 assert.equal(fact.value.text,'既往无发热');
 assert.deepEqual(controls.map(e=>e.value),['unspecified','unspecified','unspecified']);
 assert.equal(h.run('needsRefresh'),true);
});
test('addition semantics survive unknown writes and conflict recovery without adopting server values',async()=>{
 const h=editorHarness(),controls=h.get('add-semantics').children.filter(e=>e.tag==='select');
 controls[0].onfocus();controls[0].value='denied';controls[1].value='suspected';controls[2].value='historical';
 h.get('add-value').value='local addition';h.get('add-field').value='past_history';
 h.responses.push(new Error('lost'));h.get('add-form').onsubmit({preventDefault(){}});await settle();
 assert.ok(controls.every(e=>e.disabled));
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);
 h.responses.push({status:200,body:freshDraft(h)});await h.get('refresh').onclick();
 assert.deepEqual(controls.map(e=>e.value),['denied','suspected','historical']);
 assert.equal(h.get('add-save').disabled,true);
 h.get('add-notice').children.find(e=>e.tag==='button').onclick();
 h.responses.push({status:200,body:{}},{status:200,body:freshDraft(h)});
 h.get('add-form').onsubmit({preventDefault(){}});await settle();
 const fact=JSON.parse(h.calls[3].body).facts[0];
 assert.deepEqual([fact.polarity,fact.certainty,fact.temporal_context],['denied','suspected','historical']);
});
test('addition semantic controls cannot modify another editor and clear on cancel or expiry',()=>{
 const h=editorHarness(),controls=h.get('add-semantics').children.filter(e=>e.tag==='select');
 h.get('facts').children[0].children.find(e=>e.textContent==='修改').onclick();
 assert.ok(controls.every(e=>e.disabled));
 h.run('clearDraft()');assert.ok(controls.every(e=>!e.disabled));
 controls[0].onfocus();controls[0].value='denied';h.get('add-cancel').onclick();
 assert.equal(controls[0].value,'unspecified');assert.equal(h.run('activeEditor'),null);
 controls[2].onfocus();controls[2].value='historical';h.run('clearDraft()');
 assert.equal(controls[2].value,'unspecified');assert.equal(h.calls.length,0);
});
function medicationHarness(){
 const h=editorHarness();
 h.run(`current.snapshot.facts=['a','b'].flatMap(item=>['name','dose','frequency'].map(slot=>({fact_id:item+'-'+slot,item_id:item,field_key:'plan.medications.'+slot,value:{kind:'text',text:slot==='name'?'same name':item+slot},polarity:'affirmed',certainty:'stated',temporal_context:'planned',review_status:'reviewed',evidence:[]})));render();`);
 return h;
}
function openMedication(h){
 const card=h.get('facts').children[0];card.children.find(e=>e.textContent==='编辑整条用药').onclick();
 return {form:h.run('activeEditor.form'),rows:h.run('activeEditor.rows')};
}
test('group editor edits, adds and explicitly removes attributes in one request',async()=>{
 const h=medicationHarness();assert.equal(h.get('facts').children.length,2);
 const {form,rows}=openMedication(h);
 rows.find(r=>r.key.endsWith('.dose')).text.value='changed dose';
 rows.find(r=>r.key.endsWith('.frequency')).keep.checked=false;
 rows.find(r=>r.key.endsWith('.duration')).text.value='new duration';
 h.responses.push({status:200,body:{}},{status:200,body:freshDraft(h)});
 form.onsubmit({preventDefault(){}});await settle();
 const req=JSON.parse(h.calls[0].body);
 assert.equal(h.calls[0].url,'/api/drafts/draft-1/edit-medication');assert.equal(req.item_id,'a');
 assert.equal(req.fields.find(f=>f.field_key.endsWith('.dose')).value.text,'changed dose');
 assert.equal(req.fields.some(f=>f.field_key.endsWith('.frequency')),false);
 assert.equal(req.fields.find(f=>f.field_key.endsWith('.duration')).value.text,'new duration');
 assert.equal(req.fields.some(f=>'item_id' in f||'fact_id' in f),false);
 assert.deepEqual(h.calls.map(c=>c.method),['POST','GET']);
});
test('blank existing attribute is not silently deleted',async()=>{
 const h=medicationHarness(),{form,rows}=openMedication(h);rows[1].text.value='';
 form.onsubmit({preventDefault(){}});await settle();
 assert.equal(h.calls.length,0);assert.match(h.get('status').textContent,/取消保留/);
});
test('whole medication delete sends only stable item identity and version',async()=>{
 const h=medicationHarness();h.responses.push({status:200,body:{}},{status:200,body:freshDraft(h)});
 await h.get('facts').children[1].children.find(e=>e.textContent==='删除整条用药').onclick();
 assert.equal(h.calls[0].url,'/api/drafts/draft-1/delete-medication');
 assert.deepEqual(JSON.parse(h.calls[0].body),{request_id:'request-1',base_revision:2,item_id:'b'});
});
for(const structural of [false,true])test('medication conflict preserves group values with structural change '+structural,async()=>{
 const h=medicationHarness(),{form,rows}=openMedication(h);rows[1].text.value='local dose';
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});form.onsubmit({preventDefault(){}});await settle();
 const fresh=freshDraft(h);if(structural)fresh.snapshot.facts.splice(2,1);else fresh.snapshot.facts[1].value.text='server dose';
 h.responses.push({status:200,body:fresh});await h.get('refresh').onclick();
 assert.equal(rows[1].text.value,'local dose');assert.equal(h.run('activeEditor.save.disabled'),true);
 assert.equal(h.run("activeEditor.notice.children.some(e=>e.tag==='button')"),!structural);
 if(!structural){
  h.run("activeEditor.notice.children.find(e=>e.tag==='button').onclick()");
  h.responses.push({status:200,body:{}},{status:200,body:fresh});form.onsubmit({preventDefault(){}});await settle();
  assert.equal(JSON.parse(h.calls[2].body).fields[1].value.text,'local dose');assert.equal(JSON.parse(h.calls[2].body).base_revision,3);
 }
});
test('medication unknown request locks whole group and retries identical payload',async()=>{
 const h=medicationHarness(),{form}=openMedication(h);h.responses.push(new Error('lost'));
 form.onsubmit({preventDefault(){}});await settle();assert.equal(h.run('activeEditor.controls.every(c=>c.disabled)'),true);
 h.responses.push({status:200,body:{}},{status:200,body:freshDraft(h)});await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);
});
function newMedication(h){
 h.get('create-medication').onclick();
 return {form:h.run('activeEditor.form'),rows:h.run('activeEditor.rows')};
}
test('new medication creates name and supplied attributes in one request without client IDs',async()=>{
 const h=medicationHarness(),{form,rows}=newMedication(h);
 assert.ok(rows.every(r=>r.text.value===''));
 assert.ok(rows.every(r=>Object.values(r.selectors).every(c=>c.value==='unspecified')));
 rows[0].text.value='new medication';rows[1].text.value='specified dose';
 rows[1].selectors.temporal_context.value='planned';
 h.responses.push({status:200,body:{}},{status:200,body:freshDraft(h)});
 form.onsubmit({preventDefault(){}});await settle();
 assert.equal(h.calls[0].url,'/api/drafts/draft-1/create-medication');
 const req=JSON.parse(h.calls[0].body);assert.equal(req.fields.length,2);assert.equal('item_id' in req,false);
 assert.equal(req.fields[1].temporal_context,'planned');assert.equal(h.run('activeEditor'),null);
});
test('new medication requires name, preserves unknown request and clears on cancel',async()=>{
 const h=medicationHarness(),{form,rows}=newMedication(h);rows[1].text.value='dose';
 form.onsubmit({preventDefault(){}});await settle();assert.equal(h.calls.length,0);
 rows[0].text.value='name';h.responses.push(new Error('lost'));
 form.onsubmit({preventDefault(){}});await settle();assert.equal(h.run('activeEditor.controls.every(c=>c.disabled)'),true);
 h.responses.push({status:422,body:{error:{code:'invalid_contract'}}});await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);assert.equal(rows[0].text.value,'name');
 form.children.find(c=>c.textContent==='取消').onclick();assert.equal(h.run('activeEditor'),null);
 assert.equal(h.get('create-medication').disabled,false);
});
test('new medication conflict keeps all inputs and requires explicit review of current list',async()=>{
 const h=medicationHarness(),{form,rows}=newMedication(h);rows[0].text.value='same name';rows[1].text.value='local dose';
 h.responses.push({status:409,body:{error:{code:'stale_revision'}}});form.onsubmit({preventDefault(){}});await settle();
 h.responses.push({status:200,body:freshDraft(h)});await h.get('refresh').onclick();
 assert.equal(rows[1].text.value,'local dose');assert.equal(h.run('activeEditor.save.disabled'),true);
 assert.match(h.run("activeEditor.notice.children.map(c=>c.textContent).join(' ')"),/避免重复新增/);
 h.run("activeEditor.notice.children.find(c=>c.tag==='button').onclick()");
 h.responses.push({status:200,body:{}},{status:200,body:freshDraft(h)});
 form.onsubmit({preventDefault(){}});await settle();assert.equal(JSON.parse(h.calls[2].body).base_revision,3);
});
function undoHarness(){
 const h=medicationHarness();
 h.run("current.medication_delete_undo={delete_request_id:'delete-1',deleted_revision:2,facts:current.snapshot.facts.slice(0,3)};render();");
 return h;
}
test('undo uses server deletion reference and current revision, no client historical facts',async()=>{
 const h=undoHarness();assert.equal(h.get('undo-medication-delete').hidden,false);
 const fresh=freshDraft(h);delete fresh.medication_delete_undo;
 h.responses.push({status:200,body:{}},{status:200,body:fresh});
 await h.get('undo-medication-delete').onclick();
 assert.equal(h.calls[0].url,'/api/drafts/draft-1/undo-medication-delete');
 assert.deepEqual(JSON.parse(h.calls[0].body),{request_id:'request-1',base_revision:2,delete_request_id:'delete-1'});
 assert.equal(h.get('undo-medication-delete').hidden,true);
});
test('undo unknown response retries identical request and does not replay after acknowledgement',async()=>{
 const h=undoHarness();h.responses.push(new Error('lost'));await h.get('undo-medication-delete').onclick();
 h.responses.push({status:200,body:{}},new Error('read lost'));await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);assert.equal(h.run('needsRefresh'),true);
 const fresh=freshDraft(h);delete fresh.medication_delete_undo;h.responses.push({status:200,body:fresh});
 await h.get('refresh').onclick();assert.deepEqual(h.calls.map(c=>c.method),['POST','POST','GET','GET']);
});
test('undo cannot discard local editing and dependency conflict keeps current content',async()=>{
 const h=undoHarness();h.get('add-value').onfocus();h.get('add-value').value='unsaved';
 await h.get('undo-medication-delete').onclick();assert.equal(h.calls.length,0);
 h.get('add-cancel').onclick();h.responses.push({status:409,body:{error:{code:'undo_dependency_changed'}}});
 await h.get('undo-medication-delete').onclick();assert.match(h.get('status').textContent,/不能直接撤销/);
 assert.equal(h.run('current.snapshot.facts.length'),6);
 h.run('clearDraft()');assert.equal(h.get('undo-medication-delete').hidden,true);
});

function qcText(h){const walk=e=>[e.textContent,...e.children.map(walk)].join(' ');return walk(h.get('qc'));}
function completedQC(h){h.run("current.qc={status:'completed',draft_id:current.snapshot.draft_id,revision:2,body_hash:current.snapshot.body_hash,release_bundle_id:current.snapshot.release_bundle_id,required_rules:['f1.source@1','f1.coverage@1','f1.render@1','f1.review@1'],executed_rules:['f1.source@1','f1.coverage@1','f1.render@1','f1.review@1'],findings:[]};render();");}
test('QC incomplete or stale results never show success',()=>{
 const h=editorHarness();assert.match(qcText(h),/尚未完整/);assert.doesNotMatch(qcText(h),/基础检查已完成/);
 completedQC(h);assert.match(qcText(h),/基础检查已完成/);
 for(const change of ["current.qc.status='failed'","current.qc.revision=1","current.qc.executed_rules=[]","current.qc.required_rules=[]"]){completedQC(h);h.run(change+';render();');assert.doesNotMatch(qcText(h),/基础检查已完成/);}
});
test('QC actions navigate without saving or granting review credit',()=>{
 const h=editorHarness();completedQC(h);
 h.run("current.qc.findings=[{rule_id:'f1.review@1',severity:'WARN',status:'open',fact_ids:['a','b'],code:'facts_unreviewed'}];render();");
 assert.match(qcText(h),/尚未核实（2项）/);assert.doesNotMatch(qcText(h),/基础检查已完成/);
 const before=h.run('JSON.stringify(current)');h.get('qc').children[0].children.find(e=>e.tag==='button').onclick();
 assert.equal(h.calls.length,0);assert.equal(h.run('JSON.stringify(current)'),before);
});
test('QC legacy failure and unknown code do not prescribe clinical changes',()=>{
 const h=editorHarness();completedQC(h);
 h.run("current.qc.status='failed';current.qc.findings=[{rule_id:'f1.coverage@1',severity:'BLOCK',status:'open',fact_ids:[]}];render();");
 assert.match(qcText(h),/联系支持/);assert.doesNotMatch(qcText(h),/填写排除理由/);
 completedQC(h);h.run("current.qc.findings=[{rule_id:'new',code:'unknown',severity:'BLOCK',status:'open',fact_ids:[]}];render();");
 assert.match(qcText(h),/进一步确认/);assert.doesNotMatch(qcText(h),/基础检查已完成/);
});

test('draft list is metadata only and never auto-opens a task',async()=>{
 const h=editorHarness();const before=h.run('JSON.stringify(current)');
 h.responses.push({status:200,body:{items:[{draft_id:'other-draft',visit_type:'first',revision:1,expires_at:'2099-01-01'}],next_offset:50}});
 await h.get('list-drafts').onclick();
 assert.equal(h.run('JSON.stringify(current)'),before);assert.equal(h.run('ident'),'draft-1');
 assert.equal(h.get('more-drafts').hidden,false);assert.equal(h.calls.length,1);
 h.run("$('add-value').value='unsaved';");
 await h.get('draft-list').children[0].children.find(e=>e.tag==='button').onclick();
 assert.equal(h.calls.length,1);assert.equal(h.run('ident'),'draft-1');
 h.run('logout();');assert.equal(h.get('draft-list').children.length,0);assert.equal(h.get('more-drafts').hidden,true);
});
test('draft list opens explicit selection through fresh authorized GET',async()=>{
 const h=editorHarness();
 h.responses.push({status:200,body:{items:[{draft_id:'other-draft',visit_type:'follow_up',revision:1,expires_at:'2099-01-01'}],next_offset:null}});
 await h.get('list-drafts').onclick();
 h.responses.push({status:200,body:{revision:1,expires_at:'2099-01-01'}});
 await h.get('draft-list').children[0].children.find(e=>e.tag==='button').onclick();
 assert.equal(h.calls[1].url,'/api/drafts/other-draft');assert.equal(h.calls[1].method,'GET');
 assert.equal(h.run('ident'),'other-draft');
});

test('ASR explicit retry warns and unknown response replays identical request',async()=>{
 const h=harness();h.run("current={revision:0,asr_tasks:[{recording_id:'recording-1',state:'unknown',attempts:1,can_retry:true,can_cancel:true}]};renderASR();");
 const buttons=h.get('asr-tasks').children[0].children.filter(e=>e.tag==='button');
 assert.equal(buttons.length,2);
 h.run("window.confirm=message=>{globalThis.warning=message;return true;}");
 h.responses.push(new Error('lost'));await buttons[0].onclick();
 assert.match(h.run('warning'),/重复计费/);
 const payload=JSON.parse(h.calls[0].body);assert.equal(payload.base_revision,0);assert.equal(payload.action,'retry');assert.equal(payload.acknowledged,true);
 h.responses.push({status:200,body:{status:'accepted'}},{status:200,body:{revision:0,asr_tasks:[]}});
 await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);assert.equal(h.calls[1].url,'/api/drafts/draft-1/resolve-asr');
});
test('ASR decline, unsaved edits and stale task do not silently resubmit',async()=>{
 const h=harness();h.run("current={revision:0,asr_tasks:[{recording_id:'r',state:'unknown',attempts:1,can_retry:true,can_cancel:true}]};renderASR();window.confirm=()=>false;");
 const retry=h.get('asr-tasks').children[0].children.find(e=>e.tag==='button');await retry.onclick();assert.equal(h.calls.length,0);
 h.run('window.confirm=()=>true');h.get('add-value').value='未保存';await retry.onclick();assert.equal(h.calls.length,0);
 h.get('add-value').value='';h.responses.push({status:409,body:{error:{code:'asr_state_changed'}}});await retry.onclick();
 assert.equal(h.run('needsRefresh'),true);await retry.onclick();assert.equal(h.calls.length,1);
 h.run('clearDraft()');assert.equal(h.get('asr-tasks').children.length,0);
});

test('revoked ASR context requires explicit context-free retry confirmation',async()=>{
 const h=harness();h.run("current={revision:1,asr_tasks:[{recording_id:'r',state:'failed',attempts:1,error_code:'asr_context_revoked',can_retry:true,can_cancel:true}]};renderASR();window.confirm=message=>{globalThis.warning=message;return true;};");
 const retry=h.get('asr-tasks').children[0].children.find(e=>e.tag==='button');
 assert.equal(retry.textContent,'不带记忆重新识别');
 h.responses.push({status:200,body:{status:'accepted'}},{status:200,body:{revision:1}});
 await retry.onclick();
 assert.match(h.run('warning'),/不带记忆/);assert.match(h.run('warning'),/重复计费/);
 const payload=JSON.parse(h.calls[0].body);assert.equal(payload.without_memory,true);assert.equal(payload.expected_state,'failed');
});

test('edited medication evidence is labeled provenance rather than support for new value',()=>{
 const h=harness();
 h.run("evidence=()=> '旧剂量';renderMedication([{fact_id:'f',item_id:'m',field_key:'plan.medications.dose',value:{kind:'text',text:'新剂量'},source:'doctor_edited',review_status:'reviewed',polarity:'affirmed',certainty:'stated',temporal_context:'planned',evidence:[{}]}]);");
 const text=h.get('facts').children[0].children.map(e=>e.textContent||'').join('\n');
 assert.match(text,/修订前来源（供追溯，非新值依据）：旧剂量/);
 assert.equal(h.run("evidenceCaption({source:'transcribed'})"),'原文：');
});

test('source revision submits selected target and complete doctor-authored value',async()=>{
 const h=harness();h.run("current={snapshot:{revision:2,facts:[{fact_id:'f',field_key:'chief_complaint',value:{kind:'text',text:'三天'},polarity:'affirmed',certainty:'stated',temporal_context:'current'}]}};evidence=()=> '更正为五天';openSourceRevision($('coverage'),{source_id:'s'},document.createElement('button'));");
 const editor=h.run('activeEditor');const target=editor.controls[0],value=editor.controls[1];
 target.value='f';target.onchange();assert.equal(value.value,'三天');value.value='五天';
 h.responses.push({status:200,body:{}},{status:200,body:{snapshot:{revision:3}}});
 editor.form.onsubmit({preventDefault(){}});await new Promise(resolve=>setImmediate(resolve));
 const payload=JSON.parse(h.calls[0].body);
 assert.equal(h.calls[0].url,'/api/drafts/draft-1/revise-source');assert.equal(payload.fact_id,'f');assert.equal(payload.value.text,'五天');
 assert.equal(payload.polarity,'affirmed');assert.equal(h.run('activeEditor'),null);
});

test('source revision conflict preserves input and requires fresh selection',async()=>{
 const h=harness();h.run("current={snapshot:{revision:2,facts:[{fact_id:'f',field_key:'chief_complaint',value:{kind:'text',text:'三天'},polarity:'affirmed',certainty:'stated',temporal_context:'current'}]}};evidence=()=> '更正为五天';openSourceRevision($('coverage'),{source_id:'s'},document.createElement('button'));");
 const editor=h.run('activeEditor');editor.controls[0].value='f';editor.controls[0].onchange();editor.controls[1].value='五天';
 h.responses.push({status:409,body:{error:{code:'source_span_changed'}}});
 editor.form.onsubmit({preventDefault(){}});await new Promise(resolve=>setImmediate(resolve));
 assert.equal(editor.conflicted,true);assert.equal(editor.controls[1].value,'五天');
 h.responses.push({status:200,body:{snapshot:{revision:3,facts:[]}}});await h.get('refresh').onclick();
 assert.equal(editor.conflicted,true);assert.equal(editor.save.disabled,true);assert.equal(editor.controls[1].value,'五天');
 editor.form.onsubmit({preventDefault(){}});assert.equal(h.calls.length,2);
});

function sourceUndoHarness(){
 const h=harness();
 h.run(`current={snapshot:{revision:4,review_events:[{event_id:'fix-1',kind:'revise_source',evidence:{},fact_reviews:[{fact_id:'f'}]}]},
 confirmation_id:'confirmed-1',source_revision_undos:[{revise_request_id:'fix-1',fact_id:'f',before_fact:{value:{kind:'text',text:'三天'},polarity:'denied',certainty:'suspected',temporal_context:'historical'}}]};
 evidence=()=> '更正为五天';globalThis.target={fact_id:'f',value:{kind:'text',text:'五天'}};renderRevisionSources($('facts'),target);`);
 return h;
}
test('source undo previews restored content and semantics and retries identical unknown request',async()=>{
 const h=sourceUndoHarness();h.run('window.confirm=message=>{globalThis.warning=message;return true;};');
 const button=h.get('facts').children.find(e=>e.tag==='button');
 h.responses.push(new Error('lost'));await button.onclick();
 assert.match(h.run('warning'),/当前：五天/);assert.match(h.run('warning'),/恢复为：三天/);
 assert.match(h.run('warning'),/否定 \/ 疑似 \/ 既往/);assert.match(h.run('warning'),/重新成为未归属/);
 const payload=JSON.parse(h.calls[0].body);
 assert.equal(h.calls[0].url,'/api/drafts/draft-1/undo-source-revision');
 assert.equal(payload.revise_request_id,'fix-1');assert.equal(payload.base_revision,4);assert.equal(payload.expected_confirmation_id,'confirmed-1');
 assert.equal(payload.before_fact,undefined);assert.equal(payload.value,undefined);assert.equal(payload.actor_id,undefined);
 h.responses.push({status:200,body:{}},{status:200,body:{snapshot:{revision:5}}});
 await h.get('retry').onclick();assert.equal(h.calls[0].body,h.calls[1].body);
 assert.equal(h.run('pending'),null);assert.match(h.get('status').textContent,/重新成为未归属/);
});
test('source undo decline and unsaved editor leave the current draft untouched',async()=>{
 const h=sourceUndoHarness();const button=h.get('facts').children.find(e=>e.tag==='button');
 h.run('window.confirm=()=>false;');await button.onclick();assert.equal(h.calls.length,0);
 h.run('window.confirm=()=>true;');h.get('add-value').value='未保存';await button.onclick();assert.equal(h.calls.length,0);
 h.get('add-value').value='';h.run('activeEditor={conflicted:false};');await button.onclick();assert.equal(h.calls.length,0);
});
test('source undo dependency conflict gates resubmission until a fresh read',async()=>{
 const h=sourceUndoHarness();const button=h.get('facts').children.find(e=>e.tag==='button');
 h.responses.push({status:409,body:{error:{code:'source_revision_dependency_changed'}}});await button.onclick();
 assert.equal(h.run('needsRefresh'),true);assert.equal(h.run('pending'),null);assert.match(h.get('status').textContent,/不能直接撤销/);
 await button.onclick();assert.equal(h.calls.length,1);
 h.responses.push({status:200,body:{snapshot:{revision:5,review_events:[]}}});await h.get('refresh').onclick();
 assert.equal(h.run('needsRefresh'),false);assert.equal(h.calls[1].method,'GET');
});
test('undone source relation remains historical and unavailable undo has no button',()=>{
 const h=sourceUndoHarness();
 h.run("current.source_revision_undos=[];current.snapshot.review_events.push({kind:'undo_source_revision',target_event_id:'fix-1'});$('facts').replaceChildren();renderRevisionSources($('facts'),target);");
 assert.match(h.get('facts').children[0].textContent,/已撤销修订的原文（历史记录）/);
 assert.equal(h.get('facts').children.some(e=>e.tag==='button'),false);
});

test('selected disjoint sources submit one manual composition with all exact references',async()=>{
 const h=editorHarness();
 h.run("evidence=ref=>ref.source_id==='s1'?'既往乙病':'既往丙病';current.snapshot.source_coverage=['s1','s2'].map(source_id=>({status:'unassigned',evidence:{source_id}}));render();");
 const coverage=h.get('coverage'),boxes=coverage.children.filter(e=>e.className==='unassigned');
 assert.equal(boxes.length,2);
 for(const box of boxes){const label=box.children.find(e=>e.tag==='label');label.children.find(e=>e.tag==='input').checked=true;}
 const together=coverage.children.find(e=>e.tag==='button');together.onclick();
 const editor=h.run('activeEditor');
 assert.equal(editor.form.children.filter(e=>(e.textContent||'').startsWith('所选原文：')).length,2);
 editor.controls[0].value='a';editor.controls[0].onchange();assert.equal(editor.controls[1].value,'a');
 editor.controls[1].value='甲病；乙病；丙病';
 const latest=JSON.parse(h.run('JSON.stringify(current)'));latest.snapshot.revision=3;latest.snapshot.source_coverage=[];
 h.responses.push({status:200,body:{}},{status:200,body:latest});
 editor.form.onsubmit({preventDefault(){}});await new Promise(resolve=>setImmediate(resolve));
 const payload=JSON.parse(h.calls[0].body);
 assert.deepEqual(payload.evidences,[{source_id:'s1'},{source_id:'s2'}]);assert.equal(payload.evidence,undefined);
 assert.equal(payload.value.text,'甲病；乙病；丙病');assert.equal(payload.fact_id,'a');assert.equal(h.run('activeEditor'),null);
 assert.deepEqual(h.calls.map(c=>c.method),['POST','GET']);
});
test('source selection rejects empty or excessive batches before opening an editor',()=>{
 const h=editorHarness();
 for(const size of [0,17]){
  h.run(`openSourceRevision($('coverage'),Array.from({length:${size}},(_,n)=>({source_id:'s'+n})),document.createElement('button'));`);
  assert.equal(h.run('activeEditor'),null);assert.match(h.get('status').textContent,/1至16/);
 }
 assert.equal(h.calls.length,0);
});
test('multi-source response loss replays the same complete batch',async()=>{
 const h=harness();h.run("current={snapshot:{revision:2,facts:[{fact_id:'f',field_key:'past_history',value:{kind:'text',text:'甲病'},polarity:'affirmed',certainty:'stated',temporal_context:'historical'}]}};evidence=r=>r.source_id;openSourceRevision($('coverage'),[{source_id:'s1'},{source_id:'s2'}],document.createElement('button'));");
 const editor=h.run('activeEditor');editor.controls[0].value='f';editor.controls[0].onchange();editor.controls[1].value='甲乙丙病';
 h.responses.push(new Error('lost'));editor.form.onsubmit({preventDefault(){}});await new Promise(resolve=>setImmediate(resolve));
 assert.equal(editor.controls[1].value,'甲乙丙病');assert.equal(editor.save.disabled,true);
 h.responses.push({status:200,body:{}},{status:200,body:{snapshot:{revision:3}}});await h.get('retry').onclick();
 assert.equal(h.calls[0].body,h.calls[1].body);assert.equal(JSON.parse(h.calls[1].body).evidences.length,2);assert.equal(h.run('activeEditor'),null);
});
test('multi-source historical relation shows every selected source and only one undo action',()=>{
 const h=sourceUndoHarness();
 h.run("current.snapshot.review_events[0].evidences=[{source_id:'first'},{source_id:'last'}];delete current.snapshot.review_events[0].evidence;evidence=r=>r.source_id;$('facts').replaceChildren();renderRevisionSources($('facts'),target);");
 const box=h.get('facts');assert.equal(box.children.filter(e=>e.tag==='button').length,1);
 assert.match(box.children[0].textContent,/first/);assert.match(box.children[1].textContent,/last/);
 h.run("current.snapshot.review_events.push({kind:'undo_source_revision',target_event_id:'fix-1'});current.source_revision_undos=[];$('facts').replaceChildren();renderRevisionSources($('facts'),target);");
 assert.equal(box.children.length,2);assert.ok(box.children.every(e=>e.textContent.includes('已撤销')));
});
