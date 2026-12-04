'use strict';
const $ = id => document.getElementById(id);
let token = '', current = null, session = null, busy = false, dirty = false;
const fieldEditors = new Map();
let vault = null;
const privacy = ScribePrivacy;
let recorder = null, stream = null, audioTimer = null, chunks = [], recordingDraft = null;
let pendingAudio = null;
const retryAudio = el('button', '重试转写');
const discardAudio = el('button', '丢弃录音');
retryAudio.hidden = discardAudio.hidden = true;
$('stop').after(retryAudio, discardAudio);
// Reuse the same key when retrying exactly the same mutation after an uncertain response.
const requests = new Map();
function uuid() {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  if (!crypto.getRandomValues) throw new Error('此浏览器没有可用的安全随机数接口');
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
  const hex = [...bytes].map(x => x.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
}
function message(value) { $('message').textContent = value; }
function hasPendingText() { return !!$('transcript').value.trim(); }
function canLeaveDraft() {
  if (pendingAudio) { message('请先重试转写或丢弃暂存录音，再切换病例'); return false; }
  return !(dirty || hasPendingText()) || window.confirm('放弃尚未保存的字段修改或尚未提交的转写？');
}
async function api(path, options = {}) {
  const safeToken = String(token || '').replace(/[\u200B-\u200D\uFEFF\s]/g, '');
  if (!/^[\x21-\x7E]*$/.test(safeToken)) throw new Error('令牌包含无效字符，请从账号文件重新复制令牌');
  const headers = {Authorization: 'Bearer ' + safeToken, ...(options.headers || {})};
  if (options.body && typeof options.body !== 'string' && !(options.body instanceof Blob)) {
    headers['Content-Type'] = 'application/json'; options.body = JSON.stringify(options.body);
  }
  if (options.method === 'POST' && !(options.body instanceof Blob)) {
    const signature = path + options.body;
    if (!requests.has(signature)) requests.set(signature, uuid());
    headers['Idempotency-Key'] = requests.get(signature);
  }
  const response = await fetch(path, {...options, headers});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '请求失败');
  return data;
}
function buttons() {
  document.querySelectorAll('input,textarea,select').forEach(input => { input.disabled = busy || !!recorder; });
  document.querySelectorAll('button').forEach(b => { b.disabled = busy; });
  if (recorder) document.querySelectorAll('button').forEach(b => { b.disabled = b.id !== 'stop'; });
  $('record').disabled = busy || !session?.asr_enabled || !!recorder || !navigator.mediaDevices;
  $('stop').disabled = !recorder || recorder.state !== 'recording';
  retryAudio.hidden = discardAudio.hidden = !pendingAudio;
  retryAudio.disabled = discardAudio.disabled = busy || !!recorder;
  if (pendingAudio) {
    for (const id of ['record', 'create', 'delete', 'reload', 'extract', 'save', 'confirm', 'copy']) $(id).disabled = true;
  }
  $('copy').disabled = busy || !!recorder || !!pendingAudio || dirty || hasPendingText() || current?.state !== 'confirmed';
  $('confirm').disabled = busy || !!recorder || !!pendingAudio || dirty || hasPendingText() || !current || current.findings.some(f => f.severity === 'blocking');
}
async function run(action) {
  if (busy) return;
  busy = true; buttons();
  try { await action(); } catch (e) { message(e.message); }
  finally { busy = false; buttons(); }
}
function el(tag, content, cls) { const node = document.createElement(tag); node.textContent = content; if (cls) node.className = cls; return node; }
async function list() {
  const data = await api('/api/drafts'); $('drafts').replaceChildren();
  for (const draft of data.drafts) {
    const button = el('button', `${draft.case_label} · ${draft.state === 'confirmed' ? '已确认' : '待审核'}`);
    button.onclick = () => run(async () => {
      if (recorder) throw new Error('请先停止录音');
      if (!canLeaveDraft()) return;
      $('transcript').value = ''; $('privacy-terms').value = ''; $('privacy-output').textContent = ''; show(await api('/api/drafts/' + draft.draft_id)); message('已加载草稿');
    });
    $('drafts').append(button);
  }
}
function changed() { dirty = true; $('reviewed').checked = false; buttons(); }
function fieldEditor(kind, schema, value) {
  const root = document.createElement('div');
  if (kind === 'object') {
    const parts = new Map();
    const labels = {primary:'主诊断',others:'其他诊断（每行一项）',name_as_spoken:'药名',dose:'剂量',frequency:'频次',duration:'疗程'};
    for (const [key, type] of Object.entries(schema || {})) {
      if (key === 'name_normalized') continue;
      const part = fieldEditor(type, {}, value?.[key]);
      const label = el('label', labels[key] || key); label.append(part.root); root.append(label); parts.set(key, part);
    }
    return {root, read:() => Object.fromEntries([...parts].map(([key, part]) => [key, part.read()]))};
  }
  if (kind === 'list[object]') {
    const rows = [], container = document.createElement('div'); root.append(container);
    const add = item => {
      const part = fieldEditor('object', schema, item), row = document.createElement('div'); row.className = 'field';
      const remove = el('button', '移除此药物'); remove.type = 'button';
      const entry = {part,row}; rows.push(entry);
      remove.onclick = () => { rows.splice(rows.indexOf(entry),1); row.remove(); changed(); };
      row.append(part.root, remove); container.append(row);
    };
    for (const item of value || []) add(item);
    const button = el('button', '添加药物'); button.type = 'button'; button.onclick = () => { add({}); changed(); }; root.append(button);
    return {root, read:() => rows.map(entry => entry.part.read())};
  }
  const input = document.createElement('textarea'); input.rows = 2;
  input.value = kind === 'list[text]' ? (value || []).join('\n') : value || '';
  input.oninput = changed; root.append(input);
  return {root, read:() => kind === 'list[text]' ? input.value.split('\n').map(x => x.trim()).filter(Boolean) : input.value};
}
function show(record) {
  current = record; dirty = false;
  $('editor').hidden = false;
  $('draft-title').textContent = record.case_label + ' · 版本 ' + record.revision + (record.state === 'confirmed' ? ' · 已确认' : ' · 待审核');
  $('fields').replaceChildren(); fieldEditors.clear();
  for (const [key, spec] of Object.entries(record.template.fields)) {
    const wrapper = el('div', '', 'field');
    wrapper.append(el('strong', `${spec.label || key}${spec.required ? ' *' : ''}`));
    const field = record.fields[key];
    if (key === 'visit_type') { wrapper.append(el('p', record.fields.visit_type.value === 'follow_up' ? '复诊' : '初诊')); $('fields').append(wrapper); continue; }
    const editor = fieldEditor(spec.type, spec.schema, field?.value); wrapper.append(editor.root);
    editor.initial = JSON.stringify(editor.read()); fieldEditors.set(key, editor);
    const sources = {transcribed:'口述抽取',doctor_edited:'医生填写',selected:'医生点选',picked_local:'医生点选本机方案',template_default:'登记信息'};
    wrapper.append(el('small', (sources[field?.source] || '尚未填写') + (field?.needs_confirmation ? ' · 请核对' : '')));
    $('fields').append(wrapper);
  }
  $('pending').checked = record.pending_results;
  try { $('body').textContent = privacy.restore(record.body_text,vault?.mapping(record.draft_id) || {}) || '补充字段后显示正文'; }
  catch { $('body').textContent = record.body_text; }
  $('reviewed').checked = false;
  $('segments').replaceChildren(...record.segments.map(s => el('p', `第 ${s.seq} 次：${s.text}`)));
  $('findings').replaceChildren();
  for (const f of record.findings) $('findings').append(el('p', `${f.severity === 'blocking' ? '须修正' : '请核对'}：${f.message}`, 'finding ' + f.severity));
  for (const f of record.rejected) $('findings').append(el('p', `未采用 ${f.field || '抽取项'}：${f.reason}`, 'finding'));
  if (record.pending_results) $('findings').append(el('p', '本次有待回报检查。确认仅表示本次草稿已审核，不表示检查已完成。', 'finding'));
  renderPlans();
  $('remember-plan').checked = false;
  buttons();
}
$('connect').onclick = () => run(async () => {
  token = $('token').value.replace(/[\u200B-\u200D\uFEFF\s]/g, '');
  if (!/^[\x21-\x7E]{32,}$/.test(token)) throw new Error('请输入账号文件中的完整令牌（至少 32 个 ASCII 字符）');
  session = await api('/api/session'); $('token').value = '';
  vault = new ScribeVault(JSON.stringify([session.tenant_id,session.doctor_id]));
  $('login').hidden = true; $('workspace').hidden = false;
  if (!crypto.subtle) message('当前是 HTTP 内网访问，本机加密存储不可用；请用 localhost 或 HTTPS。');
  $('identity').textContent = session.doctor_name + ' · ' + session.department;
  $('mode').textContent = session.extractor_mode === 'labeled' ? '当前为本地标注口述模式。请使用“主诉：… 现病史：… 查体：… 诊断：… 处置：…”；不支持自由口述自动分派。' : '可提交医生口述的最终转写。生成后请逐项核对。';
  if (!session.asr_enabled) $('mode').textContent += ' 语音服务未配置，可先粘贴转写或手动填写。';
  await list(); message('已连接');
});
$('logout').onclick = () => { if (!canLeaveDraft()) return; vault?.lock(); location.reload(); };
$('create').onclick = () => run(async () => {
  if (!canLeaveDraft()) return;
  const payload = {case_label:$('case-label').value,visit_type:$('visit-type').value,doc_type:$('doc-type').value};
  if ($('patient-local').value.trim()) payload.patient_ref = await vault.patientRef($('patient-local').value);
  const record = await api('/api/drafts', {method:'POST', body:payload});
  requests.delete('/api/drafts' + JSON.stringify(payload));
  $('patient-local').value = ''; $('privacy-terms').value = ''; $('privacy-output').textContent = '';
  show(record); $('transcript').value = ''; await list(); message('已创建草稿');
});
$('reload').onclick = () => run(async () => { if (dirty && !window.confirm('放弃未保存的修改并重新加载？')) return; show(await api('/api/drafts/' + current.draft_id)); message('已重新加载'); });
$('delete').onclick = () => run(async () => {
  if (!window.confirm('删除此草稿及其转写和修改记录？')) return;
  await api('/api/drafts/' + current.draft_id, {method:'DELETE'});
  if (vault?.key) await vault.deleteMapping(current.draft_id);
  current = null; dirty = false; $('editor').hidden = true; $('transcript').value = ''; await list(); message('已删除草稿');
});
$('extract').onclick = () => run(async () => {
  if (dirty) throw new Error('请先保存字段修改，再提交转写');
  $('ai-state').textContent = 'AI 正在生成…';
  show(await api(`/api/drafts/${current.draft_id}/extract`, {method:'POST', body:{revision:current.revision,text:await preparePrivate($('transcript').value)}}));
  $('ai-state').textContent = '草稿已生成 · 待医生确认'; $('qc-state').textContent = current.findings.some(f=>f.severity==='blocking') ? '发现阻断项，请处理' : '质控通过，可继续审核';
  $('transcript').value = ''; await list(); message('已更新草稿，请核对字段和未采用项');
});
$('save').onclick = () => run(async () => {
  const fields = {};
  for (const [key, editor] of fieldEditors) {
    const value = editor.read();
    if (JSON.stringify(value) !== editor.initial) fields[key] = value;
  }
  show(await api(`/api/drafts/${current.draft_id}/edit`, {method:'POST', body:{revision:current.revision,fields:{...fields,...await preparePrivate(Object.fromEntries(Object.entries(fields).filter(([key])=>!['doctor_signature','department','visit_date'].includes(key))))},pending_results:$('pending').checked}}));
  await list(); message('已保存并重新校验，请审核正文');
});
$('pending').onchange = () => { dirty = true; $('reviewed').checked = false; buttons(); };
$('confirm').onclick = () => run(async () => {
  if (pendingAudio) throw new Error('请先处理暂存录音');
  if (dirty || hasPendingText()) throw new Error('请先保存字段修改并提交或清空待处理转写');
  if (!$('reviewed').checked) throw new Error('请先核对并勾选确认');
  const remember = $('remember-plan').checked;
  if (remember && (!vault?.key || !current.patient_ref)) throw new Error('保存复诊方案需要解锁本机存储，并在新建时绑定本机患者编号');
  const days = Number($('plan-days').value);
  if (remember && (!Number.isInteger(days) || days < 1 || days > 90)) throw new Error('保留期为 1–90 天');
  // Verify local placeholders can be restored before accepting this version.
  privacy.restore(current.body_text, vault?.mapping(current.draft_id) || {});
  show(await api(`/api/drafts/${current.draft_id}/confirm`, {method:'POST', body:{revision:current.revision,reviewed:true}}));
  if (vault?.key && Object.keys(vault.mapping(current.draft_id)).length) await vault.putMapping(current.draft_id, vault.mapping(current.draft_id), current.expires_at*1000);
  if (remember) {
    const plan = current.fields.plan?.value || '';
    const meds = (current.fields.medications?.value || []).map(m=>[m.name_as_spoken,m.dose,m.frequency,m.duration].filter(Boolean).join(' ')).join('；');
    await vault.putPlan({patient_ref:current.patient_ref,plan_text:privacy.restore([plan,meds].filter(Boolean).join('；'),vault.mapping(current.draft_id)),visit_date:current.fields.visit_date.value,source_draft:current.draft_id},days);
    renderPlans();
  }
  await list(); message('当前版本已确认，可以复制正文');
});
$('copy').onclick = () => run(async () => {
  if (pendingAudio) throw new Error('请先处理暂存录音');
  if (dirty || hasPendingText()) throw new Error('请先处理未保存修改和待提交转写，再确认并复制');
  const result = await api(`/api/drafts/${current.draft_id}/export?revision=${current.revision}`);
  const restored = privacy.restore(result.body_text,vault?.mapping(current.draft_id) || {});
  try { await navigator.clipboard.writeText(restored); message('已复制当前确认版本'); }
  catch { $('body').textContent = restored; const range = document.createRange(); range.selectNodeContents($('body')); const selection = window.getSelection(); selection.removeAllRanges(); selection.addRange(range); message('浏览器未允许自动复制，正文已选中，请手动复制'); }
});
$('record').onclick = () => run(async () => {
  if (pendingAudio) throw new Error('请先重试转写或丢弃暂存录音');
  if (dirty) throw new Error('请先保存字段修改');
  if (hasPendingText()) throw new Error('请先提交或清空已有转写，再开始录音');
  stream = await navigator.mediaDevices.getUserMedia({audio:true}); chunks = []; recordingDraft = current.draft_id;
  try { recorder = new MediaRecorder(stream); } catch (e) { stream.getTracks().forEach(t => t.stop()); stream = null; throw e; }
  const active = recorder;
  let recordingFailed = false;
  const release = () => {
    clearTimeout(audioTimer);
    stream?.getTracks().forEach(track => track.stop());
    stream = null; recorder = null;
  };
  active.onerror = () => {
    recordingFailed = true; chunks = []; release();
    message('录音设备发生错误，录音未提交，请重新录制'); buttons();
  };
  active.ondataavailable = event => { if (event.data.size) chunks.push(event.data); };
  active.onstop = async () => {
    release();
    if (recordingFailed) { chunks = []; return; }
    const audio = new Blob(chunks, {type:active.mimeType}); chunks = [];
    if (!audio.size || audio.size > 8000000) { message('录音为空或超过大小限制，请重新录制'); buttons(); return; }
    pendingAudio = {audio, draftId:recordingDraft};
    await run(async () => {
      await transcribePending();
    });
  };
  try { active.start(); } catch (error) { recordingFailed = true; release(); chunks = []; throw error; }
  audioTimer = setTimeout(() => { if (active.state === 'recording') active.stop(); }, 60000); message('正在录音，最多 60 秒；停止后转写');
});
async function transcribePending() {
  if (!pendingAudio || current?.draft_id !== pendingAudio.draftId) throw new Error('暂存录音与当前病例不匹配');
  if (hasPendingText()) throw new Error('请先清空转写输入，重试不会覆盖已有文本');
  const {audio, draftId} = pendingAudio;
  message('正在转写…');
  const result = await api('/api/transcribe', {method:'POST',headers:{'Content-Type':audio.type},body:audio});
  if (current?.draft_id !== draftId) throw new Error('病例已切换，转写未写入当前病例');
  if (typeof result.text !== 'string' || !result.text.trim()) throw new Error('转写结果为空，可重试');
  $('transcript').value = result.text; $('reviewed').checked = false;
  pendingAudio = null; message('转写已返回，请核对后提交抽取');
}
retryAudio.onclick = () => run(transcribePending);
discardAudio.onclick = () => {
  if (busy || !pendingAudio || !window.confirm('丢弃本页暂存的录音？')) return;
  pendingAudio = null; buttons(); message('已丢弃录音');
};
$('stop').onclick = () => { if (recorder?.state === 'recording') recorder.stop(); };
$('transcript').oninput = () => { $('reviewed').checked = false; buttons(); };
window.addEventListener('beforeunload', event => { if (dirty || hasPendingText() || pendingAudio || recorder || busy) { event.preventDefault(); event.returnValue = ''; } });
window.addEventListener('storage', event => {
  if (!vault?.key || (event.key !== null && event.key !== vault.name)) return;
  vault.lock();
  $('body').textContent = current?.body_text || '';
  $('plans').replaceChildren();
  $('reviewed').checked = false;
  $('vault-status').textContent = '其他页面更新了本机数据，已锁定';
  message('请重新解锁本机存储并核对正文');
});

