/* Deterministic identifiers + explicit doctor-supplied terms. Not full anonymization. */
(function(root) {
  'use strict';
  const tokenPattern = /<PHI_[A-P]{24}>/g;
  const detectors = [
    /(?<!\d)1[3-9]\d{9}(?!\d)/g,
    /(?<!\d)\d{17}[\dXx](?![0-9xX])/g,
    /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g,
    /(?:姓名|患者姓名)\s*[：:]\s*([\u4e00-\u9fff·]{2,20}|[A-Za-z][A-Za-z .-]{1,60})/g,
    /(?:身份证号?|就诊卡号|医保号|住址|家庭地址)\s*[：:]\s*([^\s，。；,;<>]{2,100})/g,
  ];
  function token() {
    return '<PHI_' + [...crypto.getRandomValues(new Uint8Array(12))].map(b => String.fromCharCode(65 + (b >> 4), 65 + (b & 15))).join('') + '>';
  }
  function mask(text, mapping = {}, terms = []) {
    const next = {...mapping};
    const known = new Map(Object.entries(next).map(([key, value]) => [value, key]));
    const values = new Set(terms.map(s => s.trim()).filter(Boolean));
    for (const detector of detectors) for (const match of text.matchAll(detector)) values.add(match[1] || match[0]);
    // Also mask previously registered names when they occur without a label.
    for (const value of known.keys()) values.add(value);
    for (const value of values) {
      if (value.length < 2 || value.length > 200) throw new Error('手动遮盖词须为 2–200 字');
      if (!known.has(value)) { let key; do { key = token(); } while (key in next || text.includes(key)); known.set(value, key); next[key] = value; }
    }
    // Single pass, longest match first. Never remask an existing placeholder.
    const escaped = [...values].sort((a,b) => b.length-a.length).map(v => v.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    const pattern = new RegExp(tokenPattern.source + (escaped.length ? '|' + escaped.join('|') : ''), 'g');
    const masked = text.replace(pattern, part => /^<PHI_/.test(part) ? part : known.get(part));
    return {text:masked, mapping:next};
  }
  function restore(text, mapping = {}) {
    return text.replace(tokenPattern, key => { if (!(key in mapping)) throw new Error('本机映射缺失或已过期，不能还原此正文；请重新核对并去标识'); return mapping[key]; });
  }
  function mapValues(value, fn) {
    if (typeof value === 'string') return fn(value);
    if (Array.isArray(value)) return value.map(item => mapValues(item, fn));
    if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key,item]) => [key,mapValues(item,fn)]));
    return value;
  }
  const api = {mask, restore, mapValues, hasTokens:text => /<PHI_[A-P]{24}>/.test(text)};
  root.ScribePrivacy = api;
  if (typeof module !== 'undefined') module.exports = api;
})(globalThis);
