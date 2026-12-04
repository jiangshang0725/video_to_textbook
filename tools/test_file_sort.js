// 文件表排序自检：把 app.js 里的排序逻辑抠出来单跑，验证升降序与「目录置顶」
//   node tools/test_file_sort.js
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const src = fs.readFileSync(path.join(ROOT, 'src/videotb/server/static/app.js'), 'utf8');
const start = src.indexOf('/* ---------------------------------------------------------------- 文件排序 */');
const end = src.indexOf('function renderFileRows()');
if (start < 0 || end < 0) {
  console.error('找不到排序代码块（app.js 结构变了？）');
  process.exit(1);
}

const block = src.slice(start, end);
const store = {};
const localStorage = {
  getItem: (k) => (k in store ? store[k] : null),
  setItem: (k, v) => { store[k] = String(v); },
};
const state = {};
const $$ = () => [];
const factory = new Function('localStorage', 'state', '$$',
  `${block}\nreturn { sortFileRows, state, saveFileSort };`);
const { sortFileRows, state: s } = factory(localStorage, state, $$);

const rows = [
  { kind: 'dir', name: 'zzz_dir' },
  { kind: 'dir', name: 'aaa_dir' },
  { kind: 'file', name: 'lesson.md', size: 300, mtime_ts: 100 },
  { kind: 'file', name: 'lesson.ipynb', size: 100, mtime_ts: 300 },
  { kind: 'file', name: 'rough.md', size: 200, mtime_ts: 200 },
];

const names = (list) => list.map((r) => r.name).join(',');

s.fileSort = { key: 'name', dir: 'asc' };
const byName = names(sortFileRows(rows));
s.fileSort = { key: 'size', dir: 'desc' };
const bySize = names(sortFileRows(rows));
s.fileSort = { key: 'mtime', dir: 'desc' };
const byTime = names(sortFileRows(rows));
s.fileSort = { key: 'mtime', dir: 'asc' };
const byTimeAsc = names(sortFileRows(rows));
s.fileSort = { key: 'name', dir: 'desc' };
const byNameDesc = names(sortFileRows(rows));

const checks = [
  ['名称升序 + 目录置顶', byName === 'aaa_dir,zzz_dir,lesson.ipynb,lesson.md,rough.md', byName],
  ['大小降序 + 目录置顶', bySize === 'aaa_dir,zzz_dir,lesson.md,rough.md,lesson.ipynb', bySize],
  ['时间降序（最新在前）', byTime === 'aaa_dir,zzz_dir,lesson.ipynb,rough.md,lesson.md', byTime],
  ['时间升序', byTimeAsc === 'aaa_dir,zzz_dir,lesson.md,rough.md,lesson.ipynb', byTimeAsc],
  ['名称降序（目录仍置顶）', byNameDesc === 'aaa_dir,zzz_dir,rough.md,lesson.md,lesson.ipynb', byNameDesc],
];

let failed = 0;
for (const [name, ok, detail] of checks) {
  console.log(`${ok ? '[OK]  ' : '[FAIL]'} ${name} ｜ ${detail}`);
  if (!ok) failed += 1;
}
console.log(failed ? `\n失败 ${failed} 项` : '\n全部通过');
process.exit(failed ? 1 : 0);
