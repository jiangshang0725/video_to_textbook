/* ============================================================================
   videotb · 前端（原生 JS，无构建步骤）
   ========================================================================== */
'use strict';

/* ---------------------------------------------------------------- 状态 */
const state = {
  settings: {},
  workspaces: [],
  current: null,          // 当前工作区名
  ws: null,               // 当前工作区详情
  frames: [],
  mdName: '',
  mdText: '',
  action: 'full',
  job: null,
  cursor: 0,
  es: null,
  theme: localStorage.getItem('videotb-theme') || 'dark',
  galleryIndex: 0,
  templates: [],
  presets: [],
  lastPreset: localStorage.getItem('videotb-last-preset') || '',
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

/* 由 /api/templates 填充，供报告卡片使用 */
let PRESETS = [];

const STAGES = ['audio', 'transcribe', 'frames', 'rough', 'markdown', 'report'];
const STAGE_LABEL = {
  prepare: '准备', audio: '提取音频', transcribe: '语音转写', frames: '抽取截图',
  rough: '生成粗稿', markdown: '教材初稿', done: '完成',
};

/* ---------------------------------------------------------------- 工具 */
async function api(path, options = {}) {
  const opts = { headers: { 'Content-Type': 'application/json' }, ...options };
  if (opts.body && typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
  const res = await fetch(path, opts);
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) {
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.text();
}

function toast(msg, kind = '') {
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $('#toasts').appendChild(el);
  setTimeout(() => {
    el.style.transition = 'opacity .25s, transform .25s';
    el.style.opacity = '0';
    el.style.transform = 'translateY(6px)';
    setTimeout(() => el.remove(), 260);
  }, kind === 'err' ? 5200 : 2800);
}

const fmtBytes = (n) => {
  if (!n) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${i === 0 ? n : n.toFixed(1)} ${u[i]}`;
};

const fmtTime = (sec) => {
  sec = Math.max(0, Math.floor(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  const p = (x) => String(x).padStart(2, '0');
  return h ? `${p(h)}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
};

const esc = (s) => String(s ?? '')
  .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
  .replaceAll('"', '&quot;');

const encPath = (p) => String(p).split('/').map(encodeURIComponent).join('/');

/* ---------------------------------------------------------------- 主题 */
function applyTheme() {
  document.documentElement.dataset.theme = state.theme;
  localStorage.setItem('videotb-theme', state.theme);
}

/* ---------------------------------------------------------------- 视图切换 */
function showView(name, remember = true) {
  if (state.view && state.view !== name) state.prevView = state.view;
  state.view = name;
  $$('.tab').forEach((t) => t.classList.toggle('active', t.dataset.view === name));
  $$('.view').forEach((v) => v.classList.toggle('active', v.id === `view-${name}`));
  if (name === 'preview' && state.current && !state.mdText) loadMarkdown();
  if (name === 'frames' && state.current && !state.frames.length) loadFrames();
  if (name === 'files' && state.current) loadFiles();
  if (remember) syncUrl(name);
}

/** 把当前视图/工作区写进地址栏，方便收藏和刷新后回到原处。 */
function syncUrl(view = null) {
  const params = new URLSearchParams(location.search);
  if (view) params.set('view', view);
  if (state.current) params.set('ws', state.current); else params.delete('ws');
  const qs = params.toString();
  history.replaceState(null, '', qs ? `?${qs}` : location.pathname);
}

/* ============================================================================
   Markdown 渲染（够用的子集：标题/列表/表格/代码/引用/图片/行内样式）
   ========================================================================== */
function inline(text, base) {
  let out = esc(text);
  const codes = [];
  out = out.replace(/`([^`]+)`/g, (_, c) => {
    codes.push(c);
    return `\u0000CODE${codes.length - 1}\u0000`;
  });
  // 图片
  out = out.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g, (_, alt, src) => {
    const url = /^(https?:|data:|\/)/.test(src) ? src : base + encPath(src);
    return `<img src="${esc(url)}" alt="${esc(alt)}" loading="lazy" title="${esc(alt)}" />`;
  });
  // 链接
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, href) => {
    const url = /^(https?:|#|\/)/.test(href) ? href : base + encPath(href);
    return `<a href="${esc(url)}" target="_blank" rel="noreferrer">${label}</a>`;
  });
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,，。！？]|$)/g, '$1<em>$2</em>');
  out = out.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => `<code>${codes[+i]}</code>`);
  return out;
}

function renderMarkdown(md, base = '', tocEl = null) {
  const lines = md.replace(/\r\n/g, '\n').split('\n');
  const out = [];
  const toc = [];
  let i = 0;
  let slug = 0;

  const pushHeading = (level, text) => {
    const id = `sec-${++slug}`;
    out.push(`<h${level} id="${id}">${inline(text, base)}</h${level}>`);
    if (level <= 3) toc.push({ level, id, text: text.replace(/[*`]/g, '') });
  };

  while (i < lines.length) {
    const raw = lines[i];
    const line = raw.trim();

    if (!line) { i++; continue; }

    // 代码块
    if (line.startsWith('```')) {
      i++;
      const buf = [];
      while (i < lines.length && !lines[i].trim().startsWith('```')) buf.push(lines[i++]);
      i++;
      out.push(`<pre><code>${esc(buf.join('\n'))}</code></pre>`);
      continue;
    }

    // 标题
    const h = line.match(/^(#{1,6})\s+(.*)$/);
    if (h) { pushHeading(Math.min(h[1].length, 4), h[2]); i++; continue; }

    // 分隔线
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(line)) { out.push('<hr />'); i++; continue; }

    // 表格
    if (line.startsWith('|') && i + 1 < lines.length && /^\|[\s:|-]+\|?$/.test(lines[i + 1].trim())) {
      const head = line.replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(lines[i].trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim()));
        i++;
      }
      out.push('<table><thead><tr>' + head.map((c) => `<th>${inline(c, base)}</th>`).join('') + '</tr></thead><tbody>'
        + rows.map((r) => '<tr>' + r.map((c) => `<td>${inline(c, base)}</td>`).join('') + '</tr>').join('')
        + '</tbody></table>');
      continue;
    }

    // 引用
    if (line.startsWith('>')) {
      const buf = [];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        buf.push(lines[i].trim().replace(/^>\s?/, ''));
        i++;
      }
      out.push(`<blockquote><p>${inline(buf.join(' '), base)}</p></blockquote>`);
      continue;
    }

    // 列表（支持一层嵌套）
    if (/^\s*([-*+]|\d+[.)])\s+/.test(raw)) {
      const ordered = /^\s*\d+[.)]/.test(raw);
      const items = [];
      while (i < lines.length && /^\s*([-*+]|\d+[.)])\s+/.test(lines[i])) {
        const m = lines[i].match(/^(\s*)@?([-*+]|\d+[.)])\s+(.*)$/) || lines[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
        const indent = (lines[i].match(/^(\s*)/)[1] || '').length;
        const content = lines[i].replace(/^\s*([-*+]|\d+[.)])\s+/, '');
        if (indent >= 2 && items.length) items[items.length - 1].sub.push(content);
        else items.push({ text: content, sub: [] });
        i++;
      }
      const listItems = items.map((it) => {
        const sub = it.sub.length
          ? `<ul>${it.sub.map((s) => `<li>${inline(s, base)}</li>`).join('')}</ul>` : '';
        return `<li>${inline(it.text, base)}${sub}</li>`;
      }).join('');
      out.push(ordered ? `<ol>${listItems}</ol>` : `<ul>${listItems}</ul>`);
      continue;
    }

    // 段落（连续行合并）
    const buf = [line];
    i++;
    while (i < lines.length) {
      const nxt = lines[i].trim();
      if (!nxt || nxt.startsWith('#') || nxt.startsWith('```') || nxt.startsWith('>')
        || nxt.startsWith('|') || /^\s*([-*+]|\d+[.)])\s+/.test(lines[i])
        || /^(-{3,}|\*{3,}|_{3,})$/.test(nxt)) break;
      buf.push(nxt);
      i++;
    }
    out.push(`<p>${inline(buf.join(' '), base)}</p>`);
  }

  if (tocEl) {
    const html = toc.map((t) =>
      `<a href="#${t.id}" data-target="${t.id}" class="${t.level === 3 ? 'lv3' : ''}">${esc(t.text)}</a>`
    ).join('');
    tocEl.innerHTML = html || '<span class="faint">无标题</span>';
  }
  return out.join('\n');
}

/* ============================================================================
   设置 <-> 表单
   ========================================================================== */
const FIELDS = {
  video: '#f-video', title: '#f-title', video_url: '#f-url', out: '#f-out',
  download_dir: '#f-dldir',
  whisper_model: '#f-model', device: '#f-device', language: '#f-lang',
  whisper_model_dir: '#f-model-dir',
  fixed_interval: '#f-interval', scene_threshold: '#f-threshold', min_gap: '#f-mingap',
  scene_check_step: '#f-step', save_width: '#f-width', jpeg_quality: '#f-quality',
  limit_seconds: '#f-limit', window_sec: '#f-window', ffmpeg: '#f-ffmpeg',
  workspace_root: '#f-root', transcript: '#f-transcript',
  api_base: '#f-api-base', api_model: '#f-api-model', api_key: '#f-api-key',
  api_wire: '#f-wire',
  report_template: '#f-template', report_chunk_sec: '#f-chunk',
  report_engine: '#f-engine', report_mode: '#f-mode', report_profile: '#f-profile',
  report_export: '#f-export',
  report_max_segments: '#f-maxsegments', report_max_chars_per_segment: '#f-maxchars',
  report_workers: '#f-workers',
  media_mode: '#f-media', vision_frames: '#f-vision-frames',
};
const CHECKS = {
  enable_scene_detect: '#f-scene', skip_whisper: '#f-skip',
  report_offline: '#f-offline', auto_report: '#f-autoreport', frame_dedupe: '#f-dedupe',
  report_pdf: '#f-pdf',
};

