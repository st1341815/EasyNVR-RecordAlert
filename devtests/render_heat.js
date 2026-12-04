#!/usr/bin/env node
/* 统计图前端渲染自检（v1.3.0 热力图按通道分块 / v1.4.0 在线率也按通道）。
 *
 * 从 index.html 里把 esc / barChart / barsAvg / pctChart / heatBg / heatBlock /
 * cellsAvg / heatTable 原样抠出来（抠不到就直接报错，改函数名或挪位置也会被这条
 * 抓到），喂 stats.build() 的真实输出渲染一遍，检查：
 *   · 热力图多日默认按通道：块数 == 通道数、每块 td 数 == 天数 × 24、标题带「平均」
 *   · 切「汇总」：只剩一张表，没有分块
 *   · 单日视图（行本来就是通道）：不出现分块
 *   · 在线率柱状图同样按通道：每块柱数 == 桶数、标题带平均在线率；汇总只剩一张图
 *   · null（今天还没走到的小时）渲染成透明，0 渲染成最浅一档
 *   · 手拼 HTML 的标签开闭平衡
 *
 * 先跑 python3 devtests/gen_fixture.py 生成 /tmp/fixture_heat.json 与 /tmp/fixture_gaps.json。
 */
const fs = require('fs');
const path = require('path');

const HTML = path.join(__dirname, '..', 'erm', 'app', 'www', 'index.html');
const FIX_MULTI = '/tmp/fixture_heat.json';
const FIX_SINGLE = '/tmp/fixture_gaps.json';
const src = fs.readFileSync(HTML, 'utf8');
const dMulti = JSON.parse(fs.readFileSync(FIX_MULTI, 'utf8'));
const dSingle = JSON.parse(fs.readFileSync(FIX_SINGLE, 'utf8'));

const FAILS = [];
function check(name, ok, detail) {
  console.log((ok ? '  PASS  ' : '  FAIL  ') + name + (detail ? '   ' + detail : ''));
  if (!ok) FAILS.push(name);
}

function grab(name) {
  const i = src.indexOf('function ' + name + '(');
  if (i < 0) throw new Error('没找到 function ' + name);
  const end = src.indexOf('\n}', i);
  if (end < 0) throw new Error('function ' + name + ' 没找到顶格结尾');
  return src.slice(i, end + 2);
}

/* 口径开关是全局状态（chartMode 里改），测试里直接改这个变量 */
const code = "let CHART_MODE = 'channel';\n" +
  "function clampPct(x){ return Math.max(0, Math.min(100, Number(x) || 0)); }\n" +
  ['esc', 'barChart', 'barsAvg', 'pctChart',
   'heatBg', 'heatBlock', 'cellsAvg', 'heatTable'].map(grab).join('\n\n');
const api = new Function(code + '\nreturn {heatTable: heatTable, pctChart: pctChart, ' +
  'setMode: function(m){ CHART_MODE = m; }};')();

const count = (s, sub) => s.split(sub).length - 1;

function tagBalance(html, tag) {
  const open = count(html, '<' + tag);
  const close = count(html, '</' + tag + '>');
  return open === close;
}

const heat = dMulti.heat;
const nDays = heat.rows.length;
const nCh = (heat.by_channel || []).length;

console.log('-- 热力图 · 多日视图 · 按通道（默认口径）');
api.setMode('channel');
let h = api.heatTable(heat);
check('块数 = 通道数', count(h, 'class="heatgrp"') === nCh,
      'got ' + count(h, 'class="heatgrp"') + ', want ' + nCh);
check('每块一张表', count(h, '<table') === nCh, 'got ' + count(h, '<table'));
check('总 td 数 = 通道数 × 天数 × 24',
      count(h, '<td') === nCh * nDays * 24,
      'got ' + count(h, '<td') + ', want ' + nCh * nDays * 24);
check('热力图不再自己画口径开关（开关统一在在线率标题行）',
      count(h, 'data-mode="') === 0);