async function preparePrivate(value) {
  const previous = vault?.mapping(current.draft_id) || {};
  let mapping = {...previous};
  const terms = $('privacy-terms').value.split('\n').map(s=>s.trim()).filter(Boolean);
  const masked = privacy.mapValues(value, text => { const result = privacy.mask(text,mapping,terms); mapping=result.mapping; return result.text; });
  if (Object.keys(mapping).length) {
    if (!vault?.key) throw new Error('发现身份信息，请先设置本机口令并解锁，以安全保存回填映射');
    await vault.putMapping(current.draft_id,mapping,current.expires_at*1000);
  }
  return masked;
}
$('privacy-preview').onclick = () => run(async () => { $('privacy-output').textContent = await preparePrivate($('transcript').value); message('请核对去标识预览；遗漏信息可加入遮盖词后再次预览'); });
$('vault-unlock').onclick = () => run(async () => {
  const passphrase = $('vault-pass').value; $('vault-pass').value = '';
  await vault.unlock(passphrase); if(current && !dirty) show(current); $('vault-status').textContent = '已解锁；仅当前浏览器保存加密记录'; renderPlans(); message('本机存储已解锁');
});
$('vault-reset').onclick = () => run(async () => {
  if (!vault?.name) throw new Error('请先连接医生账号');
  if (!window.confirm('重置后将永久删除本浏览器中的复诊方案和身份回填映射，服务器草稿不受影响。确定继续？')) return;
  localStorage.removeItem(vault.name); vault.lock(); $('vault-status').textContent = '本机存储已重置，请用新口令创建'; renderPlans(); message('已重置本机加密存储');
});
$('vault-clear').onclick = () => run(async () => {
  if (!vault?.key) throw new Error('请先解锁本机存储');
  if (!window.confirm('永久删除本机方案和回填映射？包含占位符的已有草稿将无法还原。')) return;
  await vault.clear(); $('vault-status').textContent = '本机记录已清除'; renderPlans(); message('已清除本机加密记录');
});
$('ble-connect').onclick = async () => {
  if (!navigator.bluetooth) { message('当前浏览器不支持 Web Bluetooth；可继续使用录音或键盘 Hub。'); return; }
  try { const device = await navigator.bluetooth.requestDevice({acceptAllDevices:true, optionalServices:[]}); $('ble-state').textContent = '蓝牙已连接 · ' + (device.name || '键盘设备'); message('蓝牙连接成功。建议保持设备电量充足并避免超出范围。'); device.addEventListener('gattserverdisconnected', () => { $('ble-state').textContent='设备已断开'; message('蓝牙设备已断开，可重新连接。'); }); } catch(e) { if (e.name !== 'NotFoundError') message('蓝牙连接失败，请确认设备可发现并重试。'); }
};
$('hub-type').onclick = async () => {
  const text = $('body').textContent.trim(); if (!text || text === '补充字段后显示正文') { message('请先生成并确认正文'); return; }
  try { await navigator.clipboard.writeText(text); message('正文已送入键盘 Hub 剪贴板，请在内网系统聚焦目标输入框后粘贴。'); } catch { message('浏览器未允许访问剪贴板，请使用“复制已确认正文”。'); }
};
function renderPlans() {
  $('plans').replaceChildren();
  if (!current || current.fields.visit_type.value !== 'follow_up') { $('local-history').hidden=true; return; }
  $('local-history').hidden=false;
  if (!vault?.key || !current.patient_ref) { $('plans').append(el('p','若需挑选历史方案，请解锁本机存储，并在创建草稿时填写相同的本机患者编号。也可以直接口述本次完整方案。')); return; }
  const plans = vault.plans(current.patient_ref);
  if (!plans.length) $('plans').append(el('p','本机没有此患者的有效方案，请口述或填写本次完整方案。'));
  for (const plan of plans) {
    const row = document.createElement('div'); row.append(el('p',plan.visit_date),el('pre',plan.plan_text));
    const use = el('button','核对并沿用此方案');
    use.onclick = () => run(async () => {
      if (dirty) throw new Error('请先保存字段修改');
      if (!window.confirm('确认该方案属于当前患者且本次继续使用？这会替换当前处置与用药字段，请同时复核开立检查。')) return;
      const planText = await preparePrivate(plan.plan_text);
      show(await api(`/api/drafts/${current.draft_id}/adopt-plan`,{method:'POST',body:{revision:current.revision,patient_ref:current.patient_ref,record_id:plan.id,plan_text:planText,reviewed:true}}));
      message('已载入本次处置，请核对病情变化和正文后重新确认');
    });
    const remove = el('button','删除本机方案'); remove.onclick = () => run(async()=>{if(window.confirm('删除这份本机方案？')){await vault.deletePlan(plan.id);renderPlans();}});
    row.append(use,remove); $('plans').append(row);
  }
}