function fillForm(s) {
  for (const [key, sel] of Object.entries(FIELDS)) {
    const el = $(sel);
    if (!el) continue;
    // 密钥只回显提示，输入框留空；留空提交时后端保留原值
    if (key === 'api_key' && (s[key] === '***' || s[key] === '***')) { el.value = ''; continue; }
    const v = s[key];
    // 数值 0 = 自动：表单里显示成空，占位符写着「自动」
    if (el.type === 'number' && (v === 0 || v === '0')) { el.value = ''; continue; }
    el.value = v ?? '';
  }
  for (const [key, sel] of Object.entries(CHECKS)) {
    const el = $(sel);
    if (el) el.checked = !!s[key];
  }
  setAudienceSelection(s.audience_preset || []);
  $('#transcript-field').classList.toggle('hidden', !s.skip_whisper);
  $('#key-hint').textContent = s._api_key_hint ? `已配置 ${s._api_key_hint}` : '未配置（本地服务可留空）';
  const keyBox = $('#f-api-key');
  if (keyBox) {
    // 密钥永不回显明文；占位符告诉用户「已经存过了，留空就是不改」
    keyBox.placeholder = s._api_key_hint
      ? `已保存（${s._api_key_hint}），留空即不修改`
      : '本地服务可留空';
  }
  const mdHint = $('#model-dir-hint');
  if (mdHint) {
    const dir = s._whisper_model_dir || '项目/models/whisper';
    const have = (s._whisper_models || []);
    mdHint.textContent = `权重会下到 ${dir}`
      + (have.length ? `｜本机已有：${have.join('、')}` : '｜本机还没有任何权重，首次转写会下载一次');
    mdHint.title = dir;
  }
  updateEnv();
  syncPreset();
  // 预设认出来了：铺好模型候选；API Key 不再写入浏览器 localStorage。
  const cur = PRESETS.find((p) => p.id === $('#f-preset').value);
  if (cur) {
    fillModelOptions(cur.models || []);
    refreshPresetHint(cur, $('#f-api-base').value);
  }
}

/** 反查当前 base/model 属于哪个预设。 */
function syncPreset() {
  const base = ($('#f-api-base').value || '').trim().replace(/\/$/, '');
  const sel = $('#f-preset');
  let matched = '';
  for (const opt of sel.options) {
    if (opt.value && opt.dataset.base && opt.dataset.base.replace(/\/$/, '') === base) {
      matched = opt.value;
      break;
    }
  }
  // 完全相等没命中就按域名兜底（用户可能多写了 /chat/completions 之类）
  if (!matched && base) {
    const hit = PRESETS.find((p) => {
      const host = String(p.base || '').replace(/^https?:\/\//, '').split('/')[0];
      return host && base.includes(host);
    });
    if (hit) matched = hit.id;
  }
  sel.value = matched;
  const current = PRESETS.find((p) => p.id === matched);
  sel.title = current ? (current.note || current.website || '') : '自定义 OpenAI 兼容服务';
  // 认出来是谁了就把协议也定下来（只有非 chat 的特殊协议才强制，避免抢用户的 auto）
  if (current && current.wire && current.wire !== 'chat' && $('#f-wire').value === 'auto') {
    $('#f-wire').value = current.wire;
  }
  refreshPresetHint(current, base);
  showWireHint();
}

/** 预设旁边那行提示：协议 / 密钥来源 / 能不能看图 / 申请地址。 */
function refreshPresetHint(preset, base) {
  const hint = $('#preset-hint');
  if (!hint) return;
  if (!preset) {
    const local = /127\.0\.0\.1|localhost|192\.168\./.test(base || '');
    hint.textContent = base ? (local ? '· 本地服务，Key 可留空' : '· 自定义服务') : '';
    hint.title = '';
    return;
  }
  const bits = [preset.wire || 'chat'];
  if (preset.local) bits.push('本地，Key 可留空');
  else if (preset.key_env_found) bits.push(`已读环境变量 ${preset.key_env_found}`);
  else if (preset.has_key) bits.push('已配置 Key');
  else if (preset.key_env && preset.key_env.length) bits.push(`Key：${preset.key_env[0]}`);
  if (preset.vision) bits.push('支持看图');
  hint.textContent = `· ${bits.join(' · ')}`;
  hint.title = preset.keys_url ? `申请 Key：${preset.keys_url}` : (preset.website || '');
}

/** 选预设 = 把这一套设置铺好：端点 / 模型 / 协议 / 模型候选；Key 不落浏览器。 */
function applyPreset(preset, { keepKey = false } = {}) {
  if (!preset) return;
  const keyInput = $('#f-api-key');
  if (preset.base) $('#f-api-base').value = preset.base;
  if (preset.model) $('#f-api-model').value = preset.model;
  if (preset.wire) $('#f-wire').value = preset.wire;
  fillModelOptions(preset.models || (preset.model ? [preset.model] : []));
  if (keyInput) {
    // 切换服务时不保留旧服务的 Key；用户必须显式重新输入。
    if (!keepKey) keyInput.value = '';
    keyInput.placeholder = preset.local
      ? '本地服务可留空'
      : (preset.keys_url ? `粘贴 ${preset.name} 的 Key（申请：${preset.keys_url}）` : '粘贴 API Key');
  }
  state.lastPreset = preset.id;
  refreshPresetHint(preset, $('#f-api-base').value);
  showWireHint();
}

/** 模型输入框的候选列表（预设自带 + 实测 /models 结果）。 */
function fillModelOptions(models) {
  const list = $('#model-options');
  if (!list) return;
  const seen = new Set();
  list.innerHTML = (models || [])
    .filter((m) => m && !seen.has(m) && seen.add(m))
    .map((m) => `<option value="${esc(m)}"></option>`).join('');
}

function readForm() {
  const out = {};
  for (const [key, sel] of Object.entries(FIELDS)) {
    const el = $(sel);
    if (!el) continue;
    const numeric = el.type === 'number';
    let v = el.value;
    if (numeric) v = v === '' ? 0 : Number(v);
    out[key] = typeof v === 'string' ? v.trim() : v;
  }
  for (const [key, sel] of Object.entries(CHECKS)) {
    const el = $(sel);
    if (el) out[key] = el.checked;
  }
  out.audience_preset = state.audienceSelection || [];
  if (!out.audience_preset.length) delete out.report_pdf;
  return out;
}

function updateEnv() {
  const s = state.settings;
  const el = $('#env-ffmpeg');
  const ok = s._ffmpeg_found;
  el.classList.toggle('bad', !ok);
  el.innerHTML = `<span class="dot"></span><span>${ok ? 'ffmpeg 就绪' : 'ffmpeg 未找到'}</span>`;
  el.title = s._ffmpeg_path || '请在「环境与高级」里指定路径';
  $('#env-root').textContent = s._workspace_root || s.workspace_root || s._out_dir || '';
  $('#env-root').title = $('#env-root').textContent;
}

/* ============================================================================
   报告模板 / API 预设
   ========================================================================== */
async function loadTemplates() {
  try {
    const data = await api('/api/templates');
    state.templates = data.templates || [];
    PRESETS = data.presets || [];
    state.presets = PRESETS;
    state.audiencePresets = data.audience_presets || [];
    $('#f-audience').innerHTML = '<label><input type="checkbox" value="auto" /> 沿用自动路由</label>'
      + state.audiencePresets.map((item) =>
        `<label><input type="checkbox" value="${esc(item.id)}" /> ${esc(item.name)}</label>`).join('');
    setAudienceSelection(data.current_audience_preset || []);

    renderTemplateChoices(data.current || $('#f-template').value);

    const pre = $('#f-preset');
    pre.innerHTML = PRESETS.map((p) =>
      `<option value="${esc(p.id)}" data-base="${esc(p.base)}" data-model="${esc(p.model)}" data-wire="${esc(p.wire || 'auto')}">${esc(p.name)}</option>`).join('')
      + '<option value="">自定义…</option>';
    if (data.current_wire) $('#f-wire').value = data.current_wire;
    if (data.current_mode) $('#f-mode').value = data.current_mode;
    if (data.current_profile) $('#f-profile').value = data.current_profile;
    syncPreset();
  } catch (err) {
    /* 模板接口不可用不影响主流程 */
  }
}

function setAudienceSelection(ids) {
  state.audienceSelection = [...ids];
  $$('#f-audience input').forEach((el) => {
    el.checked = el.value === 'auto' ? !ids.length : ids.includes(el.value);
  });
  showAudiencePlan();
}

function showAudiencePlan() {
  const target = $('#audience-plan');
  if (!target) return;
  const ids = state.audienceSelection || [];
  const exportType = $('#f-export').value || 'auto';
  const template = $('#f-template').value || 'auto';
  const defs = state.audiencePresets || [];
  target.replaceChildren();
  for (const id of ids) {
    const preset = defs.find((item) => item.id === id);
    if (!preset) continue;
    const project = preset.allowed_exports[template]?.template === template;
    const combo = exportType === 'auto'
      ? (project ? preset.allowed_exports[template] : preset.default_export)
      : preset.allowed_exports[exportType];
    const conflict = !combo || (template !== 'auto' && !preset.compatible_templates.includes(template))
      || (project && exportType !== 'auto' && exportType !== template)
      || (combo?.template && template !== 'auto' && combo.template !== template);
    const line = document.createElement('div');
    const attachments = conflict ? [] : combo.files.filter((file) => file !== combo.primary);
    const optional = !conflict && $('#f-pdf').checked ? combo.with_pdf || [] : [];
    const format = conflict ? '所选模板或格式不兼容' : [
      `主件 ${combo.primary}`, attachments.join('、'), optional.length ? `条件附件 ${optional.join('、')}` : '',
    ].filter(Boolean).join(' · ');
    line.textContent = `${preset.name} · ${format}`;
    target.append(line);
  }
  if (ids.length && state.ws?.name === state.current && state.ws?.evidence_pack_id && state.action === 'report') {
    const line = document.createElement('div');
    line.textContent = `复用证据 ${state.ws.evidence_pack_id}`;
    target.append(line);
  }
}

function renderTemplateChoices(selected) {
  const field = $('#f-template');
  field.replaceChildren(new Option('自动（按视频类型）', 'auto'));
  for (const template of state.templates) {
    const option = new Option(template.name, template.id);
    option.title = template.description || '';
    field.append(option);
  }
  field.value = state.templates.some((template) => template.id === selected) ? selected : 'auto';
  showTemplateHint();
}

function renderTemplateSources(selected) {
  const field = $('#template-source');
  field.replaceChildren(new Option('新建模板', ''));
  for (const template of state.templates) {
    field.append(new Option(template.custom ? template.name : `复制内置模板：${template.name}`, template.id));
  }
  field.value = state.templates.some((template) => template.id === selected) ? selected : '';
}

function syncTemplateSections() {
  $('#template-sections-field').classList.toggle('hidden', $('#template-export').value !== 'markdown');
}

function lockTemplateEditor(busy) {
  for (const field of $$('#template-form input, #template-form textarea, #template-form select, #template-form button')) {
    field.disabled = busy;
  }
}

async function editTemplate(sourceId) {
  const form = $('#template-form');
  const error = $('#template-error');
  error.textContent = '';
  lockTemplateEditor(true);
  try {
    const { template } = sourceId ? await api(`/api/templates/${encodeURIComponent(sourceId)}`) : { template: {} };
    form.dataset.templateId = template.custom ? template.template_id : '';
    $('#template-id').textContent = template.custom ? `模板 ID：${template.template_id}` :
      (sourceId ? '保存后会成为可编辑的自定义模板。' : '');
    $('#template-name').value = template.custom ? template.name : (template.name ? `${template.name}（副本）` : '');
    $('#template-description').value = template.description || '';
    $('#template-export').value = template.export_type || 'markdown';
    $('#template-sections').value = (template.required_sections || []).join('\n');
    $('#template-system').value = template.system_prompt || '';
    $('#template-prompt').value = template.user_prompt || '请根据视频素材生成教材。\n\n{materials_index}';
    $('#template-delete').hidden = !template.custom;
    syncTemplateSections();
  } catch (err) {
    error.textContent = err.message;
    lockTemplateEditor(false);
    $('#template-save').disabled = true;
    $('#template-delete').hidden = true;
    return;
  }
  lockTemplateEditor(false);
}

function bindTemplateEditor() {
  const dialog = $('#template-dialog');
  const form = $('#template-form');
  const sources = $('#template-source');
  const error = $('#template-error');
  $('#btn-templates').addEventListener('click', async () => {
    const selected = $('#f-template').value;
    renderTemplateSources(selected);
    const loading = editTemplate(sources.value);
    dialog.showModal();
    await loading;
    $('#template-name').focus();
  });
  $('#template-close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('cancel', (event) => {
    if ($('#template-close').disabled) event.preventDefault();
  });
  sources.addEventListener('change', () => editTemplate(sources.value));
  $('#template-export').addEventListener('change', syncTemplateSections);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const id = form.dataset.templateId;
    const exportType = $('#template-export').value;
    const draft = {
      name: $('#template-name').value,
      description: $('#template-description').value,
      export_type: exportType,
      required_sections: exportType === 'markdown' ? $('#template-sections').value.split(/\r?\n/).filter((line) => line.trim()) : [],
      system_prompt: $('#template-system').value,
      user_prompt: $('#template-prompt').value,
    };
    error.textContent = '';
    lockTemplateEditor(true);
    try {
      const path = id ? `/api/templates/${encodeURIComponent(id)}` : '/api/templates';
      const { template } = await api(path, { method: 'POST', body: draft });
      const option = { id: template.template_id, name: template.name, description: template.description,
        export_type: template.export_type, custom: true };
      state.templates = state.templates.filter((entry) => entry.id !== option.id).concat(option);
      form.dataset.templateId = option.id;
      renderTemplateSources(option.id);
      $('#template-id').textContent = `模板 ID：${option.id}`;
      $('#template-delete').hidden = false;
      renderTemplateChoices(option.id);
      $('#f-export').value = 'auto';
      const saved = await api('/api/settings', { method: 'POST', body: { settings: {
        report_template: option.id, report_export: 'auto',
      } } });
      state.settings = saved.settings;
      dialog.close();
      toast(`已保存并选用「${template.name}」`);
    } catch (err) {
      error.textContent = err.message;
    } finally {
      lockTemplateEditor(false);
    }
  });
  $('#template-delete').addEventListener('click', async () => {
    const id = form.dataset.templateId;
    if (!id || !confirm(`删除「${$('#template-name').value}」？`)) return;
    error.textContent = '';
    lockTemplateEditor(true);
    try {
      await api(`/api/templates/${encodeURIComponent(id)}`, { method: 'DELETE' });
      const selected = $('#f-template').value;
      state.templates = state.templates.filter((template) => template.id !== id);
      renderTemplateChoices(selected);
      if (selected === id) scheduleSettingsSave();
      dialog.close();
      toast('已删除模板');
    } catch (err) {
      error.textContent = err.message;
    } finally {
      lockTemplateEditor(false);
    }
  });
}