check('块标题带平均覆盖率或目录不存在',
      count(h, 'class="grp-hd"') === nCh && /平均 \d+%|目录不存在/.test(h));
check('legend 只出现一次', count(h, 'class="legend"') === 1);
check('table 标签平衡', tagBalance(h, 'table'));
check('tr 标签平衡', tagBalance(h, 'tr'));
check('td 标签平衡', tagBalance(h, 'td'));

// 空值 / 零值：今天还没走到的小时是 null → 透明；0 → 最浅一档
const flat = (heat.by_channel || []).reduce((a, b) => a.concat(b.cells), []);
const hasNull = flat.some(line => line.some(v => v === null));
const hasZero = flat.some(line => line.some(v => v === 0));
check('fixture 里既有 null 也有 0（否则下面两条白测）', hasNull && hasZero);
check('null 渲染成透明', h.indexOf('background:transparent') > 0);
check('0 渲染成最浅一档', h.indexOf('background:var(--heat-0)') > 0);

console.log('-- 热力图 · 多日视图 · 汇总');
api.setMode('sum');
h = api.heatTable(heat);
check('汇总不出现分块', count(h, 'class="heatgrp"') === 0);
check('汇总只有一张表', count(h, '<table') === 1);
check('汇总 td 数 = 天数 × 24', count(h, '<td') === nDays * 24,
      'got ' + count(h, '<td'));

console.log('-- 热力图 · 单日视图（行本来就是通道）');
api.setMode('channel');
h = api.heatTable(dSingle.heat);
check('单日没有分块', count(h, 'class="heatgrp"') === 0);
check('单日只有一张表', count(h, '<table') === 1);
check('单日行数 = 通道数',
      count(h, '<tr>') - 1 === (dSingle.channels || []).length,
      'got ' + (count(h, '<tr>') - 1) + ', want ' + (dSingle.channels || []).length);

console.log('-- 在线率柱状图 · 多日视图 · 按通道');
api.setMode('channel');
h = api.pctChart(dMulti);
const nPctCh = (dMulti.bars_by_channel || []).length;
check('块数 = 通道数', count(h, 'class="chartgrp"') === nPctCh,
      'got ' + count(h, 'class="chartgrp"') + ', want ' + nPctCh);
check('每块柱数 = 天数', count(h, 'class="col"') === nPctCh * nDays,
      'got ' + count(h, 'class="col"') + ', want ' + nPctCh * nDays);
check('每块标题带通道名与平均在线率',
      count(h, 'class="grp-hd"') === nPctCh && /平均 \d+\.\d%/.test(h));
check('柱状图不画口径开关', count(h, 'data-mode="') === 0);
check('chart / cols 标签平衡', tagBalance(h, 'div'));

console.log('-- 在线率柱状图 · 多日视图 · 汇总');
api.setMode('sum');
h = api.pctChart(dMulti);
check('汇总不出现分块', count(h, 'class="chartgrp"') === 0);
check('汇总只有一张图', count(h, 'class="cols"') === 1);
check('汇总柱数 = 天数', count(h, 'class="col"') === nDays,
      'got ' + count(h, 'class="col"'));

console.log('-- 在线率柱状图 · 单日视图 · 按通道');
api.setMode('channel');
h = api.pctChart(dSingle);
const nHour = dSingle.bucket_count;
check('单日也按通道分块', count(h, 'class="chartgrp"') === nPctCh);
check('每块柱数 = 小时桶数', count(h, 'class="col"') === nPctCh * nHour,
      'got ' + count(h, 'class="col"') + ', want ' + nPctCh * nHour);
check('柱状图 div 标签平衡', tagBalance(h, 'div'));

if (FAILS.length) {
  console.log('\n❌ 失败 ' + FAILS.length + ' 项');
  process.exit(1);
}
console.log('\n✅ 统计图渲染自检全部通过  RENDER_HEAT_OK');
