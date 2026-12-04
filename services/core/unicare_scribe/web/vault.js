/* Encrypted browser-only storage, scoped by hospital + doctor. No network calls. */
(function(root) {
  'use strict';
  function uuid() {
    if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
    if (!crypto.getRandomValues) throw new Error('此浏览器没有可用的安全随机数接口');
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64; bytes[8] = (bytes[8] & 63) | 128;
    const hex = [...bytes].map(x => x.toString(16).padStart(2, '0')).join('');
    return `${hex.slice(0,8)}-${hex.slice(8,12)}-${hex.slice(12,16)}-${hex.slice(16,20)}-${hex.slice(20)}`;
  }
  const encode = value => new TextEncoder().encode(value);
  const b64 = bytes => { const view = new Uint8Array(bytes); let out = ''; for (let i=0;i<view.length;i+=8192) out += String.fromCharCode(...view.subarray(i,i+8192)); return btoa(out); };
  const unb64 = value => Uint8Array.from(atob(value), ch => ch.charCodeAt(0));
  class Vault {
    constructor(scope, storage = localStorage, locks = navigator.locks) {
      this.scope = scope; this.storage = storage; this.locks = locks; this.key = null;
      this.owner = uuid();
    }
    async unlock(passphrase) {
      if (!crypto.subtle) throw new Error('本机加密存储需要安全连接：本机请使用 http://localhost:8082；内网访问请通过 HTTPS。当前 HTTP 内网地址不能安全保存口令和复诊记录。');
      if (passphrase.length < 12) throw new Error('本机口令至少 12 个字符，请妥善保管；遗忘后无法恢复');
      const hash = await crypto.subtle.digest('SHA-256', encode(this.scope));
      this.name = 'scribe.vault.' + [...new Uint8Array(hash)].map(x => x.toString(16).padStart(2,'0')).join('');
      const raw = this.storage.getItem(this.name), envelope = raw ? JSON.parse(raw) : null;
      const salt = envelope ? unb64(envelope.salt) : crypto.getRandomValues(new Uint8Array(16));
      const material = await crypto.subtle.importKey('raw', encode(passphrase), 'PBKDF2', false, ['deriveBits']);
      const bits = await crypto.subtle.deriveBits({name:'PBKDF2',salt,iterations:210000,hash:'SHA-256'}, material, 512);
      const key = await crypto.subtle.importKey('raw', bits.slice(0,32), 'AES-GCM', false, ['encrypt','decrypt']);
      let data = {plans:[], mappings:{}};
      try {
        if (envelope) {
          if (envelope.version !== 1) throw new Error('version');
          const plain = await crypto.subtle.decrypt({name:'AES-GCM',iv:unb64(envelope.iv),additionalData:encode(this.scope)},key,unb64(envelope.cipher));
          data = JSON.parse(new TextDecoder().decode(plain));
        }
      } catch { throw new Error('本机口令不正确或加密数据损坏；现有数据未被覆盖'); }
      this.key = key; this.hmac = await crypto.subtle.importKey('raw',bits.slice(32),{name:'HMAC',hash:'SHA-256'},false,['sign']);
      this.data = data; this.salt = salt; this.baseline = raw;
      try { await this.change(() => {}); } catch(e) { this.lock(); throw e; }
    }
    lock() { this.key = null; this.hmac = null; this.data = null; }
    async requestLock(fn) {
      if (this.locks?.request) return this.locks.request(this.name, fn);
      const lockName = this.name + '.lock';
      const deadline = Date.now() + 5000;
      while (Date.now() < deadline) {
        const now = Date.now();
        let current = null;
        try { current = JSON.parse(this.storage.getItem(lockName) || 'null'); } catch { current = null; }
        if (!current || current.expires_at <= now || current.owner === this.owner) {
          const lease = {owner: this.owner, expires_at: now + 8000};
          this.storage.setItem(lockName, JSON.stringify(lease));
          let confirmed = null;
          try { confirmed = JSON.parse(this.storage.getItem(lockName) || 'null'); } catch { confirmed = null; }
          if (confirmed?.owner === this.owner) {
            try { return await fn(); } finally {
              let held = null;
              try { held = JSON.parse(this.storage.getItem(lockName) || 'null'); } catch { held = null; }
              if (held?.owner === this.owner) this.storage.removeItem(lockName);
            }
          }
        }
        await new Promise(resolve => setTimeout(resolve, 30));
      }
      throw new Error('本机存储正被其他页面使用，请关闭其他工作台页面后重试');
    }
    assertCurrent() {
      if (!this.key) throw new Error('请先解锁本机加密存储');
      if (this.storage.getItem(this.name) !== this.baseline) {
        this.lock();
        throw new Error('本机数据已在其他页面更新或删除，请重新解锁');
      }
    }
    async change(fn) {
      if (!this.key) throw new Error('请先解锁本机加密存储');
      return this.requestLock(async () => {
        if (this.storage.getItem(this.name) !== this.baseline) throw new Error('另一页面更新了本机数据，请重新解锁后重试');
        const data = structuredClone(this.data), now = Date.now();
        data.plans = data.plans.filter(p => p.expires_at > now);
        for (const [id,m] of Object.entries(data.mappings)) if (m.expires_at <= now) delete data.mappings[id];
        fn(data);
        const iv = crypto.getRandomValues(new Uint8Array(12));
        const cipher = await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:encode(this.scope)},this.key,encode(JSON.stringify(data)));
        const raw = JSON.stringify({version:1,salt:b64(this.salt),iv:b64(iv),cipher:b64(cipher)});
        this.storage.setItem(this.name,raw); this.data = data; this.baseline = raw;
      });
    }
    async patientRef(identifier) {
      if (!this.key || !identifier.trim()) throw new Error('请先解锁并填写本机患者编号');
      this.assertCurrent();
      const signature = await crypto.subtle.sign('HMAC',this.hmac,encode(identifier.trim()));
      return [...new Uint8Array(signature)].map(x=>x.toString(16).padStart(2,'0')).join('');
    }
    mapping(id) { if (!this.key) return {}; this.assertCurrent(); const item = this.data?.mappings[id]; return item?.expires_at > Date.now() ? {...item.values} : {}; }
    async putMapping(id, values, expires) { await this.change(data => { data.mappings[id] = {values,expires_at:expires}; }); }
    async deleteMapping(id) { await this.change(data => { delete data.mappings[id]; }); }
    plans(patientRef) { if (!this.key) return []; this.assertCurrent(); return structuredClone(this.data.plans.filter(p=>p.patient_ref === patientRef && p.expires_at > Date.now()).sort((a,b)=>b.saved_at-a.saved_at)); }
    async putPlan(plan, days=90) {
      if (!Number.isInteger(days) || days < 1 || days > 90) throw new Error('保留期为 1–90 天');
      await this.change(data => {
        data.plans = data.plans.filter(p=>p.source_draft !== plan.source_draft);
        data.plans.push({...plan,id:uuid(),saved_at:Date.now(),expires_at:Date.now()+days*86400000});
        data.plans = data.plans.slice(-200);
      });
    }
    async deletePlan(id) { await this.change(data=>{data.plans=data.plans.filter(p=>p.id!==id);}); }
    async clear() { if (!this.key) throw new Error('请先解锁'); await this.requestLock(async()=>{ if (this.storage.getItem(this.name)!==this.baseline) throw new Error('另一页面已更新，请重新解锁'); this.storage.removeItem(this.name); this.lock(); }); }
  }
  root.ScribeVault = Vault;
  if (typeof module !== 'undefined') module.exports = Vault;
})(globalThis);