function showWireHint() {
  const preset = PRESETS.find((p) => p.id === $('#f-preset').value);
  const wire = $('#f-wire').value;
  const hint = $('#wire-hint');
  if (!hint) return;
  hint.textContent = preset ? `· ${preset.name}${preset.wire ? ' / ' + preset.wire : ''}` : '';
}

function showTemplateHint() {
  const id = $('#f-template').value;
  const hint = $('#template-hint');
  if (!hint) return;
  if (id === 'auto' || !id) {
    hint.textContent = '· 自动';
    hint.title = '按视频类型选择教材、代码 Notebook、公式 LaTeX 或项目模板';
    return;
  }
  const t = state.templates.find((x) => x.id === id);
  hint.textContent = t ? `· ${t.custom ? '自定义 · ' : ''}导出 ${t.export_type}` : '';
  hint.title = t ? (t.description || '') : '';
}

/** 改完字段就存一次（防抖）：免得刷新页面把刚填的 API Key / 地址丢了。 */
let settingsSaveTimer = null;
function scheduleSettingsSave() {
  if (settingsSaveTimer) clearTimeout(settingsSaveTimer);
  settingsSaveTimer = setTimeout(async () => {
    settingsSaveTimer = null;
    try {
      const data = await api('/api/settings', { method: 'POST', body: { settings: readForm() } });
      if (!data || !data.ok || !data.settings) return;
      state.settings = data.settings;
      const hint = data.settings._api_key_hint || '';
      $('#key-hint').textContent = hint ? `已配置 ${hint} · 已保存` : '未配置 · 已保存';
      const box = $('#f-api-key');
      if (box) box.placeholder = hint ? `已保存（${hint}），留空即不修改` : '本地服务可留空';
    } catch (err) {
      const now = Date.now();
      if (!scheduleSettingsSave._lastWarn || now - scheduleSettingsSave._lastWarn > 5000) {
        scheduleSettingsSave._lastWarn = now;
        toast(`设置没能保存：${err.message}`, 'err');
      }
    }
  }, 700);
}

async function testLLM() {

  const box = $('#llm-test-result');
  const btn = $('#btn-llm-test');
  btn.disabled = true;
  box.innerHTML = '<span class="spinner" style="display:inline-block"></span> 测试中…';
  try {
    const data = await api('/api/llm/test', { method: 'POST', body: { settings: readForm() } });
    if (data.ok) {
      const models = (data.models || []).slice(0, 6).join(', ');
      if (data.models && data.models.length) fillModelOptions(data.models);
      box.innerHTML = `<span class="tag ok">连通 ${data.latency}s</span> `
        + `<span class="muted">${esc(data.model)}</span>`
        + (models ? ` <span class="faint">· 可用：${esc(models)}${data.models.length > 6 ? ' …' : ''}</span>` : '');
    } else {
      box.innerHTML = `<span class="tag warn">失败</span> <span class="faint">${esc(data.error || data.models_error || '未知错误')}</span>`;
    }
  } catch (err) {
    box.innerHTML = `<span class="tag warn">失败</span> <span class="faint">${esc(err.message)}</span>`;
  } finally {
    btn.disabled = false;
  }
}
/* ============================================================================
   画面通道（OCR / 多模态）
   ========================================================================== */
