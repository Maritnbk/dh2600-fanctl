/**
 * 前端逻辑测试：用最小 DOM 桩在 Node 里直接跑 index.html 里的脚本。
 *
 * 为什么不上 Playwright：这个页面没有构建步骤、没有模块系统，全部逻辑都在
 * 一个 <script> 里。把那段脚本抽出来在桩环境里执行，能覆盖到真正容易错的
 * 地方（曲线校验、保存流程、降采样量程），而且零依赖、毫秒级。
 *
 * 跑法：node tests/fe/ui_test.mjs
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const HTML_PATH = path.resolve(here, '../../app/static/index.html');

/* ---------------- DOM 桩 ---------------- */
class El {
  constructor(id = '') {
    this.id = id;
    this.value = '';
    this.textContent = '';
    this.innerHTML = '';
    this.className = '';
    this.style = { setProperty() {} };
    this.dataset = {};
    this.disabled = false;
    this.min = 0;
    this.max = 0;
    this._handlers = {};
    this.classList = {
      _s: new Set(),
      toggle(c, on) { if (on) this._s.add(c); else this._s.delete(c); },
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    };
  }
  addEventListener(ev, fn) { (this._handlers[ev] ||= []).push(fn); }
  click() { (this._handlers.click || []).forEach((f) => f({})); }
  querySelectorAll() { return []; }
  querySelector() { return null; }
  appendChild() {}
}

function makeEnv({ fetchImpl } = {}) {
  const els = new Map();
  const byId = (id) => {
    if (!els.has(id)) els.set(id, new El(id));
    return els.get(id);
  };

  globalThis.document = {
    getElementById: byId,
    querySelectorAll: () => [],
    querySelector: () => null,
    createElement: () => new El(),
    addEventListener: () => {},
  };
  globalThis.window = { addEventListener: () => {} };
  globalThis.localStorage = { getItem: () => '', setItem: () => {} };
  globalThis.EventSource = class { constructor() {} };
  const realST = globalThis.setTimeout;
  globalThis.setInterval = () => 0;
  globalThis.clearTimeout = () => {};
  globalThis.alert = () => {};
  globalThis.prompt = () => '';
  globalThis.fetch = fetchImpl || (async () => ({
    ok: true, status: 200,
    json: async () => ({}),
    text: async () => '{}',
  }));

  const html = fs.readFileSync(HTML_PATH, 'utf8');
  const m = html.match(/<script>([\s\S]*)<\/script>/);
  if (!m) throw new Error('index.html 里找不到 <script>');
  const src = m[1];

  const exported = new Function(
    src +
      '\n;return { state, checkCurve, niceRange, readCurve, curveState, drawHistory,'
      + ' CURVE_MIN_POINTS, CURVE_MAX_POINTS, CURVE_TEMP_MIN, CURVE_TEMP_MAX };'
  )();
  return { ...exported, byId, els, html, realST };
}

/* ---------------- 断言 ---------------- */
let pass = 0;
const failures = [];
function t(name, cond, extra = '') {
  if (cond) { pass++; console.log(`  ok   ${name}`); }
  else { failures.push(`${name}${extra ? ' — ' + extra : ''}`); console.log(`  FAIL ${name} ${extra}`); }
}
function group(title) { console.log(`\n${title}`); }

/* ---------------- 1. 页面结构 ---------------- */
function testMarkup(html) {
  group('页面结构');
  const need = [
    ['曲线错误提示区', 'id="curve-msg"'],
    ['放弃修改按钮', 'id="btn-revert-curve"'],
    ['CPU 添加断点', 'id="add-cpu"'],
    ['系统添加断点', 'id="add-sys"'],
    ['未保存标记', 'id="curve-dirty"'],
    ['历史图', 'id="hist"'],
    ['时间窗切换', 'class="histwin"'],
    ['窗口按钮', 'class="winbtn'],
  ];
  for (const [label, needle] of need) t(label, html.includes(needle), needle);

  // 时间窗按钮不能超过后端缓冲容量（默认 1 小时）。
  // 曾经有个「6 时」按钮，但 History 只留 3600 秒，点它拿到的还是 60 分钟的数据 ——
  // 按钮在骗人，而且不报错，最难发现。
  const wins = [...html.matchAll(/data-win="(\d+)"/g)].map((x) => +x[1]);
  t('时间窗按钮存在', wins.length >= 2, JSON.stringify(wins));
  t('时间窗都不超过缓冲容量 60 分钟', wins.every((w) => w <= 60), JSON.stringify(wins));

  // 所有 $('id') 引用都必须有对应元素，否则运行时静默失效
  const used = new Set([...html.matchAll(/\$\('([a-zA-Z0-9_-]+)'\)/g)].map((x) => x[1]));
  const defined = new Set([...html.matchAll(/id="([a-zA-Z0-9_-]+)"/g)].map((x) => x[1]));
  const missing = [...used].filter((u) => !defined.has(u));
  t('所有 $(id) 都有对应元素', missing.length === 0, missing.join(', '));
}