$('subscribe').onclick = () => message('订阅中心即将开放：专业版包含 AI 草稿、全部文书模板和团队质控。当前账号可继续使用试用额度。');

$('subscribe').onclick = () => run(async () => { const r = await api('/api/billing/plans'); const plan = r.plans[0]; message(`${plan.name}：${(plan.amount/100).toFixed(2)} 元/月，含 ${plan.points} 点。微信支付${r.wechat_pay_ready?'已配置':'尚未配置商户号'}。`); });
$('referral').onclick = () => run(async () => { const r = await api('/api/referral'); $('referral-info').textContent = `推荐码 ${r.code} · ${r.reward}`; await navigator.clipboard?.writeText(`我在使用临床文书工作台，推荐码：${r.code}`); message('推荐码已生成，可复制分享；好友订阅成功后按规则赠送点数。'); });

$('case-photo').onchange = () => { const f=$('case-photo').files[0]; if(!f)return; $('photo-preview').src=URL.createObjectURL(f); $('photo-preview').hidden=false; $('photo-result').textContent='已选择图片，点击 AI 解析'; };
$('photo-analyze').onclick = () => run(async () => { const f=$('case-photo').files[0]; if(!f) throw new Error('请先选择或拍摄图片'); if(f.size>8000000) throw new Error('图片不能超过 8 MB'); const reader=new FileReader(); const data=await new Promise((res,rej)=>{reader.onload=()=>res(reader.result);reader.onerror=rej;reader.readAsDataURL(f)}); $('photo-result').textContent='AI 正在解析图片…'; try { const r=await api('/api/vision/analyze',{method:'POST',body:{image:data,media_type:f.type}}); $('photo-result').textContent=r.text||'已完成解析，请核对结果'; if(r.text) $('transcript').value += ($('transcript').value?'\n':'')+r.text; } catch(e) { $('photo-result').textContent=e.message; throw e; } });