async function loadMediaInfo() {
  try {
    const data = await api('/api/media');
    state.media = data;
    const engines = (data.engines || []).join(' / ');
    const box = $('#media-status');
    if (!data.engines || !data.engines.length) {
      box.innerHTML = `<span class="tag warn">无 OCR 后端</span> <span class="faint">${esc(data.hint || '')}</span>`;
    } else {
      const label = { windows: 'Windows OCR', rapidocr: 'RapidOCR', tesseract: 'Tesseract' };
      const name = label[data.default_engine] || data.default_engine || engines;
      const detail = (data.default_engine === 'windows' && (data.windows_langs || []).length)
        ? data.windows_langs.join(' / ')
        : `${engines} 可用`;
      box.innerHTML = `<span class="tag ok">${esc(name)}</span> <span class="faint">${esc(detail)}</span>`;
    }
    const dl = data.download;
    const dlHint = $('#download-hint');
    if (dl && dlHint) {
      dlHint.textContent = `· ${dl.label}`;
      dlHint.title = dl.hint || '';
    }
  } catch (err) {
    $('#media-status').innerHTML = '<span class="faint">检测失败</span>';
  }
}

async function ocrCurrentFrame() {
  const box = $('#lb-ocr-text');
  const frame = state.frames[lbState.index];
  if (!frame || !state.current) return;
  box.classList.remove('hidden');
  box.textContent = '识别中…';
  try {
    const data = await api('/api/ocr/preview', {
      method: 'POST', body: { ws: state.current, frame: frame.name },
    });
    if (!data.ok) {
      box.textContent = `识别失败：${data.error || '未知错误'}`;
      return;
    }
    box.textContent = data.text || '（这一帧没有识别到文字）';
  } catch (err) {
    box.textContent = `识别失败：${err.message}`;
  }
}

/* ============================================================================
   工作区
   ========================================================================== */
async function loadState() {
  const data = await api('/api/state');
  state.settings = data.settings;
  state.workspaces = data.workspaces;
  fillForm(state.settings);
  // 刷新后如果还没选工作区，就按「输出目录」自动认一个，
  // 这样点「报告」不会因为没选中而报错
  if (!state.current && state.settings && state.settings._out_dir) {
    const base = String(state.settings._out_dir).split(/[\\/]/).pop();
    const hit = (state.workspaces || []).find((w) => w.name === base);
    if (hit) state.current = hit.name;
  }
  renderWorkspaces();
  if (data.running && !state.job) attachJob(data.running.id, 0, data.running.action || "");
}

function renderWorkspaces() {
  const q = ($('#ws-search').value || '').trim().toLowerCase();
  const list = state.workspaces.filter((w) =>
    !q || w.name.toLowerCase().includes(q) || (w.display || '').toLowerCase().includes(q));
  $('#ws-count').textContent = state.workspaces.length;
  const ul = $('#ws-list');
  if (!list.length) {
    ul.innerHTML = `<li class="faint" style="padding:10px;font-size:12px">${state.workspaces.length ? '没有匹配项' : '还没有工作区，跑一次任务试试'}</li>`;
    return;
  }
  ul.innerHTML = list.map((w) => `
    <li class="ws-item ${w.name === state.current ? 'active' : ''}" data-ws="${esc(w.name)}" title="${esc(w.path)}">
      <div class="ws-name">${esc(w.display || w.name)}</div>
      <div class="ws-meta">
        <span>${w.frames} 帧</span><span class="dotsep">·</span>
        <span>${w.markdown.length} md</span><span class="dotsep">·</span>
        <span>${esc(w.updated_text || '')}</span>
      </div>
    </li>`).join('');
  $$('.ws-item', ul).forEach((el) => el.addEventListener('click', () => openWorkspace(el.dataset.ws)));
}

async function openWorkspace(name, view = 'preview') {
  state.current = name;
  state.frames = [];
  state.mdText = '';
  state.mdName = '';
  renderWorkspaces();
  $$('.ws-item').forEach((el) => el.classList.toggle('active', el.dataset.ws === name));
  try {
    const data = await api(`/api/ws/${encodeURIComponent(name)}/info`);
    state.ws = data.workspace;
    renderWorkspaceHeader();
    showAudiencePlan();
    renderDeliveries(name, state.ws.deliveries, state.ws.delivery_attempts);
    $('#cnt-frames').textContent = state.ws.frames;
    $('#cnt-md').textContent = state.ws.markdown.length;
    await Promise.all([loadMarkdown(), loadFrames(), loadFiles()]);
    if (view) showView(view);
    else syncUrl();
  } catch (err) {
    toast(err.message, 'err');
  }
}

function renderWorkspaceHeader() {
  const w = state.ws;
  if (!w) return;
  $('#pv-title').textContent = w.display || w.name;
  $('#pv-sub').textContent = `${w.name} · ${w.frames} 张截图 · ${(w.markdown || []).length} 个 Markdown`;
  const sel = $('#pv-select');
  const files = [...(w.markdown_files || w.markdown || []), ...(w.deliveries || []).flatMap((delivery) =>
    delivery.artifacts.filter((item) => item.path.endsWith('/lesson.md')).map((item) => item.path))];
  sel.innerHTML = files.map((f) => `<option value="${esc(f)}">${esc(f)}</option>`).join('');
  sel.classList.toggle('hidden', files.length === 0);
  if (state.mdName) sel.value = state.mdName;
  $('#fr-title').textContent = `截图 · ${w.display || w.name}`;
  $('#fr-sub').textContent = `${w.frames} 张，按时间排序；点击可放大并翻页`;
  $('#fl-title').textContent = `文件 · ${w.display || w.name}`;
  $('#fl-sub').textContent = w.path;
}

function renderDeliveries(name, deliveries = [], attempts = []) {
  const box = $('#r-deliveries');
  box.replaceChildren();
  if (!deliveries.length && !attempts.length) return;
  const base = `/api/ws/${encodeURIComponent(name)}`;
  $('#result-card').classList.remove('hidden');
  $('#r-report').textContent = '场景交付';
  for (const delivery of deliveries) {
    const row = document.createElement('div');
    const label = document.createElement('strong');
    label.textContent = (state.audiencePresets || []).find((preset) => preset.id === delivery.audience_preset)?.name
      || delivery.audience_preset;
    row.append(label);
    const artifacts = delivery.artifacts.filter((item) => item.kind !== 'figure').sort(
      (a, b) => Number(b.path === delivery.primary) - Number(a.path === delivery.primary));
    for (const item of artifacts) {
      const link = document.createElement('a');
      link.className = 'btn btn-sm';
      link.textContent = item.path.split('/').slice(2).join('/');
      const query = `run_id=${encodeURIComponent(delivery.run_id)}&revision=${delivery.revision}`;
      const lesson = item.path.endsWith('/lesson.md');
      link.href = item.path.endsWith('/bundle.zip') ? `${base}/bundle?${query}`
        : `${base}/${item.kind === 'pdf' ? 'file' : 'download'}/${encPath(item.path)}?revision=${delivery.revision}`;
      if (lesson) {
        link.addEventListener('click', async (event) => {
          event.preventDefault();
          if (state.ws?.name !== name) await openWorkspace(name, 'preview');
          await loadMarkdown(item.path);
          $('#pv-select').value = item.path;
          showView('preview');
        });
      }
      row.append(link);
    }
    for (const warning of delivery.validation?.warnings || []) {
      const status = document.createElement('div');
      status.className = 'hint';
      status.textContent = warning;
      row.append(status);
    }
    box.append(row);
  }
  for (const attempt of attempts) {
    if (attempt.status === 'published') continue;
    const row = document.createElement('div');
    row.textContent = `${attempt.audience_preset} · ${attempt.error}`;
    if (attempt.status === 'failed' && attempt.code !== 'revision_conflict') {
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'btn btn-sm';
      retry.textContent = '重试此场景';
      retry.addEventListener('click', async () => {
        retry.disabled = true;
        try {
          const data = await api(`${base}/deliveries/${encodeURIComponent(attempt.run_id)}/retry`,
                                 { method: 'POST', body: { settings: readForm() } });
          state.job = data.job.id;
          $('#console').replaceChildren();
          attachJob(data.job.id, 0, 'report');
        } catch (err) {
          toast(err.message, 'err');
          retry.disabled = false;
        }
      });
      row.append(retry);
    }
    box.append(row);
  }
}

async function loadMarkdown(name = '') {
  if (!state.current) return;
  try {
    const q = name || state.mdName || '';
    const data = await api(`/api/ws/${encodeURIComponent(state.current)}/md?name=${encodeURIComponent(q)}`);
    state.mdText = data.text;
    state.mdName = data.rel || data.name;
    const rel = data.rel || data.name || '';
    const dir = rel.includes('/') ? rel.slice(0, rel.lastIndexOf('/') + 1) : '';
    const base = `/api/ws/${encodeURIComponent(state.current)}/file/${encPath(dir)}`;
    $('#pv-doc').innerHTML = renderMarkdown(data.text, base, $('#pv-toc'));
    $('#pv-empty').classList.add('hidden');
    $('#pv-layout').classList.remove('hidden');
    const sel = $('#pv-select');
    if (sel.value !== state.mdName) sel.value = state.mdName;
    $('#btn-pv-close')?.classList.remove('hidden');
    bindDocEvents();
  } catch (err) {
    $('#pv-layout').classList.add('hidden');
    $('#pv-empty').classList.remove('hidden');
    $('#btn-pv-close')?.classList.add('hidden');
  }
}

