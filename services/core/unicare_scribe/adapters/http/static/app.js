'use strict';
const $ = id => document.getElementById(id);
const labels = {chief_complaint:'主诉',present_illness:'现病史',past_history:'既往史',allergy:'过敏史',physical_exam:'查体',auxiliary:'辅助检查','diagnosis.name':'诊断','plan.medications.name':'药品名称','plan.medications.dose':'剂量','plan.medications.route':'给药途径','plan.medications.frequency':'频次','plan.medications.duration':'疗程','plan.tests':'检查计划','plan.procedures':'处置','plan.advice':'建议','plan.follow_up':'随访',smoking_history:'吸烟史',temperature:'体温',blood_pressure:'血压'};
let token='', generation=0, boot=null, current=null, ident='', prepared=null, pending=null, busy=false, needsRefresh=false;
let activeEditor=null;
let nextDraftOffset=null;
const errors={source_revision_dependency_changed:'目标事实或原文已变化，不能直接撤销。请刷新核对当前内容。',source_revision_undo_unavailable:'这次原文修订暂不能撤销，请刷新核对。',source_revision_already_undone:'这次原文修订已撤销，请刷新核对。',source_span_changed:'原文处置状态已变化，请刷新后重新选择。',asr_state_changed:'识别任务已变化，请刷新后重新核对。',asr_retry_unavailable:'原录音已不可重试或次数已用完，请刷新查看状态；需要放弃时请明确操作。',undo_dependency_changed:'原文归属或用药条目已发生变化，不能直接撤销。请刷新核对当前内容，已有修改已保留。',undo_not_available:'这次删除暂不能撤销，请刷新查看当前草稿。',undo_already_applied:'这次删除已撤销，请刷新查看当前草稿。',initial_recovery_unavailable:'当前任务不能手工恢复，请刷新查看最新状态。',unauthorized:'凭证无效或已过期，请重新进入。',forbidden:'当前凭证没有权限。',stale_revision:'草稿已变化，请刷新后重新核对。',qc_not_passed:'检查尚未通过，请处理检查结果。',draft_not_ready:'转写尚未生成可审核草稿。',processing_pending:'仍有处理任务，请稍后刷新。',not_found:'草稿不存在或无权访问。',draft_expired:'草稿已过期，本页内容已清空。',confirmation_expired:'确认已过期，请刷新草稿后重新准备输出。',output_expired:'预览已过期，请重新生成。',confirmation_binding_mismatch:'确认版本不匹配，请刷新后核对。'};
function say(text){$('status').textContent=text;}
function node(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;}
function clearDraft(){$('undo-medication-delete').hidden=true;$('create-medication').disabled=true;resetAdditionSemantics();$('recover-initial').hidden=true;activeEditor=null;lockEditor(false);needsRefresh=false;current=null;prepared=null;ident='';$('draft-id').value='';$('content').hidden=true;for(const id of ['asr-tasks','facts','sources','coverage','qc','body','preview','confirmation','revision','expiry'])$(id).replaceChildren();$('add-value').value='';$('add-notice').replaceChildren();$('confirm').disabled=true;}
function logout(message='已退出并清空本页内容。'){generation++;token='';boot=null;pending=null;clearDraft();$('draft-list').replaceChildren();$('more-drafts').hidden=true;nextDraftOffset=null;$('credential').value='';$('desk').hidden=true;$('login').hidden=false;$('logout').hidden=true;$('retry').hidden=true;say(message);}
async function api(path,method='GET',payload){const epoch=generation;let response;try{response=await fetch(path,{method,headers:{Authorization:'Bearer '+token,...(payload?{'Content-Type':'application/json'}:{})},body:payload?JSON.stringify(payload):undefined,cache:'no-store',credentials:'omit',signal:AbortSignal.timeout(20000)});}catch(e){if(epoch!==generation)throw {obsolete:true};throw {uncertain:method!=='GET',message:method==='GET'?'读取失败，请重新加载草稿。':'网络中断；写操作结果可能已生效，请重试同一请求。'};}
 if(epoch!==generation)throw {obsolete:true};
 if(response.status===401||response.status===403){logout(response.status===401?errors.unauthorized:errors.forbidden);throw {obsolete:true};}
 let data;try{data=await response.json();}catch(e){throw {uncertain:method!=='GET',message:method==='GET'?'读取失败，请重新加载草稿。':'响应无法读取，请重试同一请求。'};}
 if(epoch!==generation)throw {obsolete:true};
 if(!response.ok){const code=data.error?.code;throw {status:response.status,code,uncertain:response.status>=500&&method!=='GET',message:errors[code]||('操作未完成：'+(code||response.status))};}return data;
}
async function action(fn){if(busy)return;busy=true;try{await fn();}catch(e){if(!e.obsolete){if(['stale_revision','source_span_changed','source_revision_dependency_changed','source_revision_already_undone','asr_state_changed','asr_retry_unavailable','confirmation_changed'].includes(e.code)){needsRefresh=true;if(activeEditor){activeEditor.conflicted=true;lockEditor(false);}}if(e.code==='draft_expired'){pending=null;$('retry').hidden=true;clearDraft();}else if(e.code==='output_expired'||e.code==='confirmation_expired'){prepared=null;$('preview').replaceChildren();$('confirm').disabled=true;if(e.code==='confirmation_expired')needsRefresh=true;}say(e.message||'操作未完成，请刷新后核对。');}}finally{busy=false;}}
function mutationAllowed(){if(pending){say('上次写操作的结果未知，请先重试同一请求。');return false;}if(needsRefresh){say('请先重新加载最新草稿，再继续修改或确认。');return false;}return true;}
function hasLocalEdits(){return activeEditor!==null||$('add-value').value.trim()!=='';}
function leaveEditsAllowed(){if(hasLocalEdits()){say('请先保存或取消当前修改，再刷新、切换草稿或确认输出。');return false;}return true;}
function lockEditor(locked){if(activeEditor)for(const control of activeEditor.controls)control.disabled=locked||(control===activeEditor.save&&activeEditor.conflicted);for(const id of ['add-value','add-field','add-save','add-cancel'])$(id).disabled=locked||(activeEditor!==null&&activeEditor.kind!=='add')||(id==='add-save'&&activeEditor?.conflicted===true);for(const control of Object.values(addSemantics))control.disabled=locked||(activeEditor!==null&&activeEditor.kind!=='add');}
function acknowledgeRecovery(editor,onAccept){
 const accept=node('button','已核对当前值，继续编辑');accept.type='button';
 accept.onclick=()=>{if(busy||pending||activeEditor!==editor)return;onAccept();editor.conflicted=false;accept.disabled=true;lockEditor(false);say('已保留你的输入，请核对后保存。');};
 editor.notice.append(accept);
}
function sameEvidence(a,b){return ['draft_id','source_id','source_revision','segment_id','start','end'].every(k=>a[k]===b[k]);}
async function recoverEditor(){
 const editor=activeEditor;
 lockEditor(true);
 try{
  const data=await api('/api/drafts/'+encodeURIComponent(ident));
  current=data;prepared=null;render();needsRefresh=false;
  // Preserve the exact form and its values. Recovery only reads the server.
  if(editor.kind!=='add')$(['exclude','assign','revise'].includes(editor.kind)?'coverage':'facts').append(editor.form);
  editor.notice.replaceChildren();
  editor.conflicted=true;
  if(editor.kind==='revise'){
   editor.notice.append(node('p','已加载最新草稿。请取消并重新选择原文和目标；不会自动将旧修订应用到新内容。'));
  }else if(editor.kind==='add'){
   const existing=data.snapshot?.facts.filter(f=>f.field_key===$('add-field').value)||[];
   editor.notice.append(node('p','当前同字段内容：'+(existing.map(factValue).join('；')||'暂无')));
   editor.notice.append(node('p','请对照最新正文检查是否重复，保留的补充不会自动合并或替换已有事实。'));
   if(data.snapshot)acknowledgeRecovery(editor,()=>{});
  }else if(['exclude','assign'].includes(editor.kind)){
   const unchanged=data.snapshot?.source_coverage?.some(c=>c.status==='unassigned'&&sameEvidence(c.evidence,editor.original));
   const text= data.snapshot ? evidence(editor.original) : null;
   editor.notice.append(node('p','原待处理片段：'+editor.originalText));
   if(unchanged&&text===editor.originalText){
    editor.notice.append(node('p','当前版本仍有相同的未归属片段，请核对本次处理。'));
    acknowledgeRecovery(editor,()=>{});
   }else editor.notice.append(node('p','该片段的来源、范围或归属已变化。输入已保留供查看，请取消后选择当前片段；不会自动处理新范围。'));
  }else if(editor.kind==='new-medication'){
   const ids=[...new Set((data.snapshot?.facts||[]).filter(f=>f.field_key==='plan.medications.name').map(f=>f.item_id))];
   editor.notice.append(node('p','请核对最新用药清单，避免重复新增；你的输入已保留，不会自动合并同名条目。'));
   for(const id of ids)editor.notice.append(node('p',medicationSummary(medicationGroup(id))));
   if(!ids.length)editor.notice.append(node('p','当前暂无用药条目。'));
   if(data.snapshot)acknowledgeRecovery(editor,()=>{});
  }else if(editor.kind==='medication'){
   const latest=data.snapshot?medicationGroup(editor.itemId):[];
   editor.notice.append(node('p','当前用药：'+(latest.length?medicationSummary(latest):'条目已删除')));
   for(const f of latest)editor.notice.append(node('p',labels[f.field_key]+'：'+medicationSemantics(f),'fine'));
   const compatible=latest.length===editor.original.length&&editor.original.every(old=>latest.some(f=>f.fact_id===old.fact_id&&f.field_key===old.field_key&&f.value.kind===old.value.kind));
   if(compatible){editor.notice.append(node('p','你的整组输入已保留。请逐项核对；未改动字段也会按编辑区中的值提交。'));acknowledgeRecovery(editor,()=>{});}
   else editor.notice.append(node('p','用药条目的属性集合或类型已变化。输入保留供查看，请取消后重新编辑，避免遗漏新属性或复活已删除属性。'));
  }else{
   const latest=data.snapshot?.facts.find(f=>f.fact_id===editor.original.fact_id);
   editor.notice.append(node('p','编辑前：'+factValue(editor.original)));
   const compatible=latest&&latest.field_key===editor.original.field_key&&latest.item_id===editor.original.item_id&&latest.value.kind===editor.original.value.kind;
   if(compatible){
    editor.notice.append(node('p','当前版本：'+factValue(latest)+'；属性：'+[latest.polarity,latest.certainty,latest.temporal_context].map(v=>({affirmed:'肯定',denied:'否定',unspecified:'未指明',stated:'明确陈述',suspected:'疑似',rule_out:'待排除',current:'当前',historical:'既往',planned:'计划'}[v]||v||'未指明')).join(' / ')));
    editor.notice.append(node('p','你的文字和属性选择均已保留。请对照当前版本核对编辑区，保存会提交编辑区中的选择。'));
    acknowledgeRecovery(editor,()=>{editor.target=latest;});
   }else editor.notice.append(node('p','原条目已删除或类型改变。已保留你的输入供查看，请取消此修改后选择正确条目；不会自动新增或覆盖其他条目。'));
  }
  say('已读取最新草稿，未提交内容已保留，请核对当前值。');
 }finally{if(activeEditor===editor)lockEditor(false);}
}
function semanticInputs(form,initial={}){
 const selectors={};
 for(const [key,label,values] of [
  ['polarity','肯定或否定',[['unspecified','未指明'],['affirmed','肯定'],['denied','否定']]],
  ['certainty','确定性',[['unspecified','未指明'],['stated','明确陈述'],['suspected','疑似'],['rule_out','待排除']]],
  ['temporal_context','时间',[['unspecified','未指明'],['current','当前'],['historical','既往'],['planned','计划']]]
 ]){
  const select=node('select');select.setAttribute('aria-label',label);
  for(const [value,text] of values){const option=node('option',text);option.value=value;select.append(option);}
  select.value=initial[key]||'unspecified';selectors[key]=select;form.append(node('p',label),select);
 }
 return selectors;
}
function semanticValues(selectors){return Object.fromEntries(Object.entries(selectors).map(([key,control])=>[key,control.value]));}
function openSourceRevision(box,reference,button){
 if(busy||pending||!mutationAllowed()||!leaveEditsAllowed())return;
 const multiple=Array.isArray(reference),references=multiple?reference:[reference];
 if(!references.length||references.length>16){say('请选择1至16个完整未归属片段。');return;}
 const targets=current.snapshot.facts.filter(f=>f.value.kind==='text'&&!f.field_key.startsWith('plan.medications.'));
 if(!targets.length){say('当前没有可修订的普通文本事实。');return;}
 button.disabled=true;
 const form=node('form'),notice=node('div'),target=node('select'),value=node('textarea');
 const blank=node('option','请选择要修订的事实');blank.value='';target.append(blank);target.required=true;
 target.setAttribute('aria-label','修订目标');value.setAttribute('aria-label','修订后的完整内容');value.required=true;value.maxLength=2000;
 for(const f of targets){const option=node('option',(labels[f.field_key]||f.field_key)+'：'+factValue(f));option.value=f.fact_id;target.append(option);}
 for(const ref of references)form.append(node('p','所选原文：'+evidence(ref)));
 form.append(node('p','请明确选择目标并填写完整新内容；系统不会自动判断合并或替换关系。'),target,value);
 const selectors=semanticInputs(form);
 target.onchange=()=>{const f=targets.find(f=>f.fact_id===target.value);if(!f)return;value.value=f.value.text;for(const [key,control] of Object.entries(selectors))control.value=f[key];};
 const save=node('button','已核对原文，保存修订'),cancel=node('button','取消');cancel.type='button';
 const editor={kind:'revise',form,notice,save,conflicted:false,controls:[target,value,...Object.values(selectors),save,cancel]};
 const close=()=>{activeEditor=null;form.remove();button.disabled=false;lockEditor(false);};
 cancel.onclick=()=>{if(!busy&&!pending)close();};form.append(notice,save,cancel);activeEditor=editor;lockEditor(false);
 form.onsubmit=e=>{e.preventDefault();if(editor.conflicted){say('原文或目标可能已变化，请取消后重新选择。');return;}
  if(!target.value||!value.value.trim()){say('请选择目标并填写修订后的完整内容。');return;}
  action(()=>change('revise-source',{...(multiple?{evidences:references}:{evidence:reference}),fact_id:target.value,value:{kind:'text',text:value.value.trim()},...semanticValues(selectors)},close));
 };
 box.append(form);target.focus();
}
function renderRevisionSources(card,f){
 const undone=new Set((current.snapshot.review_events||[]).filter(e=>e.kind==='undo_source_revision').map(e=>e.target_event_id));
 for(const event of current.snapshot.review_events||[]){
  if(event.kind==='revise_source'&&event.fact_reviews.some(r=>r.fact_id===f.fact_id)){
   for(const ref of event.evidences||[event.evidence])card.append(node('p',(undone.has(event.event_id)?'已撤销修订的原文（历史记录）：':'修订所用原文（历史记录）：')+evidence(ref),'fine'));
   const option=(current.source_revision_undos||[]).find(o=>o.revise_request_id===event.event_id&&o.fact_id===f.fact_id);
   if(option){
    const restore=option.before_fact,button=node('button','撤销这次原文修订');button.type='button';
    button.onclick=()=>action(async()=>{
     if(!leaveEditsAllowed()||!mutationAllowed())return;
     const semantics=[restore.polarity,restore.certainty,restore.temporal_context].map(v=>({affirmed:'肯定',denied:'否定',unspecified:'未指明',stated:'明确陈述',suspected:'疑似',rule_out:'待排除',current:'当前',historical:'既往',planned:'计划'}[v]||v)).join(' / ');
     if(!window.confirm('核对后撤销这次原文修订？\n当前：'+factValue(f)+'\n恢复为：'+factValue(restore)+'\n恢复属性：'+semantics+'\n纠正原文将重新成为未归属，需要重新处理；已有输出确认将撤销。'))return;
     await mutate('/api/drafts/'+ident+'/undo-source-revision',{...base(),revise_request_id:option.revise_request_id},async()=>{
      await reload();say('已恢复修订前内容，纠正原文重新成为未归属，请处理后重新准备输出。');
     });
    });card.append(button);
   }
  }
 }
}
function openSourceAssignment(box,reference,button){
 if(busy||pending||!leaveEditsAllowed())return;
 button.disabled=true;
 const form=node('form'),notice=node('div'),field=node('select');
 field.required=true;field.setAttribute('aria-label','归入字段');
 const blank=node('option','请选择归入字段');blank.value='';field.append(blank);
 for(const [key,label] of Object.entries(labels)){
  if(key.startsWith('plan.medications.')&&key!=='plan.medications.name'||key==='temperature')continue;
  const option=node('option',label);option.value=key;field.append(option);
 }
 form.append(node('p','将以下原文逐字归入所选字段，请核对含义后保存：'+evidence(reference)),field);
 const selectors=semanticInputs(form);
 const save=node('button','已核对，保存为事实'),cancel=node('button','取消');cancel.type='button';
 const editor={kind:'assign',original:reference,originalText:evidence(reference),form,notice,save,conflicted:false,controls:[field,...Object.values(selectors),save,cancel]};
 activeEditor=editor;lockEditor(false);form.append(notice,save,cancel);
 const close=()=>{activeEditor=null;form.remove();button.disabled=false;lockEditor(false);};
 cancel.onclick=()=>{if(busy||pending)return;close();};
 form.onsubmit=e=>{e.preventDefault();if(editor.conflicted){say('请刷新并核对当前片段后再整理。');return;}
  if(!field.value){say('请选择原文归入的字段。');return;}
  const repeated=field.value.startsWith('diagnosis.')||field.value.startsWith('plan.medications.')||['plan.tests','plan.procedures'].includes(field.value);
  if(!repeated&&current.snapshot.facts.some(f=>f.field_key===field.value)){say('该字段已有内容，请取消后编辑已有条目，当前操作不会自动合并。');return;}
  action(()=>change('assign-source',{evidence:editor.original,field_key:field.value,...semanticValues(selectors)},close));
 };
 box.append(form);field.focus();
}
const medicationKeys=Object.keys(labels).filter(key=>key.startsWith('plan.medications.'));
function medicationGroup(itemId){return current.snapshot.facts.filter(f=>f.item_id===itemId&&f.field_key.startsWith('plan.medications.'));}
function medicationSummary(group){return group.map(f=>labels[f.field_key]+'：'+factValue(f)).join('；');}
function medicationSemantics(f){return [f.polarity,f.certainty,f.temporal_context].map(v=>({affirmed:'肯定',denied:'否定',unspecified:'未指明',stated:'明确陈述',suspected:'疑似',rule_out:'待排除',current:'当前',historical:'既往',planned:'计划'}[v]||v)).join(' / ');}
function renderMedication(group){
 const card=node('section',undefined,'fact');card.append(node('h3','用药条目'));
 for(const f of group){
  const label=node('label'),check=node('input');check.type='checkbox';check.value=f.fact_id;check.className='fact-check';
  label.append(check,node('span',labels[f.field_key]+' · '+factValue(f)));card.append(label,node('p',(f.review_status==='reviewed'?'已审核':'待审核')+' / '+medicationSemantics(f),'fine'));
  for(const ref of f.evidence)card.append(node('p',evidenceCaption(f)+evidence(ref),'fine'));
 }
 const edit=node('button','编辑整条用药'),remove=node('button','删除整条用药');edit.type=remove.type='button';
 edit.onclick=()=>openMedicationEditor(card,group,edit);
 remove.onclick=()=>action(async()=>{
  if(!leaveEditsAllowed()||!mutationAllowed())return;
  if(window.confirm('删除这整条用药及全部属性？\n'+medicationSummary(group)+'\n原文会保留，相关未归属片段仍需明确处理。'))await change('delete-medication',{item_id:group[0].item_id});
 });
 card.append(edit,remove);$('facts').append(card);
}
function openMedicationEditor(card,group,button){
 if(busy||pending||!leaveEditsAllowed())return;
 button.disabled=true;
 const creating=group.length===0;
 const form=node('form'),notice=node('div'),rows=[],controls=[];
 form.append(node('p',creating?'填写药名及已知属性，一次保存整条用药。未填写的属性不新增；请核对文字和语义。':'一次保存整条用药。已有属性取消“保留”才会删除；未填写的新属性不新增。请同时核对文字与语义。'));
 for(const key of medicationKeys){
  const old=group.find(f=>f.field_key===key),row=node('div'),text=node('input');
  text.setAttribute('aria-label',labels[key]);text.value=old?(old.value.kind==='text'?old.value.text:old.value.decimal):'';
  text.maxLength=old?.value.kind==='quantity'?64:2000;text.required=key==='plan.medications.name';
  row.append(node('p',labels[key]),text);controls.push(text);
  let keep,unit;
  if(old&&key!=='plan.medications.name'){
   keep=node('input');keep.type='checkbox';keep.checked=true;
   const label=node('label');label.append(keep,node('span','保留'+labels[key]));row.append(label);controls.push(keep);
  }
  if(old?.value.kind==='quantity'){unit=node('input');unit.value=old.value.unit;unit.maxLength=32;unit.setAttribute('aria-label',labels[key]+'单位');row.append(unit);controls.push(unit);}
  const details=node('details');details.append(node('summary','肯否、确定性与时间'));
  const selectors=semanticInputs(details,old||{});controls.push(...Object.values(selectors));row.append(details);form.append(row);
  rows.push({key,old,text,keep,unit,selectors});
 }
 const save=node('button','保存整条用药'),cancel=node('button','取消');cancel.type='button';controls.push(save,cancel);
 const editor={kind:creating?'new-medication':'medication',original:group,itemId:group[0]?.item_id,form,notice,save,controls,rows,conflicted:false};
 const close=()=>{activeEditor=null;form.remove();button.disabled=false;lockEditor(false);};
 cancel.onclick=()=>{if(busy||pending)return;close();};
 form.append(notice,save,cancel);activeEditor=editor;lockEditor(false);
 form.onsubmit=e=>{e.preventDefault();if(editor.conflicted){say('请刷新并核对当前用药条目后再保存。');return;}
  const fields=[];
  for(const row of rows){
   if(row.keep&&!row.keep.checked)continue;
   const value=row.text.value.trim();
   if(!value){if(row.old||row.key==='plan.medications.name'){say('请填写'+labels[row.key]+'；删除已有属性请取消保留。');return;}continue;}
   if(row.unit&&!row.unit.value.trim()){say('请填写'+labels[row.key]+'单位。');return;}
   fields.push({field_key:row.key,value:row.unit?{kind:'quantity',decimal:value,unit:row.unit.value.trim()}:{kind:'text',text:value},...semanticValues(row.selectors)});
  }
  action(()=>change(creating?'create-medication':'edit-medication',creating?{fields}:{item_id:editor.itemId,fields},close));
 };
 card.append(form);rows[0].text.focus();
}
function beginAddition(){
 if(activeEditor?.kind==='add')return activeEditor;
 if(busy||pending||activeEditor){say('请先处理当前修改。');return null;}
 const editor={kind:'add',form:$('add-form'),notice:$('add-notice'),save:$('add-save'),conflicted:needsRefresh,controls:[$('add-value'),$('add-field'),...Object.values(addSemantics),$('add-save'),$('add-cancel')]};
 activeEditor=editor;lockEditor(false);return editor;
}
function resetAdditionSemantics(){for(const control of Object.values(addSemantics))control.value='unspecified';}
function clearAddition(){resetAdditionSemantics();activeEditor=null;$('add-value').value='';$('add-notice').replaceChildren();lockEditor(false);}
function base(){const b={request_id:crypto.randomUUID(),base_revision:current.snapshot.revision};if(current.confirmation_id)b.expected_confirmation_id=current.confirmation_id;return b;}
async function reload(){if(!ident)return;prepared=null;$('preview').replaceChildren();$('confirm').disabled=true;const data=await api('/api/drafts/'+encodeURIComponent(ident));current=data;render();needsRefresh=false;}
async function sendPending(){const p=pending;if(!p)return;let result;
 lockEditor(true);try{result=await api(p.path,'POST',p.payload);}catch(e){if(e.obsolete)throw e;if(!e.uncertain){pending=null;$('retry').hidden=true;lockEditor(false);}else $('retry').hidden=false;throw e;}
 pending=null;$('retry').hidden=true;lockEditor(false);
 // The write is acknowledged. A subsequent read failure must never retry it.
 try{await p.done(result);}catch(e){if(e.obsolete||e.code==='draft_expired')throw e;needsRefresh=true;prepared=null;$('preview').replaceChildren();$('confirm').disabled=true;throw {...e,uncertain:false,message:'操作已保存，但最新草稿加载失败。请点击“刷新”重新加载，无需重复提交。'};}
}
async function mutate(path,payload,done){if(!mutationAllowed())return;pending={path,payload,done};await sendPending();}
async function change(op,payload,onSaved){if(hasLocalEdits()&&!onSaved){leaveEditsAllowed();return;}await mutate('/api/drafts/'+ident+'/'+op,{...base(),...payload},async()=>{if(onSaved)onSaved();await reload();say('已保存。请核对更新后的正文与检查结果。');});}
function evidence(ref){const source=current.snapshot.sources.find(s=>s.source_id===ref.source_id&&s.source_revision===ref.source_revision);const segment=source?.segments.find(s=>s.segment_id===ref.segment_id);return segment?Array.from(segment.text).slice(ref.start,ref.end).join(''):'证据不可用';}
function evidenceCaption(f){return f.source==='doctor_edited'?'修订前来源（供追溯，非新值依据）：':'原文：';}
function factValue(f){return f.value.kind==='text'?f.value.text:f.value.decimal+' '+f.value.unit;}
// Presentation only: confirmation authorization remains on the server.
function renderQC(){
 const q=current.qc,s=current.snapshot,box=$('qc');
 const required=['f1.source@1','f1.coverage@1','f1.render@1','f1.review@1',...(s.template_hash?['f1.template@1']:[])];
 const complete=q?.status==='completed'&&q.draft_id===s.draft_id&&q.revision===s.revision&&q.body_hash===s.body_hash&&q.release_bundle_id===s.release_bundle_id&&q.template_hash===s.template_hash&&required.every(r=>q.required_rules?.includes(r)&&q.executed_rules?.includes(r))&&q.required_rules.length===required.length;
 if(!complete)box.append(node('p','基础检查尚未完整通过执行，暂不能确认。请保留当前内容，刷新读取结果；若仍失败，请联系支持，不必重录或删除病历内容。','finding'));
 const messages={
  source_unassigned:['有原文尚未整理','请查看未归属片段，整理为事实；仅对确实不属于本次病历的内容填写排除理由。','coverage','查看未归属原文'],
  facts_unreviewed:['有事实尚未核实','请对照原文核实文字、肯否、确定性和时间，再明确审核勾选项。','facts','查看事实并核实'],
  draft_empty:['尚无病历事实','可先把保留的原文整理为事实，或补充实际已知内容。','coverage','查看保留原文'],
  template_required_missing:['缺少模板必需内容','请补充实际已知内容；未询问或未知不能写成否认。','add-form','前往补充事实'],
  template_max_chars:['内容超过模板长度限制','请检查对应字段，保留临床含义后修订；系统不会自动截断。','facts','查看事实并修订'],
  template_source_not_allowed:['内容来源不符合当前模板','请保留内容并联系支持核对模板要求，不必通过改写来绕过检查。'],
  qc_rule_failed:['系统检查执行失败','请保留当前内容并刷新；若持续失败，请联系支持。无需重新审核或重录。']
 };
 const open=(q?.findings||[]).filter(f=>f.status==='open');
 for(const f of open){
  const legacy={'f1.coverage@1':'source_unassigned','f1.review@1':'facts_unreviewed'};
  const code=f.code||((q.status==='completed'&&q.executed_rules?.includes(f.rule_id))?legacy[f.rule_id]:null);
  const m=messages[code]||['检查项需要进一步确认','请保留当前内容并联系支持核对检查项；系统不会自动修改病历。'];
  const card=node('div',undefined,'finding');
  card.append(node('p',m[0]+(f.fact_ids?.length?'（'+f.fact_ids.length+'项）':'')),node('p',m[1]));
  if(f.field_keys?.length)card.append(node('p','涉及字段：'+f.field_keys.map(k=>labels[k]||k).join('、')));
  if(m[2]){const button=node('button',m[3]);button.type='button';button.onclick=()=>{const target=$(m[2]);const details=target.closest?.('details');if(details)details.open=true;target.setAttribute('tabindex','-1');target.scrollIntoView?.({block:'center'});target.focus();};card.append(button);}
  const detail=node('details');detail.append(node('summary','检查标识'),node('p',f.rule_id+' / '+(f.code||'旧版检查项')));card.append(detail);box.append(card);
 }
 if(complete&&!open.some(f=>['WARN','BLOCK'].includes(f.severity)))box.append(node('p','基础检查已完成；仍需你确认临床内容。'));
}
function renderASR(){
 const box=$('asr-tasks');box.replaceChildren();
 const names={queued:'等待识别',running:'正在识别',result_ready:'已识别，等待接收原文',completed:'原文已接收',unknown:'识别结果未确定',failed:'识别失败',cancelled:'已放弃',expired:'录音已过期'};
 for(const task of current?.asr_tasks||[]){
  const card=node('section');card.append(node('p',(names[task.state]||'状态待核对')+' · 已派发 '+task.attempts+' 次'),node('p','录音标识：'+task.recording_id,'fine'));
  if(task.state==='unknown')card.append(node('p','供应商可能已处理这段录音。系统不会自动再次识别；主动重试可能重复计费。'));
  if(task.state==='unknown'&&!task.can_retry)card.append(node('p','当前不可重试：录音有效期、调用预算或历史记录不满足条件。可刷新核对，或明确放弃此录音。'));
  const withoutMemory=task.error_code==='asr_context_revoked';
  if(withoutMemory)card.append(node('p','旧识别上下文已撤回、过期或无法验证，未再次发送。可明确选择不带记忆重新识别，或放弃录音。'));
  for(const [op,label,allowed] of [['retry',withoutMemory?'不带记忆重新识别':'重新识别原录音',task.can_retry],['cancel','放弃此录音',task.can_cancel]]){
   if(!allowed)continue;
   const button=node('button',label);button.type='button';
   button.onclick=()=>action(async()=>{
    if(!leaveEditsAllowed()||!mutationAllowed())return;
    const warning=op==='retry'?'原调用结果未确定，重试可能重复计费。确认使用原录音再次识别？':'确认放弃这段录音？尚未接收的识别结果将不再写入，原录音会清除；已有草稿内容保留。';
    if(!window.confirm((withoutMemory&&op==='retry'?'本次将不带记忆识别。':'')+warning+'\n录音：'+task.recording_id))return;
    const payload={request_id:crypto.randomUUID(),base_revision:current.snapshot?.revision??current.revision,
     recording_id:task.recording_id,expected_state:task.state,expected_attempts:task.attempts,action:op,acknowledged:true};
    if(withoutMemory&&op==='retry')payload.without_memory=true;
    if(current.confirmation_id)payload.expected_confirmation_id=current.confirmation_id;
    await mutate('/api/drafts/'+ident+'/resolve-asr',payload,async()=>{await reload();say(op==='retry'?'已提交重新识别，请稍后刷新状态。':'已放弃此录音，请核对剩余内容。');});
   });card.append(button);
  }
  box.append(card);
 }
}
function render(){renderASR();const s=current?.snapshot;$('undo-medication-delete').hidden=!s||!current.medication_delete_undo;$('content').hidden=false;$('revision').textContent='版本 '+(s?.revision||current.revision);$('expiry').textContent='到期 '+new Date(s?.expires_at||current.expires_at).toLocaleString();for(const id of ['facts','sources','coverage','qc','preview','confirmation'])$(id).replaceChildren();$('confirm').disabled=true;$('body').textContent=s?.body||'等待可信网关提交转写并完成处理。';$('create-medication').disabled=!s;$('review').disabled=!s;$('prepare').disabled=!s||!boot.devices.length;$('add-form').hidden=!s;$('recover-initial').hidden=!!s||!current.initial_recovery?.available;
 if(!s){
  for(const source of current.initial_recovery?.sources||[])for(const segment of source.segments)$('sources').append(node('p',segment.text,'source'));
  if(current.initial_recovery?.available)$('body').textContent='自动整理未成功，原文已保存。可从原文手工整理，无需重新口述；恢复后仍需处理来源和必需检查。';
  return;
 }
 const shownMedications=new Set();
 for(const f of s.facts){if(f.field_key.startsWith('plan.medications.')){if(!shownMedications.has(f.item_id)){shownMedications.add(f.item_id);renderMedication(medicationGroup(f.item_id));}continue;}const card=node('div',undefined,'fact');const label=node('label');const check=node('input');check.type='checkbox';check.value=f.fact_id;check.className='fact-check';label.append(check,node('span',(labels[f.field_key]||f.field_key)+' · '+factValue(f)));card.append(label,node('p',[f.review_status==='reviewed'?'已审核':'待审核',...([f.polarity,f.certainty,f.temporal_context].map(v=>({affirmed:'肯定',denied:'否定',unspecified:'未指明',stated:'明确陈述',suspected:'疑似',rule_out:'待排除',current:'当前',historical:'既往',planned:'计划'}[v]||v)))].join(' / '),'fine'));for(const e of f.evidence)card.append(node('p',evidenceCaption(f)+evidence(e),'fine'));if(!f.evidence.length)card.append(node('p','医生补充或修订；请核对上下文。','fine'));
 renderRevisionSources(card,f);
 const edit=node('button','修改');edit.type='button';edit.onclick=()=>{if(busy||pending||!leaveEditsAllowed())return;edit.disabled=true;const form=node('form');const text=node('textarea');text.value=f.value.kind==='text'?f.value.text:f.value.decimal;text.maxLength=f.value.kind==='text'?2000:64;text.required=true;text.setAttribute('aria-label','修改'+(labels[f.field_key]||f.field_key));form.append(text);let unit;if(f.value.kind==='quantity'){unit=node('input');unit.value=f.value.unit;unit.required=true;unit.maxLength=32;unit.setAttribute('aria-label','单位');form.append(unit);}const selectors=semanticInputs(form,f);form.append(node('p','修改文字后，请一并核对肯否、确定性和时间；系统不会自动推断或改写这些含义。','fine'));const notice=node('div');form.append(notice);const save=node('button','保存修订');const cancel=node('button','取消');cancel.type='button';cancel.onclick=()=>{if(busy||pending)return;activeEditor=null;form.remove();edit.disabled=false;lockEditor(false);};form.append(save,cancel);const editor={kind:'fact',original:f,target:f,form,notice,save,conflicted:false,controls:[text,...(unit?[unit]:[]),...Object.values(selectors),save,cancel]};activeEditor=editor;lockEditor(false);form.onsubmit=e=>{e.preventDefault();if(editor.conflicted){say('请刷新并核对当前值后再保存。');return;}const f=editor.target;action(()=>change('edit',{edits:[{op:'replace',fact_id:f.fact_id,item_id:f.item_id,replacement:{field_key:f.field_key,item_id:f.item_id,value:unit?{kind:'quantity',decimal:text.value.trim(),unit:unit.value.trim()}:{kind:'text',text:text.value.trim()},...semanticValues(selectors)}}]},()=>{activeEditor=null;lockEditor(false);form.remove();edit.disabled=false;}));};card.append(form);text.focus();};
 const remove=node('button','删除此项');remove.type='button';remove.onclick=()=>action(async()=>{if(window.confirm('删除此事实并重新检查草稿？'))await change('edit',{edits:[{op:'remove',fact_id:f.fact_id,item_id:f.item_id}]});});card.append(edit,remove);$('facts').append(card);}
 for(const source of s.sources)for(const segment of source.segments)$('sources').append(node('p',segment.text,'source'));
 const sourceSelections=[];
 for(const c of s.source_coverage||[]){
  if(c.status!=='unassigned')continue;
  const box=node('div',undefined,'unassigned');box.append(node('p','未归属：'+evidence(c.evidence)));
  const selection=node('input');selection.type='checkbox';selection.setAttribute('aria-label','选择此片段用于联合修订');
  const selectionLabel=node('label');selectionLabel.append(selection,node('span','选择用于联合修订'));box.append(selectionLabel);
  sourceSelections.push({check:selection,evidence:c.evidence});
  const assign=node('button','整理为事实');assign.type='button';assign.onclick=()=>openSourceAssignment(box,c.evidence,assign);box.append(assign);
  const revise=node('button','用于修订已有事实');revise.type='button';revise.onclick=()=>openSourceRevision(box,c.evidence,revise);box.append(revise);
  const open=node('button','填写排除理由');open.type='button';box.append(open);
  open.onclick=()=>{
   if(busy||pending||!leaveEditsAllowed())return;
   open.disabled=true;
   const form=node('form'),reason=node('input'),notice=node('div');
   reason.placeholder='排除理由（如非本次病历内容）';reason.setAttribute('aria-label','排除理由');reason.required=true;reason.maxLength=500;
   const save=node('button','明确排除此片段'),cancel=node('button','取消');cancel.type='button';
   const editor={kind:'exclude',original:c.evidence,originalText:evidence(c.evidence),form,notice,save,conflicted:false,controls:[reason,save,cancel]};
   activeEditor=editor;lockEditor(false);
   cancel.onclick=()=>{if(busy||pending)return;activeEditor=null;form.remove();open.disabled=false;lockEditor(false);};
   form.append(reason,notice,save,cancel);
   form.onsubmit=e=>{e.preventDefault();if(editor.conflicted){say('请刷新并核对当前片段后再排除。');return;}action(()=>change('exclude',{evidence:editor.original,reason:reason.value.trim()},()=>{activeEditor=null;form.remove();open.disabled=false;lockEditor(false);}));};
   box.append(form);reason.focus();
  };
  $('coverage').append(box);
 }
 if(sourceSelections.length>1){
  const together=node('button','将选中原文用于一次修订');together.type='button';
  together.onclick=()=>openSourceRevision($('coverage'),sourceSelections.filter(x=>x.check.checked).map(x=>x.evidence),together);
  $('coverage').append(together);
 }
 renderQC();
 if(current.confirmation_id)$('confirmation').textContent='此版本已有确认记录。尚未执行设备输入。';
}
async function listDrafts(offset=0){
 const result=await api('/api/drafts?offset='+offset);
 $('draft-list').replaceChildren();nextDraftOffset=result.next_offset;$('more-drafts').hidden=nextDraftOffset===null;
 if(!result.items.length)$('draft-list').append(node('p','当前没有有效草稿。'));
 for(const draft of result.items){
  const card=node('div',undefined,'fact');
  card.append(node('p',(draft.visit_type==='first'?'初诊':'复诊')+' · 到期 '+new Date(draft.expires_at).toLocaleString()+' · 版本 '+draft.revision));
  const open=node('button','打开草稿 '+draft.draft_id.slice(0,8));open.type='button';
  open.onclick=()=>action(async()=>{if(!mutationAllowed()||!leaveEditsAllowed())return;if(ident===draft.draft_id){say('这份草稿已打开。');return;}clearDraft();ident=draft.draft_id;$('draft-id').value=ident;await reload();say('已打开所选草稿，请核对任务后继续。');});
  card.append(open);$('draft-list').append(card);
 }
}
$('list-drafts').onclick=()=>action(()=>listDrafts());
$('more-drafts').onclick=()=>action(()=>nextDraftOffset===null?undefined:listDrafts(nextDraftOffset));
$('login-form').onsubmit=e=>{e.preventDefault();action(async()=>{generation++;token=$('credential').value.trim();$('credential').value='';boot=await api('/api/bootstrap');$('device').replaceChildren();for(const d of boot.devices){const o=node('option',d.id+' · '+d.host_profile);o.value=d.id;$('device').append(o);}$('login').hidden=true;$('desk').hidden=false;$('logout').hidden=false;say('已连接。录音上传与设备输入尚未接通。');});};
$('logout').onclick=()=>logout();
$('open-form').onsubmit=e=>{e.preventDefault();action(async()=>{if(!mutationAllowed()||!leaveEditsAllowed())return;const value=$('draft-id').value.trim();clearDraft();ident=value;$('draft-id').value=value;await reload();say('已读取当前草稿。');});};
$('create-form').onsubmit=e=>{e.preventDefault();action(()=>{if(!leaveEditsAllowed())return;return mutate('/api/drafts',{request_id:crypto.randomUUID(),template_ref:boot.templates[0],visit_type:$('visit').value},async result=>{clearDraft();ident=result.draft_id;$('draft-id').value=ident;await reload();say('草稿已创建，等待转写入库。');});});};
$('refresh').onclick=()=>action(async()=>{if(pending){say('上次写操作的结果未知，请先重试同一请求。');return;}if(activeEditor?.conflicted){await recoverEditor();return;}if(!leaveEditsAllowed())return;await reload();say('已读取最新草稿，请核对正文。');});
$('retry').onclick=()=>action(sendPending);
$('recover-initial').onclick=()=>action(async()=>{
 if(!leaveEditsAllowed()||!current?.initial_recovery?.available)return;
 await mutate('/api/drafts/'+ident+'/recover-initial',{request_id:crypto.randomUUID(),base_revision:current.revision},async()=>{
  await reload();say('已保留原文并进入手工整理。请补充事实并明确处理未归属片段；尚不能确认输出。');
 });
});
$('review').onclick=()=>action(async()=>{const ids=Array.from(document.querySelectorAll('.fact-check:checked')).map(e=>e.value);if(!ids.length){say('请先勾选已核实的事实。');return;}await change('review',{fact_ids:ids});});
for(const [key,label] of Object.entries(labels)){if(key.startsWith('plan.medications.')&&key!=='plan.medications.name'||key==='temperature')continue;const o=node('option',label);o.value=key;$('add-field').append(o);}
const addSemantics=semanticInputs($('add-semantics'));
for(const control of Object.values(addSemantics)){control.onfocus=beginAddition;control.onchange=beginAddition;}
$('undo-medication-delete').onclick=()=>action(async()=>{
 if(!leaveEditsAllowed()||!mutationAllowed()||!current?.medication_delete_undo)return;
 const undo=current.medication_delete_undo;
 if(!window.confirm('撤销删除并恢复以下用药？\n'+medicationSummary(undo.facts)+'\n系统将检查后续修改是否冲突，不回退其他内容。'))return;
 await mutate('/api/drafts/'+ident+'/undo-medication-delete',{...base(),delete_request_id:undo.delete_request_id},async()=>{
  await reload();say('已撤销用药删除，请核对恢复的条目及检查结果。');
 });
});
$('create-medication').onclick=()=>{if(!current?.snapshot)return;openMedicationEditor($('facts'),[],$('create-medication'));};
$('add-value').onfocus=beginAddition;
$('add-field').onfocus=beginAddition;
$('add-field').onchange=()=>{if(activeEditor?.kind==='add'&&activeEditor.conflicted)$('add-notice').replaceChildren();};
$('add-cancel').onclick=()=>{if(busy||pending)return;if(activeEditor&&activeEditor.kind!=='add')return;clearAddition();};
$('add-form').onsubmit=e=>{e.preventDefault();const editor=beginAddition();if(!editor)return;action(()=>{
 if(editor.conflicted){say('请刷新并核对当前正文后再补充。');return;}
 return change('add',{facts:[{field_key:$('add-field').value,item_id:null,value:{kind:'text',text:$('add-value').value.trim()},...semanticValues(addSemantics)}]},clearAddition);
});};
$('prepare').onclick=()=>action(()=>{if(!leaveEditsAllowed())return;return mutate('/api/drafts/'+ident+'/prepare',{request_id:crypto.randomUUID(),revision:current.snapshot.revision,device_id:$('device').value,field_keys:[...new Set(current.snapshot.facts.map(f=>f.field_key))]},async result=>{prepared=result;$('preview').textContent=result.final_utf8;$('confirm').disabled=false;say('请核对下方实际输出正文，再明确确认。');});});
$('confirm').onclick=()=>action(async()=>{if(!leaveEditsAllowed()||!prepared)return;const payload={request_id:crypto.randomUUID(),revision:current.snapshot.revision,body_hash:current.snapshot.body_hash,prepared_output_id:prepared.prepared_output_id,qc_run_id:current.qc.qc_run_id,resolutions:[]};if(current.confirmation_id)payload.expected_confirmation_id=current.confirmation_id;await mutate('/api/drafts/'+ident+'/confirm',payload,async()=>{await reload();say('当前版本已确认。设备输入尚未接通，未写入 HIS。');});});
$('mic').onclick=()=>action(async()=>{let stream;try{stream=await navigator.mediaDevices.getUserMedia({audio:true});say('麦克风已授权并可打开；未录制、未上传音频。');}catch(e){say('无法打开麦克风，请检查浏览器权限及设备。');}finally{stream?.getTracks().forEach(t=>t.stop());}});
setInterval(()=>{if(!token)return;const now=Date.now();if(boot&&Date.parse(boot.expires_at)<=now){logout('凭证已过期，本页内容已清空。');return;}const expiry=current?.snapshot?.expires_at||current?.expires_at;if(expiry&&Date.parse(expiry)<=now){generation++;pending=null;$('retry').hidden=true;clearDraft();say('草稿已过期，本页内容已清空。');}if(prepared&&Date.parse(prepared.expires_at)<=now){prepared=null;$('preview').replaceChildren();$('confirm').disabled=true;}},1000);
window.addEventListener('beforeunload',e=>{if(hasLocalEdits()){e.preventDefault();e.returnValue='';}});
window.addEventListener('pagehide',()=>logout(''));