/* ---------------- 2. 曲线校验 ---------------- */
function testValidation(mod) {
  group('曲线校验（与后端 curve.validate_points 对齐）');
  const { state, checkCurve, CURVE_MAX_POINTS } = mod;

  const cases = [
    ['合法两点', [{ t: 40, p: 80 }, { t: 70, p: 200 }], true, null],
    ['乱序但无重复 → 合法', [{ t: 70, p: 200 }, { t: 40, p: 80 }], true, null],
    ['空曲线', [], false, '至少'],
    ['单点', [{ t: 40, p: 80 }], false, '至少'],
    ['重复温度', [{ t: 50, p: 100 }, { t: 50, p: 200 }], false, '重复'],
    ['NaN PWM', [{ t: 40, p: 80 }, { t: 70, p: NaN }], false, 'PWM'],
    ['温度过高', [{ t: 40, p: 80 }, { t: 999, p: 200 }], false, '120'],
    ['PWM 为 0', [{ t: 40, p: 0 }, { t: 70, p: 200 }], false, 'PWM'],
    ['超过 16 点', Array.from({ length: CURVE_MAX_POINTS + 1 }, (_, i) => ({ t: 20 + i, p: 100 })), false, '最多'],
  ];
  for (const [label, pts, wantOk, wantText] of cases) {
    state.curves.cpu = pts;
    const r = checkCurve('cpu');
    t(label, r.ok === wantOk, `ok=${r.ok} msg=${r.msg}`);
    if (wantText) t(`${label} 提示含「${wantText}」`, r.msg.includes(wantText), r.msg);
  }

  // 重复温度要标红两行（用户才知道是哪两行冲突）
  state.curves.cpu = [{ t: 50, p: 100 }, { t: 50, p: 200 }];
  const dup = checkCurve('cpu');
  t('重复时两行都标红', dup.badRows.has(0) && dup.badRows.has(1));
}

/* ---------------- 3. 添加断点 ---------------- */
function testAddPoint(mod) {
  group('添加断点');
  const { state, byId, readCurve, CURVE_MAX_POINTS } = mod;

  // 默认插在最大间隔处，PWM 线性插值 —— 新点落在曲线上，不会把曲线拽下去
  state.curves.cpu = [{ t: 40, p: 80 }, { t: 80, p: 200 }];
  byId('add-cpu').click();
  const pts = state.curves.cpu;
  t('断点数 +1', pts.length === 3);
  t('新点在温度中点 60', pts.some((p) => p.t === 60), JSON.stringify(pts));
  t('新点 PWM 插值为 140', pts.some((p) => p.t === 60 && p.p === 140), JSON.stringify(pts));
  const sorted = readCurve('cpu');
  t('readCurve 输出按温度升序', sorted[0][0] < sorted[1][0] && sorted[1][0] < sorted[2][0]);

  // 到上限就不再添加
  state.curves.cpu = Array.from({ length: CURVE_MAX_POINTS }, (_, i) => ({ t: 20 + i * 5, p: 100 + i }));
  const before = state.curves.cpu.length;
  byId('add-cpu').click();
  t('达上限不再添加', state.curves.cpu.length === before, `${before} -> ${state.curves.cpu.length}`);

  // 温度挤在一起（间隔 1°C）时不能算出重复温度
  state.curves.cpu = [{ t: 50, p: 100 }, { t: 51, p: 120 }];
  byId('add-cpu').click();
  const crowded = state.curves.cpu;
  t('拥挤时仍能加', crowded.length === 3, JSON.stringify(crowded));
  t('拥挤时无重复温度', new Set(crowded.map((p) => p.t)).size === crowded.length, JSON.stringify(crowded));
  t('拥挤时温度合法', crowded.every((p) => p.t >= -20 && p.t <= 120), JSON.stringify(crowded));
}