/** 关掉当前打开的稿件：清空文档区、回到空状态；顺手回到进来之前的页签。 */
function closePreview(goBack = true) {
  state.mdText = '';
  state.mdName = '';
  $('#pv-doc').innerHTML = '';
  $('#pv-toc').innerHTML = '';
  $('#pv-layout').classList.add('hidden');
  $('#pv-empty').classList.remove('hidden');
  $('#btn-pv-close')?.classList.add('hidden');
  const sel = $('#pv-select');
  if (sel) sel.value = '';
  if (goBack) {
    const back = state.prevView && state.prevView !== 'preview' ? state.prevView : 'studio';
    showView(back);
  }
}

function bindDocEvents() {
  $$('#pv-doc img').forEach((img) => {
    img.addEventListener('click', () => {
      const all = $$('#pv-doc img').map((i) => i.src);
      openLightbox(all, all.indexOf(img.src), $('#pv-doc').querySelector('img[src="' + img.src + '"]')?.alt || '');
    });
  });
  $$('#pv-toc a').forEach((a) => {
    a.addEventListener('click', (e) => {
      e.preventDefault();
      const target = document.getElementById(a.dataset.target);
      if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  });
}

async function loadFrames() {
  if (!state.current) return;
  try {
    const data = await api(`/api/ws/${encodeURIComponent(state.current)}/frames`);
    state.frames = data.frames;
    renderGallery();
  } catch (err) { toast(err.message, 'err'); }
}

function renderGallery() {
  const q = ($('#fr-filter').value || '').trim();
  const items = q ? state.frames.filter((f) => f.label.includes(q)) : state.frames;
  const g = $('#gallery');
  $('#fr-empty').classList.toggle('hidden', items.length > 0);
  g.innerHTML = items.map((f, i) => `
    <div class="frame-card" data-idx="${state.frames.indexOf(f)}">
      <img src="${esc(f.url)}" alt="${esc(f.label)}" loading="lazy" />
      <div class="fc-meta">
        <span class="fc-time">${esc(f.label)}</span>
        <span class="fc-idx">#${String(f.name).match(/_(\d{4})_/)?.[1] || ''}</span>
      </div>
    </div>`).join('');
  $$('.frame-card', g).forEach((el) => el.addEventListener('click', () => {
    openLightbox(state.frames.map((f) => f.url), Number(el.dataset.idx), state.frames[Number(el.dataset.idx)]?.label);
  }));
}

async function loadFiles() {
  if (!state.current) return;
  try {
    const data = await api(`/api/ws/${encodeURIComponent(state.current)}/info`);
    state.ws = data.workspace;
    state.fileRows = [...(data.workspace.artifacts || []), ...(data.workspace.nested || [])];
    const validation = data.workspace.validation || {};
    const route = data.workspace.route_result || {};
    if (route.template_id) {
      const badge = validation.passed ? '<span class="tag ok">校验通过</span>'
        : (Object.keys(validation).length ? '<span class="tag warn">校验有问题</span>' : '');
      $('#fl-sub').innerHTML = `${esc(data.workspace.path)} · 模板 <b>${esc(route.template_id)}</b>`
        + ` · 类型 ${esc(route.video_type || '')} ${badge}`;
    }
    renderFileRows();
  } catch (err) { toast(err.message, 'err'); }
}

/* ---------------------------------------------------------------- 文件排序 */
const FILE_SORT_KEY = 'videotb.fileSort';
state.fileSort = (() => {
  try {
    const saved = JSON.parse(localStorage.getItem(FILE_SORT_KEY) || '{}');
    if (saved && ['name', 'size', 'mtime'].includes(saved.key)) {
      return { key: saved.key, dir: saved.dir === 'desc' ? 'desc' : 'asc' };
    }
  } catch (e) { /* 忽略坏值 */ }
  return { key: 'name', dir: 'asc' };
})();

function saveFileSort() {
  try { localStorage.setItem(FILE_SORT_KEY, JSON.stringify(state.fileSort)); } catch (e) { /* 忽略 */ }
}

/** 目录始终在最前面；同类之间按当前列排序。 */
function sortFileRows(rows) {
  const { key, dir } = state.fileSort;
  const sign = dir === 'desc' ? -1 : 1;
  const value = (a) => {
    if (key === 'size') return a.size || 0;
    if (key === 'mtime') return a.mtime_ts || 0;
    return (a.name || '').toLowerCase();
  };
  const cmp = (a, b) => {
    const va = value(a);
    const vb = value(b);
    if (typeof va === 'string' || typeof vb === 'string') {
      return sign * String(va).localeCompare(String(vb), 'zh-Hans-CN', { numeric: true });
    }
    if (va === vb) return sign * String(a.name).localeCompare(String(b.name), 'zh-Hans-CN');
    return sign * (va - vb);
  };
  // 目录永远在最前面、按名字升序；当前列只影响文件的顺序
  const dirs = rows.filter((r) => r.kind === 'dir')
    .sort((a, b) => String(a.name).localeCompare(String(b.name), 'zh-Hans-CN', { numeric: true }));
  const files = rows.filter((r) => r.kind !== 'dir').sort(cmp);
  return [...dirs, ...files];
}

function markSortHeaders() {
  $$('#view-files th[data-sort]').forEach((th) => {
    const arrow = th.querySelector('.sort-arrow');
    const active = th.dataset.sort === state.fileSort.key;
    th.classList.toggle('sorted', active);
    if (arrow) arrow.textContent = active ? (state.fileSort.dir === 'asc' ? '▲' : '▼') : '';
  });
}

function renderFileRows() {
  const rows = sortFileRows(state.fileRows || []);
  markSortHeaders();
  $('#fl-body').innerHTML = rows.map((a) => {
    if (a.kind === 'dir') {
      // 目录要走 /list/ 接口：/file/ 只发文件，对目录一律 404（点了就是「文件不存在」）
      const dirUrl = a.open || `/api/ws/${encodeURIComponent(state.current)}/list/${encodeURIComponent(a.name)}`;
      return `<tr><td><div class="fname"><span class="file-ico">DIR</span>${esc(a.name)}/</div></td>
        <td class="faint">${a.count} 项</td><td class="faint">—</td>
        <td><div class="actions"><a class="btn btn-sm btn-ghost" href="${esc(dirUrl)}" target="_blank">浏览</a></div></td></tr>`;
    }
    const ext = (a.ext || '').replace('.', '');
    const cls = ['md', 'jpg', 'json'].includes(ext) ? ext : '';
    const actions = [];
    if (a.md) actions.push(`<button class="btn btn-sm btn-ghost" data-read="${esc(a.name)}">预览</button>`);
    actions.push(`<a class="btn btn-sm btn-ghost" href="${esc(a.download)}">下载</a>`);
    return `<tr>
      <td><div class="fname"><span class="file-ico ${cls}">${esc(ext || 'file')}</span>${esc(a.name)}</div></td>
      <td class="faint">${fmtBytes(a.size)}</td>
      <td class="faint">${esc(a.mtime || '—')}</td>
      <td><div class="actions">${actions.join('')}</div></td></tr>`;
  }).join('') || '<tr><td colspan="4" class="faint">空目录</td></tr>';

  $$('#fl-body [data-read]').forEach((btn) => btn.addEventListener('click', async () => {
    state.mdName = btn.dataset.read;
    state.prevView = 'files';        // 从文件页点开的预览，关掉后回到文件页
    showView('preview');
    await loadMarkdown(btn.dataset.read);
  }));
}

/* ============================================================================
   灯箱
   ========================================================================== */
let lbState = { list: [], index: 0 };
function openLightbox(list, index, title = '') {
  lbState = { list, index: Math.max(0, index) };
  $('#lb-title').textContent = title || '';
  $('#lb-ocr-text').classList.add('hidden');
  $('#lb-ocr-text').textContent = '';
  renderLightbox();
  $('#lightbox').classList.remove('hidden');
}
function renderLightbox() {
  const { list, index } = lbState;
  $('#lb-img').src = list[index] || '';
  $('#lb-count').textContent = `${index + 1} / ${list.length}`;
  $('#lb-ocr-text').classList.add('hidden');
}
function closeLightbox() { $('#lightbox').classList.add('hidden'); $('#lb-img').src = ''; }
function stepLightbox(d) {
  const n = lbState.list.length;
  if (!n) return;
  lbState.index = (lbState.index + d + n) % n;
  renderLightbox();
}

/* ============================================================================
   作业 & SSE
   ========================================================================== */
function setRunningUI(running, status = '') {
  const pill = $('#run-pill');
  $('#btn-run').disabled = running;
  $('#btn-cancel').classList.toggle('hidden', !running);
  $('#progress').classList.toggle('busy', running);
  if (!running) {
    pill.className = 'pill hidden';
    return;
  }
  pill.classList.remove('hidden');
  pill.className = `pill ${status === 'error' ? 'error' : status === 'done' ? 'done' : 'running'}`;
  pill.innerHTML = status === 'done' ? '✓ 完成' : status === 'error' ? '✕ 失败'
    : '<span class="spinner"></span> 运行中';
}

function resetSteps() {
  $$('#steps .step').forEach((el) => { el.className = 'step'; el.querySelector('.step-time').textContent = ''; });
}

function updateSteps(stage, doneStages = []) {
  const done = new Set(doneStages);
  const idx = STAGES.indexOf(stage);
  $$('#steps .step').forEach((el) => {
    const i = STAGES.indexOf(el.dataset.stage);
    const isDone = done.has(el.dataset.stage) || (idx >= 0 && i < idx);
    const isActive = idx >= 0 && i === idx && !isDone;
    el.className = 'step' + (isDone ? ' done' : isActive ? ' active' : '');
  });
}

const logSeen = new Set();
function appendLogs(logs) {
  const box = $('#console');
  if (!logs || !logs.length) return;
  if (box.querySelector('.empty')) box.innerHTML = '';
  const frag = document.createDocumentFragment();
  for (const line of logs) {
    if (logSeen.has(line.seq)) continue;
    logSeen.add(line.seq);
    const div = document.createElement('div');
    // 注意：类名必须带 lv- 前缀，否则 .progress 会撞上进度条的全局样式把行高压成 6px
    div.className = `ln lv-${line.level}`;
    const d = new Date(line.t * 1000);
    const ts = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`;
    div.innerHTML = `<span class="ts">${ts}</span><span>${esc(line.msg)}</span>`;
    frag.appendChild(div);
  }
  const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
  box.appendChild(frag);
  while (box.children.length > 800) box.removeChild(box.firstChild);
  if (stick) box.scrollTop = box.scrollHeight;
}

function attachJob(jobId, cursor = 0, action = '') {
  if (state.es) { state.es.close(); state.es = null; }
  setRunningUI(true, 'running');
  state.runningAction = action || state.action;
  state.cursor = cursor;
  logSeen.clear();
  resetSteps();
  const es = new EventSource(`/api/jobs/${jobId}/events?since=${cursor}`);
  state.es = es;
  es.onmessage = (ev) => {
    let data;
    try { data = JSON.parse(ev.data); } catch { return; }
    if (data.type === 'ping') return;
    if (data.type === 'end') {
      // 作业结果里带着本次动作与产物工作区，用来决定结束后要不要切页签、切到哪个
      finishJob(data.status, data.action || state.action, data.result);
      es.close();
      return;
    }

    appendLogs(data.logs);
    if (data.logs && data.logs.length) state.cursor = data.logs[data.logs.length - 1].seq;
    if (typeof data.progress === 'number') {
      $('#progress').firstElementChild.style.width = `${(data.progress * 100).toFixed(1)}%`;
    }
    $('#run-stage').textContent = data.stage_label || data.message || '运行中';
    $('#run-elapsed').textContent = `${(data.elapsed || 0).toFixed(1)}s`;
    updateSteps(data.stage, data.done_stages || []);
    if (data.status === 'error' && data.error) $('#run-stage').textContent = data.error;
  };
  es.onerror = () => { /* 浏览器会自动重连；作业结束后主动 close */ };
}

async function finishJob(status, action = '', result = null) {
  const doneAction = action || state.runningAction || state.action;
  setRunningUI(false);
  const pill = $('#run-pill');
  pill.classList.remove('hidden');
  pill.className = `pill ${status === 'done' ? 'done' : 'error'}`;
  pill.innerHTML = status === 'done' ? '✓ 完成' : status === 'canceled' ? '⊘ 已取消' : '✕ 失败';
  if (state.es) { state.es.close(); state.es = null; }
  $('#progress').classList.remove('busy');
  $('#btn-run').disabled = false;
  $('#btn-cancel').classList.add('hidden');
  if (status === 'done') {
    $('#progress').firstElementChild.style.width = '100%';
    $$('#steps .step').forEach((el) => { el.className = 'step done'; });
  }

  const data = await api('/api/state');
  state.workspaces = data.workspaces;
  state.settings = data.settings;
  renderWorkspaces();

  if (result?.report?.engine === 'presets') {
    $('#r-frames').textContent = result.frames;
    $('#r-elapsed').textContent = result.elapsed ?? 0;
    $('#result-tag').textContent = status === 'done' ? '完成' : status === 'canceled' ? '已取消' : '部分或全部失败';
    renderDeliveries(result.name, result.report.deliveries, result.report.delivery_attempts);
    return;
  }
  $('#r-deliveries').replaceChildren();
  if (status === 'done') {
    // 作业自己报的产物目录最准；列表按修改时间排，测试残留/别的目录可能排在前面
    const wanted = (result && result.name) || '';
    const fresh = (wanted && state.workspaces.find((w) => w.name === wanted))
      || state.workspaces[0];
    if (fresh) {
      const info = await api(`/api/ws/${encodeURIComponent(fresh.name)}/info`);
      $('#result-card').classList.remove('hidden');
      $('#r-frames').textContent = info.workspace.frames;
      $('#r-elapsed').textContent = ($('#run-elapsed').textContent || '0').replace('s', '');

      const rep = info.workspace.report || {};
      const validation = rep.validation || {};
      if (rep.template_id) {
        const target = (rep.target || '').split(/[\\/]/).pop();
        const tag = validation.passed
          ? '<span class="tag ok">校验通过</span>'
          : '<span class="tag warn">校验未通过</span>';
        // 导出格式要如实显示：选了 LaTeX/PDF 就别回一句 markdown
        const EXPORT_NAMES = {
          markdown: 'Markdown', tex: 'LaTeX/PDF', ipynb: 'Notebook', project: '工程树',
        };
        const kind = rep.export_type || 'markdown';
        const files = (rep.deliverables || []).filter(Boolean).join(' + ');
        const exportText = (EXPORT_NAMES[kind] || kind) + (files ? `（${files}）` : '');
        $('#r-report').innerHTML = `产物 <b>${esc(target || '—')}</b> · 模板 ${esc(rep.template_id)}`
          + ` · 导出 ${esc(exportText)} ${tag}`;
      } else {
        $('#r-report').textContent = '本次没有生成报告';
      }

      // 只做中间步骤的动作（转写/抽帧/下载）不要抢着切页签：
      // 用户多半是想接着点下一步，把人扔到预览/截图上反而打断。
      const OPEN_VIEW = { full: 'auto', report: 'auto', materials: 'auto', frames: 'frames' };
      const view = OPEN_VIEW[doneAction];
      if (view) {
        state.lastWs = fresh.name;
        const hasMd = (info.workspace.markdown || []).length > 0;
        const target = view === 'frames' ? 'frames' : (hasMd ? 'preview' : 'frames');
        await openWorkspace(fresh.name, target);
        toast(target === 'preview' ? '任务完成，已打开预览' : '任务完成，已切到截图', 'ok');
      } else {
        // 留在工作室，只把工作区列表和结果刷新一下；顺手把新工作区选中，
        // 这样下一步点「报告」就直接跑在它上面（不用先去左侧找）
        state.lastWs = fresh.name;
        state.current = fresh.name;
        $$('.ws-item').forEach((el) => el.classList.toggle('active', el.dataset.ws === fresh.name));
        const label = { transcribe: '转写', download: '下载', frames: '抽帧' }[doneAction] || doneAction;
        toast(`${label}完成 · ${fresh.name}（已选中，可直接点下一步）`, 'ok');
      }
    }
  } else if (status === 'error') {
    toast('任务失败，看控制台日志', 'err');
  }
}

async function startRun() {
  const payload = { action: state.action, settings: readForm() };
  // 报告这类「再加工」动作要跑在当前选中的工作区上，不是输出目录字段猜出来的那个
  if (state.current) payload.ws = state.current;
  const needsVideo = !['materials', 'report'].includes(state.action);
  if (needsVideo && !payload.settings.video) {
    toast('先选一个视频文件', 'err');
    $('#f-video').focus();
    return;
  }
  if (state.action === 'report' && !state.current && !payload.settings.out
      && !payload.settings.video) {
    toast('报告要跑在已有字幕的工作区上：先在左侧选中它，或填「输出目录」', 'err');
    return;
  }
  try {
    $('#result-card').classList.add('hidden');
    const data = await api('/api/jobs', { method: 'POST', body: payload });
    state.job = data.job.id;
    state.settings = { ...state.settings, ...payload.settings };
    $('#console').innerHTML = '';
    logSeen.clear();
    attachJob(data.job.id, 0, state.action);
    toast('任务已启动');
  } catch (err) {
    toast(err.message, 'err');
  }
}

/* ============================================================================
   视频浏览器
   ========================================================================== */
let browsePath = '';
async function openBrowse(path = '') {
  $('#modal-browse').classList.remove('hidden');
  await browse(path);
}
async function browse(path) {
  const data = await api('/api/browse', { method: 'POST', body: { path } });
  browsePath = data.path || '';
  $('#br-path').textContent = data.path || '（常用位置）';
  $('#br-path').title = data.path || '';
  const parts = [];
  if (!data.path) {
    (data.suggest || []).forEach((d) => parts.push(
      `<div class="browse-row" data-dir="${esc(d.path)}"><span class="ico">★</span><span class="nm">${esc(d.name)}</span><span class="sz">${esc(d.path)}</span></div>`));
    (data.drives || []).forEach((d) => parts.push(
      `<div class="browse-row" data-dir="${esc(d)}"><span class="ico">▣</span><span class="nm">${esc(d)}</span></div>`));
  } else {
    (data.dirs || []).forEach((d) => parts.push(
      `<div class="browse-row" data-dir="${esc(d.path)}"><span class="ico">▸</span><span class="nm">${esc(d.name)}</span></div>`));
    (data.files || []).forEach((f) => {
      const kind = f.kind || 'video';
      const ico = kind === 'video' ? '▶' : kind === 'audio' ? '♪' : '字';
      const cls = kind === 'video' ? 'video' : kind === 'audio' ? 'audio' : 'subtitle';
      parts.push(
        `<div class="browse-row ${cls}" data-file="${esc(f.path)}" data-kind="${esc(kind)}">`
        + `<span class="ico">${ico}</span><span class="nm">${esc(f.name)}</span>`
        + `<span class="sz">${esc(f.size_text)}</span></div>`);
    });
  }
  $('#br-list').innerHTML = parts.join('') || '<div class="faint" style="padding:14px">这个目录里没有子目录或媒体文件</div>';
  $$('#br-list [data-dir]').forEach((el) => el.addEventListener('click', () => browse(el.dataset.dir)));
  $$('#br-list [data-file]').forEach((el) => el.addEventListener('click', () => {
    const kind = el.dataset.kind || 'video';
    $('#modal-browse').classList.add('hidden');
    if (kind === 'subtitle') {
      $('#f-transcript').value = el.dataset.file;
      $('#f-skip').checked = true;
      $('#transcript-field').classList.remove('hidden');
      scheduleSettingsSave();
      toast('已选用该字幕，将跳过 Whisper', 'ok');
    } else {
      $('#f-video').value = el.dataset.file;
      probeVideo();
    }
  }));
}

/** 按片长推算「自动」会选什么，让用户不用点开高级也知道会发生什么。 */
function autoPlan(durationSec) {
  const d = Number(durationSec || 0);
  const interval = d <= 600 ? 10 : d <= 1800 ? 15 : d <= 3600 ? 20 : 30;
  const pages = d <= 900 ? 24 : d <= 2400 ? 30 : 40;
  return { interval, pages };
}

/* ---------------------------------------------------------------------------
   从链接下载视频：起一个 download 作业，SSE 跟进度，完成后自动填「视频文件」
   ------------------------------------------------------------------------- */
async function downloadFromUrl() {
  const url = $('#f-url').value.trim();
  const status = $('#download-status');
  const btn = $('#btn-download');
  if (!url) { toast('先贴一个视频链接', 'err'); $('#f-url').focus(); return; }
  btn.disabled = true;
  status.innerHTML = '<span class="tag">准备下载…</span>';
  try {
    const payload = { action: 'download', settings: { ...readForm(), video_url: url } };
    const data = await api('/api/jobs', { method: 'POST', body: payload });
    const es = new EventSource(`/api/jobs/${data.job.id}/events?since=0`);
    es.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === 'ping') return;
      if (typeof msg.progress === 'number' && msg.type !== 'end') {
        status.innerHTML = `<span class="tag">${(msg.progress * 100).toFixed(0)}%</span> ${esc(msg.message || '下载中…')}`;
      }
      if (msg.type !== 'end') return;
      es.close();
      btn.disabled = false;
      if (msg.status !== 'done') {
        status.innerHTML = `<span class="tag warn">失败：${esc(msg.error || '未知原因')}</span>`;
        return;
      }
      const result = msg.result || {};
      const info = result.downloaded || {};
      const path = info.path || result.video_path || '';
      if (!path) { status.innerHTML = '<span class="tag warn">下载完成，但没拿到文件路径</span>'; return; }
      $('#f-video').value = path;
      if (!$('#f-title').value && info.title) $('#f-title').value = info.title;
      const mb = info.size ? `${(info.size / 1048576).toFixed(1)} MB` : '';
      status.innerHTML = `<span class="tag ok">已下载</span> ${esc(path.split(/[\\/]/).pop())} ${esc(mb)}`;
      toast('下载完成，已填到「视频文件」', 'ok');
      probeVideo();
    };
    es.onerror = () => { /* 作业结束会发 end，这里不处理 */ };
  } catch (err) {
    btn.disabled = false;
    status.innerHTML = `<span class="tag warn">${esc(err.message)}</span>`;
  }
}

/* ---------------------------------------------------------------------------
   原生选择框：请服务端弹 Windows 对话框（拿得到真实路径），失败再退回内置浏览器
   ------------------------------------------------------------------------- */
async function pickNative(kind, onPicked, startFrom = '') {
  const start = startFrom || $('#f-video').value.trim() || state.settings?._out_dir || '';
  try {
    const data = await api('/api/pick', { method: 'POST', body: { kind, start } });
    if (data.ok && data.path) {
      await onPicked(data.path);
      return true;
    }
    if (data.cancelled) return false;
    if (data.fallback) {
      toast(data.error || '这台机器弹不出系统对话框，改用内置浏览器', 'err');
      return false;
    }
    toast(data.error || '没有选到文件', 'err');
    return false;
  } catch (err) {
    toast(`弹窗失败：${err.message}`, 'err');
    return false;
  }
}

/** 选视频/音频 → 填进表单并探测。 */
async function pickMedia() {
  const done = await pickNative('video', async (path) => {
    $('#f-video').value = path;
    await probeVideo();
  });
  if (!done) openBrowse('');
}

/** 选字幕 → 填进字幕路径并自动勾上「复用已有字幕」。 */
async function pickSubtitle() {
  const done = await pickNative('subtitle', async (path) => {
    $('#f-transcript').value = path;
    $('#f-skip').checked = true;
    $('#transcript-field').classList.remove('hidden');
    scheduleSettingsSave();
    toast('已选用本地字幕，将跳过 Whisper', 'ok');
  });
  if (!done) toast('可以直接把 .srt/.vtt 路径粘到输入框里', 'err');
}

/** 选文件夹 → 填进输出目录。 */
async function pickOutDir() {
  const done = await pickNative('dir', async (path) => {
    $('#f-out').value = path;
    scheduleSettingsSave();
  }, $('#f-out').value.trim());
  if (!done && !$('#f-out').value.trim()) toast('输出目录留空就按视频名自动命名', 'ok');
}

async function probeVideo() {
  const video = $('#f-video').value.trim();
  if (!video) { toast('先填视频路径', 'err'); return; }
  $('#video-meta').textContent = '探测中…';
  try {
    const data = await api('/api/probe', { method: 'POST', body: { video } });
    const v = data.video;
    const plan = autoPlan(v.duration);
    const isAudio = v.has_video === false;
    $('#video-meta').innerHTML = `<span class="tag ok">${esc(v.duration_text)}</span>`
      + ` <span class="tag">${esc(isAudio ? '纯音频' : (v.resolution || '未知分辨率'))}</span>`
      + ` <span class="tag">${esc(v.size_text)}</span>`
      + (isAudio
        ? ' <span class="tag">只做转写与讲义，不抽帧</span>'
        : ` <span class="tag">自动：每 ${plan.interval}s 抽帧 · 约 ${plan.pages} 页素材</span>`);
    if (!$('#f-title').value) $('#f-title').value = v.name.replace(/\.[^.]+$/, '');
    if (!$('#f-out').value) $('#f-out').value = v.name.replace(/\.[^.]+$/, '').replace(/[\\/:*?"<>|]/g, '').slice(0, 40) + '_output';
  } catch (err) {
    $('#video-meta').innerHTML = `<span class="tag warn">探测失败：${esc(err.message)}</span>`;
  }
}

/* ============================================================================
   事件绑定
   ========================================================================== */
function bindEvents() {
  $('#tabs').addEventListener('click', (e) => {
    const tab = e.target.closest('.tab');
    if (tab) showView(tab.dataset.view);
  });

  $('#theme-btn').addEventListener('click', () => {
    state.theme = state.theme === 'dark' ? 'light' : 'dark';
    applyTheme();
  });

  $('#btn-refresh').addEventListener('click', () => { loadState().catch((e) => toast(e.message, 'err')); });
  $('#ws-search').addEventListener('input', renderWorkspaces);

  $('#btn-new').addEventListener('click', () => {
    state.current = null;
    $$('.ws-item').forEach((el) => el.classList.remove('active'));
    $('#f-video').value = '';
    $('#f-title').value = '';
    $('#f-out').value = '';
    $('#video-meta').textContent = '支持 mp4 / mkv / flv / mov / avi / webm…';
    $('#result-card').classList.add('hidden');
    showView('studio');
    $('#f-video').focus();
  });

  $('#btn-browse').addEventListener('click', () => openBrowse($('#f-video').value ? '' : ''));
  $('#btn-pick').addEventListener('click', pickMedia);
  $('#btn-pick-sub').addEventListener('click', pickSubtitle);
  $('#btn-pick-out').addEventListener('click', pickOutDir);
  $('#br-close').addEventListener('click', () => $('#modal-browse').classList.add('hidden'));
  $('#br-cancel').addEventListener('click', () => $('#modal-browse').classList.add('hidden'));
  $('#br-up').addEventListener('click', () => browse(browsePath ? browsePath.replace(/[\\/][^\\/]+$/, '') || '' : ''));
  $('#btn-probe').addEventListener('click', probeVideo);
  $('#btn-download').addEventListener('click', downloadFromUrl);
  $('#f-url').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); downloadFromUrl(); }
  });
  $('#f-video').addEventListener('change', probeVideo);

  // 任何设置项改完都静默存一次：刷新页面不丢
  Object.values(FIELDS).forEach((sel) => {
    const el = $(sel);
    if (!el) return;
    el.addEventListener(el.tagName === 'SELECT' || el.type === 'checkbox' ? 'change' : 'blur',
      scheduleSettingsSave);
    if (sel === '#f-api-key' || sel === '#f-api-base' || sel === '#f-api-model') {
      el.addEventListener('input', scheduleSettingsSave);
    }
  });
  Object.values(CHECKS).forEach((sel) => {
    const el = $(sel);
    if (el) el.addEventListener('change', scheduleSettingsSave);
  });

  $('#f-skip').addEventListener('change', (e) => {
    $('#transcript-field').classList.toggle('hidden', !e.target.checked);
  });

  // 报告 / API
  $('#f-preset').addEventListener('change', (e) => {
    const preset = PRESETS.find((p) => p.id === e.target.value);
    try { localStorage.setItem('videotb-last-preset', e.target.value || ''); } catch (err) { /* 忽略 */ }
    if (!preset) return;
    applyPreset(preset);
    $('#f-preset').title = preset.note || preset.website || '';
    const keyState = preset.local ? '本地服务，Key 可留空'
      : preset.key_env_found ? `已用环境变量 ${preset.key_env_found}`
      : preset.has_key ? '已配置 Key' : '需要填 Key';
    toast(`${preset.name}：${preset.wire} · ${keyState}`);
  });
  $('#f-api-base').addEventListener('blur', () => {
    syncPreset();
    const t = $('#f-preset').value;
    if (t) {
      try { localStorage.setItem('videotb-last-preset', t); } catch (err) { /* 忽略 */ }
    }
  });
  $('#btn-llm-test').addEventListener('click', testLLM);
  $('#lb-ocr').addEventListener('click', ocrCurrentFrame);
  bindTemplateEditor();
  $('#f-template').addEventListener('change', () => {
    showTemplateHint();
    showAudiencePlan();
  });
  $('#f-audience').addEventListener('change', (event) => {
    const { value, checked } = event.target;
    const ids = state.audienceSelection || [];
    setAudienceSelection(value === 'auto' ? [] : (checked ? [...ids, value] : ids.filter((id) => id !== value)));
  });
  $('#f-export').addEventListener('change', () => {
    if ($('#f-export').value === 'pdf') $('#f-pdf').checked = true;
    showAudiencePlan();
  });
  $('#f-pdf').addEventListener('change', showAudiencePlan);
  $('#f-media').addEventListener('change', (e) => {
    const vision = e.target.value === 'vision';
    $('#f-vision-frames').disabled = !vision && e.target.value !== 'ocr';
    $('#f-vision-frames').style.opacity = vision ? '1' : '0.55';
  });

  $('#action-seg').addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    state.action = btn.dataset.action;
    showAudiencePlan();
    $$('#action-seg button').forEach((b) => b.classList.toggle('active', b === btn));
  });

  $('#btn-run').addEventListener('click', startRun);
  $('#btn-cancel').addEventListener('click', async () => {
    if (!state.job) return;
    await api(`/api/jobs/${state.job}/cancel`, { method: 'POST' }).catch(() => {});
    toast('已请求取消');
  });
  $('#btn-clear-log').addEventListener('click', () => {
    $('#console').innerHTML = '<span class="empty">等待任务…</span>';
    logSeen.clear();
  });

  document.addEventListener('keydown', (e) => {
    if ($('#template-dialog').open) return;
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); startRun(); }
    if (e.key === 'Escape') {
      // 顺序：灯箱 → 浏览弹窗 → 预览里的稿件
      if (!$('#lightbox').classList.contains('hidden')) { closeLightbox(); return; }
      if (!$('#modal-browse').classList.contains('hidden')) {
        $('#modal-browse').classList.add('hidden');
        return;
      }
      if (state.view === 'preview' && state.mdText) closePreview();
    }
    if (!$('#lightbox').classList.contains('hidden')) {
      if (e.key === 'ArrowLeft') stepLightbox(-1);
      if (e.key === 'ArrowRight') stepLightbox(1);
    }
  });

  $('#btn-pv-close')?.addEventListener('click', () => closePreview());

  $('#lb-close').addEventListener('click', closeLightbox);
  $('#lb-prev').addEventListener('click', () => stepLightbox(-1));
  $('#lb-next').addEventListener('click', () => stepLightbox(1));
  $('#lightbox').addEventListener('click', (e) => { if (e.target.id === 'lightbox') closeLightbox(); });

  $('#pv-select').addEventListener('change', (e) => loadMarkdown(e.target.value));
  $('#btn-pv-refresh').addEventListener('click', () => { loadMarkdown(state.mdName); toast('已刷新'); });
  $('#fr-filter').addEventListener('input', renderGallery);
  $('#btn-reload-files').addEventListener('click', loadFiles);

  // 文件表：点表头排序（再点一次反向），选过的列记在 localStorage
  $$('#view-files th[data-sort]').forEach((th) => th.addEventListener('click', () => {
    const key = th.dataset.sort;
    if (state.fileSort.key === key) {
      state.fileSort.dir = state.fileSort.dir === 'asc' ? 'desc' : 'asc';
    } else {
      state.fileSort = { key, dir: key === 'name' ? 'asc' : 'desc' };
    }
    saveFileSort();
    markSortHeaders();
    renderFileRows();
  }));
  $('#btn-zip').addEventListener('click', () => {
    if (!state.current) return toast('先选工作区', 'err');
    window.open(`/api/ws/${encodeURIComponent(state.current)}/zip`, '_blank');
  });
  $('#btn-delete-ws').addEventListener('click', async () => {
    if (!state.current) return;
    if (!confirm(`删除工作区 ${state.current}？此操作不可撤销。`)) return;
    await api(`/api/ws/${encodeURIComponent(state.current)}`, { method: 'DELETE' });
    state.current = null; state.ws = null;
    await loadState();
    showView('studio');
    toast('已删除', 'ok');
  });

  $('#btn-open-preview').addEventListener('click', () => showView('preview'));
  $('#btn-open-frames').addEventListener('click', () => showView('frames'));
  $('#btn-open-files').addEventListener('click', () => showView('files'));
}

/** 回放某个作业（刷新页面后仍能看到上一次运行的日志）。 */
async function replayJob(jobId) {
  try {
    const data = await api(`/api/jobs/${encodeURIComponent(jobId)}?since=0`);
    const job = data.job;
    state.job = job.id;
    $('#console').innerHTML = '';
    logSeen.clear();
    appendLogs(job.logs);
    state.cursor = job.log_count || 0;
    $('#progress').firstElementChild.style.width = `${(job.progress * 100).toFixed(1)}%`;
    $('#run-stage').textContent = job.stage_label || job.message || '—';
    $('#run-elapsed').textContent = `${(job.elapsed || 0).toFixed(1)}s`;
    updateSteps(job.stage, job.done_stages || []);
    const pill = $('#run-pill');
    pill.classList.remove('hidden');
    pill.className = `pill ${job.status === 'done' ? 'done' : job.status === 'error' ? 'error' : 'running'}`;
    pill.innerHTML = job.status === 'done' ? '✓ 完成' : job.status === 'error' ? '✕ 失败'
      : job.status === 'canceled' ? '⊘ 已取消' : '<span class="spinner"></span> 运行中';
    if (job.result && job.result.frames !== undefined) {
      $('#result-card').classList.remove('hidden');
      $('#r-frames').textContent = job.result.frames;
      $('#r-elapsed').textContent = (job.elapsed || 0).toFixed(1);
      if (job.result.report?.engine === 'presets') {
        renderDeliveries(job.result.name, job.result.report.deliveries, job.result.report.delivery_attempts);
      }
    }
  } catch (err) {
    /* 作业已过期（服务重启后内存清空）时静默忽略 */
  }
}

/* ---------------------------------------------------------------- 启动 */
(async function boot() {
  const params = new URLSearchParams(location.search);
  const themeParam = params.get('theme');
  if (themeParam === 'light' || themeParam === 'dark') state.theme = themeParam;
  applyTheme();
  bindEvents();
  try {
    await loadTemplates();
    await loadMediaInfo();
    await loadState();
    const wantWs = params.get('ws');
    const wantView = params.get('view') || 'studio';
    const first = state.workspaces[0];
    if (first) {
      $('#cnt-frames').textContent = first.frames;
      $('#cnt-md').textContent = first.markdown.length;
    }
    const target = wantWs && state.workspaces.some((w) => w.name === wantWs) ? wantWs
      : (wantView !== 'studio' && first ? first.name : null);
    if (target) await openWorkspace(target, wantView);
    else showView(wantView);
    if (params.get('modal') === 'browse') openBrowse('');
    if (params.get('job')) replayJob(params.get('job'));
    // ?view=frames&lightbox=3&ocr=1 —— 直接打开某一帧的灯箱并跑 OCR（演示/排查用）
    if (params.get('lightbox') !== null && params.get('lightbox') !== undefined) {
      const idx = Number(params.get('lightbox') || 0);
      if (state.frames.length) {
        const i = Math.max(0, Math.min(idx, state.frames.length - 1));
        openLightbox(state.frames.map((f) => f.url), i, state.frames[i].label);
        if (params.get('ocr')) ocrCurrentFrame();
      }
    }
  } catch (err) {
    toast(`连接服务失败：${err.message}`, 'err');
  }
})();