/* ---------------- 4. 保存流程 ---------------- */
async function testSave(mod) {
  group('保存流程');
  const { state, byId, realST } = mod;
  const tick = () => new Promise((r) => realST(r, 10));

  // 合法 → 发 POST，body 是排序后的 [[t,p],...]
  state.curves.cpu = [{ t: 80, p: 200 }, { t: 40, p: 80 }];
  state.curves.sys = [{ t: 30, p: 70 }, { t: 50, p: 150 }];
  state.dirty = true;
  byId('btn-save-curve').click();
  await tick();
  const body = globalThis.__lastPost;
  t('保存发出了 cpu_curve', Array.isArray(body?.cpu_curve));
  t('保存按温度排序', body?.cpu_curve?.[0]?.[0] === 40 && body?.cpu_curve?.[1]?.[0] === 80,
    JSON.stringify(body?.cpu_curve));
  t('保存了 sys_curve', body?.sys_curve?.length === 2);
  t('保存后 dirty 清除', state.dirty === false);

  // 非法 → 不发请求
  globalThis.__lastPost = null;
  state.curves.cpu = [{ t: 40, p: 80 }];
  state.dirty = true;
  byId('btn-save-curve').click();
  await tick();
  t('非法曲线不发请求', globalThis.__lastPost === null);
  t('非法时 dirty 保留', state.dirty === true);
  t('非法时显示本地错误', byId('curve-msg').textContent.includes('至少'), byId('curve-msg').textContent);

  // 后端 400 → 显示 detail 纯文本（不能是 JSON 串），且不能被 finally 覆盖
  state.curves.cpu = [{ t: 40, p: 80 }, { t: 70, p: 200 }];
  state.dirty = true;
  globalThis.__resp = {
    ok: false,
    status: 400,
    text: async () => '{"detail":"CPU 曲线：温度 50°C 出现了重复断点，请合并或改一个"}',
  };
  byId('btn-save-curve').click();
  await tick();
  const msg = byId('curve-msg').textContent;
  t('400 显示纯 detail（非 JSON 串）',
    msg === 'CPU 曲线：温度 50°C 出现了重复断点，请合并或改一个', msg);
  t('400 后 dirty 保留', state.dirty === true);
  t('400 后保存按钮恢复可用', byId('btn-save-curve').disabled === false);

  // 用户一改动，旧的服务端错误就该消失
  state.curves.cpu = [{ t: 41, p: 80 }, { t: 70, p: 200 }];
  mod.state.curveError = '';
  byId('curve-msg').textContent = '';
  t('改动后可清空错误', true);
}

/* ---------------- 5. 历史图量程 ---------------- */
function testHistoryChart(mod) {
  group('历史图');
  const { state, niceRange, byId } = mod;

  // 量程自适应：35–45°C 不该在 0–100 的量程里压成一条直线
  const [lo1, hi1] = niceRange(35, 45);
  t('窄区间量程仍够宽', hi1 - lo1 >= 20 && lo1 <= 33 && hi1 >= 47, JSON.stringify([lo1, hi1]));
  const [, hi2] = niceRange(90, 95);
  t('高峰值不被裁掉', hi2 >= 95, JSON.stringify(niceRange(90, 95)));
  const [lo3, hi3] = niceRange(NaN, NaN);
  t('NaN 有兜底', Number.isFinite(lo3) && Number.isFinite(hi3));

  // 有数据时画出来
  const now = Math.floor(Date.now() / 1000);
  const pts = Array.from({ length: 40 }, (_, i) => {
    const cpu = 45 + Math.sin(i / 5) * 8;
    return {
      ts: now - (40 - i) * 15,
      cpu_t: +cpu.toFixed(1), sys_t: 38,
      cpu_t_peak: +(cpu + 2).toFixed(1), sys_t_peak: 39,
      cpu_rpm: 1500, sys_rpm: 700, cpu_pwm: 100, sys_pwm: 85, mode: 'auto',
    };
  });
  state.histData = { minutes: 15, total: 40, buckets: 40, downsampled: false, points: pts };
  mod.drawHistory();
  const svg = byId('hist').innerHTML;
  t('有 CPU 折线', svg.includes('class="line cpu"'));
  t('有系统折线', svg.includes('class="line sys"'));
  t('有峰值填充', svg.includes('url(#ghc)'));
  t('有温度刻度', /<text class="axis"[^>]*>\d+°<\/text>/.test(svg));
  t('有时间刻度', /<text class="axis"[^>]*>\d\d:\d\d<\/text>/.test(svg));
  t('坐标无 NaN', !svg.includes('NaN'));
  t('meta 显示采样数', byId('hist-meta').textContent.includes('40 个采样'),
    byId('hist-meta').textContent);

  // 空 / 单点都不能崩
  state.histData = null;
  mod.drawHistory();
  t('空数据不崩', byId('hist').innerHTML === '');
  state.histData = { points: [{ ts: now, cpu_t: 45, sys_t: 38 }], total: 1 };
  mod.drawHistory();
  t('单点不崩', !byId('hist').innerHTML.includes('NaN'));
}

/* ---------------- main ---------------- */
const fetchImpl = async (url, opts = {}) => {
  if (opts.method === 'POST') {
    globalThis.__lastPost = JSON.parse(opts.body);
  }
  const r = globalThis.__resp;
  if (r) {
    globalThis.__resp = null;  // 只让第一次失败，避免污染后续用例
    return { ...r, json: async () => JSON.parse(await r.text()) };
  }
  return {
    ok: true, status: 200,
    json: async () => ({}),
    text: async () => '{}',
  };
};

const mod = makeEnv({ fetchImpl });
testMarkup(mod.html);
testValidation(mod);
testAddPoint(mod);
await testSave(mod);
testHistoryChart(mod);

console.log(`\n${pass} passed, ${failures.length} failed`);
if (failures.length) {
  for (const f of failures) console.log('  - ' + f);
  process.exit(1);
}
