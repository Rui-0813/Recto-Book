/* 启动：书架 / 阅读 两态，滚动 / 翻页 两种呈现。
 *
 * 四种组合里，「呈现方式」是**唯一不碰数据层的东西**：
 * 换滚动还是翻页，内容层、结构层、标注层一个字节都不动。
 * 这是四层分层的第一次实战检验。
 *
 * 页脚的进度**不用页码** —— 已决定取消页码，因为页码是"绝对计数"，
 * 调字号、调版心任意一项都会让它漂移，而**会漂移的坐标等于没有坐标**。
 * 改用比例：分子分母同比例放大，所以**排版无关**。
 */

import {
  renderReader, renderChapterStart, appendUnit, pointsForUnit,
} from './reader.js?v=58';
import { renderMarkdown, inlineHtml } from './md.js?v=55';
import { renderToc, markCurrent } from './toc.js?v=39';
import { renderShelf, markCurrentBook, aiFilterOptions, activeAiFilter,
         filterRowVisible, setAiFilter, TRASH_FILTER } from './shelf.js?v=60';
import { reviewAssignments, organizeSettings } from './organize.js?v=3';
import { booksSharingSession } from './sessionbooks.js?v=1';
import { openCard, resetRail, openAnnotationCard, closeAnnotationCard } from './rail.js?v=56';
import { collectBlocks, paginate, showPage } from './pager.js?v=42';
import { installRailWidth } from './railwidth.js?v=39';
import { showMenu, askText, confirmDelete, confirmAction, info } from './editmenu.js?v=50';
import { openSettings } from './settings.js?v=16';
import { rawBlockId } from './anchor.js?v=44';
import {
  KINDS, install as installMarks, loadFor as loadMarks,
  all as allMarks, openThreadOf as openMarkThread,
  setReadOnly, refreshIndex,
} from './marks.js?v=59';   // ?v= 换个 URL，绕开浏览器对旧模块的缓存
import { createLive } from './live.js?v=8';
import { createTutorPlan } from './tutorplan.js?v=3';
import { openImport, openImportShare } from './importer.js?v=6';
import { openBookmarkDialog } from './bookmark.js?v=1';
import { installSearchScope } from './scope.js?v=2';
import { foundUpdate, checkForUpdate, promptAndOpenUpdate } from './updatecheck.js?v=3';
import { openAnnCatalog } from './annlist.js?v=10';
import { prefillThread } from './thread.js?v=50';
import { t, lang, initI18n, applyStatic, fmtChars, fmtNumber } from './i18n.js?v=5';
import { apiError } from './errors.js?v=1';

// 字典是异步取的，所以启动在顶层等它一次。失败也不阻塞（i18n 内部会兜底）。
await initI18n();
applyStatic();

const KEY_BOOK = 'acb.book';        // 上次读的书 —— 相当于「自动续读」
const KEY_FS = 'acb.fontSize';      // 滚动模式的字号
const KEY_LINES = 'acb.pageLines';  // 每页行数的**基准值**（翻页模式下会被自动调整充实）
const KEY_MEASURE = 'acb.measure';  // 每行多少字（版心宽度）—— 翻页模式下的字号旋钮
const KEY_MODE = 'acb.mode';        // scroll | page
//: 教程是否已经自动打开过。**不能复用 KEY_BOOK**：回到书架时
//: showShelf() 会删掉 KEY_BOOK，那会让每次启动都重开教程。
//: 按语言分开记 —— 切到英文之后，那本《Getting Started》应该也能自动
//: 打开一次，而不是被中文那本的"已读"标记吞掉。
const KEY_TUTORIAL_SEEN = 'acb.tutorialSeen';

let payload = null;
let units = [];
let measurePoints = [];             // 由 reader 建好：每个 Markdown 块的起点，带字符偏移
let library = null;
let currentBook = null;
let searchScope = null;             // 右栏搜索的范围筛选（在搜索区安装）
//: 快速切书时的请求序号。**晚到的旧响应必须作废** ——
//: 否则 A 书的 payload 会盖掉刚打开的 B 书（用户看到的是“点了没反应”）。
let openSeq = 0;

//: 当前这本是不是「书内对话」—— live 书强制滚动、不能翻页、不能改结构。
let liveMode = false;
//: 当前这本是不是内置教程 —— 只读：右键菜单、AI 重新分章全部隐藏。
let builtinMode = false;
//: 正在流式生长的那个 assistant 单元（还没有对应的 payload 单元时是 null）。
let liveAnswer = null;
let livePaintTimer = null;
let followLive = false;             // 流式期间是否跟随到底部
let liveErrorEl = null;

//: 「AI 重新分章」一次可能要跑几分钟（每场一次调用，串行）。
//: 跑的时候既不能重复触发（会重复花钱），也不能让用户以为没反应。
let rechapterRunning = false;
//: 「AI 归置」同样要防重复点击 —— plan 阶段会真的花钱。
let organizeRunning = false;
let busyEl = null;

let mode = localStorage.getItem(KEY_MODE) === 'page' ? 'page' : 'scroll';
let blocks = [];                    // 摊平后的「可分页的块」—— 粒度是段落，不是整条消息
let pages = null;                   // 翻页模式下的分页结果
let overflowing = new Set();        // 哪些页装不下（单块高过一页）
let pageIndex = 0;
let natSize = { w: 0, h: 0 };       // 纸在**未缩放**时的尺寸
let autoLines = 0;                  // 自动算出来的每页行数（仅供调试查看）

const $ = (id) => document.getElementById(id);

// ── 字号 / 行数 ────────────────────────────────────────────────────
//
// 两种模式下「什么决定字的大小」不一样，所以同一个按钮调不同的东西：
//   滚动模式：纸宽固定，调 --font-size（字变大，每行字变少）
//   翻页模式：纸撑满窗口，调 --page-lines（行数少 = 字变大）
//
// 为什么翻页模式下调字号没用：缩放后字号 = F × k，而
// k = 可用高 ÷ 纸高 ≈ 可用高 ÷ (行数 × 行高 × F) —— F 被约掉了。
// 这不是缺陷，是「纸的大小由窗口定」的必然结果。

function applyFontSize(px) {
  px = Math.min(24, Math.max(13, px));
  document.documentElement.style.setProperty('--font-size', px + 'px');
  localStorage.setItem(KEY_FS, String(px));
  relayout();
  // 滚动模式下纸的自然宽度变了（relayout 在这里是空操作），自动宽度要重算。
  railAuto.apply();
}

function applyPageLines(n) {
  n = Math.min(40, Math.max(10, n));
  document.documentElement.style.setProperty('--page-lines', String(n));
  localStorage.setItem(KEY_LINES, String(n));
  relayout();
}

function bumpSize(dir) {
  if (mode === 'page') {
    // 翻页模式下，字的大小由「**每页多少行**」决定。
    //
    // 纸是按高度缩放的：行数越少 → 纸的自然高度越矮 → 缩放到填满窗口的倍数越大
    // → 字就越大。反之亦然。
    //
    // ⚠ 这里原来调的是 --measure（每行多少字）—— 那只会让**纸变宽**，字一点不变大。
    // 当初这么写是因为行数在自动算、不受控；行数改成固定之后理由就不成立了。
    applyPageLines(parseInt(localStorage.getItem(KEY_LINES) || '24', 10) - dir);
  } else {
    applyFontSize(parseInt(localStorage.getItem(KEY_FS) || '17', 10) + dir);
  }
}

function applyMeasure(em) {
  em = Math.min(40, Math.max(25, em));
  document.documentElement.style.setProperty('--measure', em + 'em');
  localStorage.setItem(KEY_MEASURE, String(em));
  relayout();
}

// ── 当前位置 ──────────────────────────────────────────────────────
//
// 两条必须同时成立，缺一条就会出现「刚进新章却显示上一章 100%」：
//
//  ① **章以「章首标记」为准，不以「当前段落」为准。**
//     章首有一段留白 + 标题，约 137px 高。此时读者已经在读新章了，
//     但新章第一段还压在阅读线以下 —— 若以段落为准，这段时间会
//     误判成还在上一章，于是显示「上一章 100%」。
//
//  ② **已读字数要夹在本章范围内。**
//     跨章那一瞬间，"当前段落"可能还属于上一章。夹一下就成了
//     「新章 0%」—— 这是诚实的结果，而不是假的 100%。

/** 滚动模式：阅读线放在视口上方约 1/3 处，大致是读者眼睛落的位置。 */
const READ_RATIO = 0.33;

function readingLine() {
  const r = $('scroller').getBoundingClientRect();
  return r.top + r.height * READ_RATIO;
}

/**
 * 这个元素能不能当测量点？
 *
 * ⚠ 千万不要用「尺寸是不是 0」来判断。实测（Edge 155）：
 * 折叠的 <details> 里的元素**几何尺寸是完全真实的**（1139×900），
 * 浏览器只是不画它。靠尺寸猜会全部漏过去。
 */
function measurable(el) {
  if (el.closest('details:not([open])')) return false;
  if (el.checkVisibility && !el.checkVisibility()) return false;
  return true;
}

function currentPos() {
  if (!units.length) return null;

  // ── 翻页模式：当前位置 = 本页**第一块**在原文里的位置
  //
  // ⚠ 这里曾经只取「本页第一块所属单元」的 `_charStart`，于是**页内偏移
  // 被整个丢掉了**。而这本书每章几乎都是一条超长 AI 消息（第 3 章 5512 字
  // 里有 5464 字是同一条），一页只摊开它的一小段 —— 所有页算出来都是
  // 同一条消息的起点，进度条从章首到章末一动不动，显示「本章 1%」。
  //
  // 修法和滚动模式同源：**块级偏移 + 单元起点**。
  // 但只有 prose 的 `data-off` 和 `_charStart` 是同一口径 ——
  // 「思考」块也带 data-off，它的字却不计入字数，绝不能加进来
  // （这正是当初进度条冲到 100% 的那个坑）。
  if (mode === 'page') {
    const cur = pages && pages[pageIndex];
    if (!cur || !cur.length) return null;

    const posOf = (el) => {
      const host = (el && el.closest) ? el.closest('[data-unit]') : null;
      if (!host) return null;                     // 章首标记、纯装饰块
      const u = units[Number(host.dataset.unit)];
      if (!u) return null;

      let off = 0;
      if (u.placement === 'prose') {
        const withOff = (el.dataset && el.dataset.off != null)
          ? el : el.closest('[data-off]');
        // 只在**本单元内部**找偏移，避免认到别处的块
        if (withOff && host.contains(withOff)) off = Number(withOff.dataset.off) || 0;
      }
      return { chIdx: u.chapter, done: u._charStart + off };
    };

    for (const el of cur) {
      const p = posOf(el);
      if (p) return p;
    }

    // 本页只有章首标记（极少见）：退回上一页的末尾再往前找
    const prev = pages[pageIndex - 1] || [];
    for (let i = prev.length - 1; i >= 0; i--) {
      const p = posOf(prev[i]);
      if (p) return p;
    }
    return { chIdx: 0, done: 0 };
  }

  // ── 滚动模式
  const line = readingLine();

  // 章：最后一个跨过阅读线的章首标记
  let chIdx = 0;
  for (const n of document.querySelectorAll('.chapter-start')) {
    if (n.getBoundingClientRect().top <= line) chIdx = Number(n.dataset.chapter);
    else break;
  }

  // 已读字数。判据是「**整块**越过阅读线才算读完」：
  //   块整个越过了  → 整块计入
  //   块只跨过半截  → 只算到它的开头
  //
  // 为什么不用「开始越过就算」：那样章末最后一段刚露头，这一章就被记成
  // 读完了，进度条会**提前冲到 100%**，而那段其实还有一整屏没读。
  let done = 0;
  for (const p of measurePoints) {
    if (!measurable(p.el)) continue;
    const r = p.el.getBoundingClientRect();
    if (r.top > line) break;
    done = p.unit._charStart + p.off + (r.bottom <= line ? (p.len || 0) : 0);
  }

  return { chIdx, done };
}

/** 正在读的位置属于第几章（payload.chapters 的下标）；没有书 / 在书架时 -1。
 *  搜索范围筛选里的「本章」用它。 */
function currentChapterIndex() {
  if (!payload || !currentBook || !(payload.chapters || []).length) return -1;
  if (document.body.classList.contains('is-shelf')) return -1;
  const pos = currentPos();
  const idx = pos ? Number(pos.chIdx) : 0;
  return Number.isInteger(idx) && idx >= 0 && idx < payload.chapters.length
    ? idx : 0;
}

function updateProgress() {
  if (!payload || !units.length) return;
  const pos = currentPos();
  if (!pos) return;

  const total = payload.total_chars || 1;
  const ch = payload.chapters[pos.chIdx] || payload.chapters[0];
  const next = payload.chapters[pos.chIdx + 1];

  // 滚动换章时，「本章」的勾选状态要跟着变（面板开着才重画）。
  // 位置已经算出来了，直接传过去，别让筛选再测一遍。
  if (searchScope) {
    searchScope.syncContext({ bookId: currentBook || '', chapter: ch.index });
  }

  const chStart = units[ch.start_index] ? units[ch.start_index]._charStart : 0;
  const chEnd = (next && units[next.start_index])
    ? units[next.start_index]._charStart
    : total;
  const chTotal = Math.max(1, chEnd - chStart);

  // ← ② 夹在本章范围内（跨边界时显示「新章 0%」，而不是假的 100%）
  const done = Math.max(chStart, Math.min(chEnd, pos.done));

  const chDone = done - chStart;
  const chPct = Math.round((chDone / chTotal) * 100);
  const bookPct = Math.round((done / total) * 100);

  $('pbar').style.width = chPct + '%';
  $('plabel').textContent = t('main.progress', {
    chapter: chPct,
    book: bookPct,
    left: fmtNumber(Math.max(0, chTotal - chDone)),
  });

  $('running-head').textContent = t('main.runningHead', {
    n: ch.index + 1, title: ch.title,
  });
  markCurrent($('toc'), ch.index);
}

// 滚动时用 rAF 节流：一个渲染帧最多算一次，别把滚动拖卡
let ticking = false;
function onScroll() {
  if (ticking) return;
  ticking = true;
  requestAnimationFrame(() => {
    ticking = false;
    updateProgress();
  });
}

// ── 翻页 ──────────────────────────────────────────────────────────

function clearPages() {
  for (const el of $('paper').querySelectorAll('[hidden]')) el.hidden = false;
  blocks = [];
  pages = null;
  overflowing = new Set();
  $('paper').classList.remove('is-overflow');
}

/** 切页、缩放、以及页面大小变化时，都走这里。 */
function relayout() {
  if (mode !== 'page' || !units.length) return;
  const sheet = $('sheet');
  const paper = $('paper');

  sheet.style.zoom = '';            // 量之前先回到自然大小
  for (const el of paper.querySelectorAll('[hidden]')) el.hidden = false;

  // 可用空间 = 中栏的内容盒。右边那条 78px 的带子是留给翻页按钮的
  // （见 layout.css 里 body.is-page .pane--paper 的 padding），
  // 所以这里从计算里排掉，纸就不会跟按钮打架。
  const sc = $('scroller');
  const scCs = getComputedStyle(sc);
  const availW = sc.clientWidth
    - (parseFloat(scCs.paddingLeft) || 0) - (parseFloat(scCs.paddingRight) || 0);
  const availH = sc.clientHeight
    - (parseFloat(scCs.paddingTop) || 0) - (parseFloat(scCs.paddingBottom) || 0);

  // ── 每页多少行 = **明写的设置，不自动算**
  //
  // 我一度让它"自动算行数、把纸填满窗口"。在 1740 宽的窗口上实测：
  //   可用 1398 宽 → 为了填满它，行数被压到 10 → 纸变成 608×391（横的）
  //   → 再放大 2.24 倍 → 一页横过来的巨幅彩色大字
  //
  // **书页不该随窗口变形。** 它的尺寸只该由两个明写的设置决定：
  //   每行多少字（--measure，翻页模式下用 A+/A− 调）+ 每页多少行（--page-lines）。
  // 窗口比纸大 → 多出来的就是"桌面"，页边栏正好住在那里。
  autoLines = parseInt(localStorage.getItem(KEY_LINES) || '24', 10);
  document.documentElement.style.setProperty('--page-lines', String(autoLines));

  const cs = getComputedStyle(paper);
  const padTop = parseFloat(cs.paddingTop) || 0;
  const padBottom = parseFloat(cs.paddingBottom) || 0;

  const avail = paper.clientHeight - padTop - padBottom;

  // 重排前记住"当前页第一块"。分页点会随尺寸/图片加载/展开思考而变化，
  // 但**块是同一个块** —— 用内容做锚，不用第几页做锚。
  // （和模式切换用的是同一条原则：页会漂，块不漂。）
  const anchor = (pages && pages[pageIndex]) ? pages[pageIndex][0] : null;

  // 先摊平再切 —— 否则一条 AI 消息（几十个段落）就是不可切分的一块
  blocks = collectBlocks(paper);
  const res = paginate(blocks, avail);
  pages = res.pages;
  overflowing = res.overflowing;

  natSize = { w: sheet.offsetWidth, h: sheet.offsetHeight };

  // ⚠ 量每页的实际高度**必须在 setPage 之前**。
  // setPage 会把非当前页设为 hidden，而隐藏元素的 offsetHeight 是 0。
  // （我第一版调试函数就栽在这里：除了第 0 页全报「实际高 0」，
  //   看起来像分页坏了，其实是测量时机错了。）
  const heights = pages.map((pg) => {
    const top = pg[0].offsetTop;
    const last = pg[pg.length - 1];
    return Math.round(last.offsetTop + last.offsetHeight - top);
  });

  // 重排后落回**同一块**所在的页（而不是同一个页码 —— 页码是新算的）
  let back = Math.min(pageIndex, pages.length - 1);
  if (anchor) {
    const found = pages.findIndex((pg) => pg.includes(anchor));
    if (found >= 0) back = found;
  }
  setPage(back);
  fit();

  // 调试钩子：`?debug=1` 时把分页结果摊在屏幕上，方便看每页装了什么
  if (new URLSearchParams(location.search).has('debug')) showPagerDebug(avail, heights);
}

function showPagerDebug(avail, heights) {
  let box = document.getElementById('pagedebug');
  if (!box) {
    box = document.createElement('pre');
    box.id = 'pagedebug';
    box.style.cssText =
      'position:fixed;left:0;bottom:0;z-index:99;font:10px/1.5 monospace;' +
      'background:#fff;color:#000;max-height:46vh;overflow:auto;padding:4px;margin:0';
    document.body.append(box);
  }
  // ⚠ 上面那些高度是「全部显示时」量的。setPage 隐藏其他页之后布局会变
  // （外边距折叠的方式不一样了），所以这里再实测一次**当前页真正占多高**。
  const paper = $('paper');
  const realH = paper.scrollHeight;
  const clientH = paper.clientHeight;
  const over = realH > clientH + 1;

  const f = lastFit;
  const lines = [`auto lines ${autoLines} (base ${localStorage.getItem(KEY_LINES) || 24})`
    + `   ${localStorage.getItem(KEY_MEASURE) || 34} chars/line`,
    `page capacity ${Math.round(avail)}px   ${pages.length} pages   ${blocks.length} blocks`,
    `paper natural size ${f.natW}×${f.natH}`,
    `available ${f.availW}×${f.availH}   zoom ${f.k}`,
    `after zoom ${Math.round(f.natW * f.k)}×${Math.round(f.natH * f.k)}`
    + `   slack x ${f.slackW}px y ${f.slackH}px  ← non-zero means not filled`,
    (() => {   // 纸和中栏的**实际**屏幕矩形 —— 用眼睛估过两次都估错了
      const s = $('sheet').getBoundingClientRect();
      const p = $('scroller').getBoundingClientRect();
      return `paper x ${Math.round(s.left)}–${Math.round(s.right)}  y ${Math.round(s.top)}–${Math.round(s.bottom)}`
        + `   center x ${Math.round(p.left)}–${Math.round(p.right)}  y ${Math.round(p.top)}–${Math.round(p.bottom)}`;
    })(),
    `current page (measured after hiding): scrollHeight=${realH}  clientHeight=${clientH}`
    + (over ? '   ★ REALLY OVERFLOWING!' : '   no overflow'),
    ''];
  pages.forEach((pg, i) => {
    const h = heights[i];
    lines.push(`page ${i + 1}  blocks ${String(pg.length).padStart(2)}  real height ${h}`
      + (h > avail ? '   ★ OVERFLOW!' : ''));
    if (h > avail) {
      for (const e of pg) {
        lines.push(`      ${(e.className || e.tagName).slice(0, 24)} h=${Math.round(e.offsetHeight)}`);
      }
    }
  });
  box.textContent = lines.join('\n');
}

/**
 * 把整张纸等比缩放到刚好装进可用空间。
 *
 * **不重排**：等比缩放不改变"每行多少字、每页多少行"，所以分页结果
 * 在缩放前后完全一致 —— 分页只算一次就够。这正是 PDF 的做法，
 * 也是「窗口 = 桌子，纸 = 纸」那条隐喻的落地。
 */
/** 翻页按钮贴着**书页的右边缘**摆，不贴着中栏的右边缘。
 *
 * 之前它固定在中栏右侧，于是纸比中栏窄的时候（高度先撞上限、宽度有富余），
 * 按钮和纸之间会空出一大截，看着像挂在页边栏上。
 */
function placeNav() {
  if (mode !== 'page') return;
  const scEl = $('scroller');
  const sc = scEl.getBoundingClientRect();
  const sh = $('sheet').getBoundingClientRect();
  const nav = $('page-nav');

  // 贴着纸的右边缘；如果中栏已经不够宽了（纸几乎占满），就夹到栏内，
  // 宁可跟纸挤一点，也不要被 overflow:hidden 裁掉。
  const want = sh.right - sc.left + 8;
  const limit = scEl.clientWidth - 32;      // 按钮宽 30 + 2
  nav.style.right = 'auto';
  nav.style.left = Math.round(Math.max(0, Math.min(want, limit))) + 'px';
}

let lastFit = {};

function fit() {
  if (mode !== 'page' || !natSize.w || !natSize.h) return;
  const sc = $('scroller');
  const cs = getComputedStyle(sc);
  // **先把翻页按钮的位置扣掉，再算纸能多大。**
  //
  // 纸是按高度缩放的：窗口一高，纸长到把两边吃光，按钮就只能被夹在纸和边框之间
  // （实测 1920×1080 下只剩 32px，而按钮要 38px）。
  // 与其事后硬塞，不如让排版一开始就知道有这条带子。
  const NAV_RESERVE = 44;      // 按钮 30 + 与纸的间距 8 + 余量
  const availW = sc.clientWidth
    - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0)
    - NAV_RESERVE;
  const availH = sc.clientHeight
    - (parseFloat(cs.paddingTop) || 0) - (parseFloat(cs.paddingBottom) || 0);
  const k = Math.min(availW / natSize.w, availH / natSize.h);
  $('sheet').style.zoom = k.toFixed(4);
  placeNav();

  lastFit = {
    availW: Math.round(availW), availH: Math.round(availH),
    natW: Math.round(natSize.w), natH: Math.round(natSize.h),
    k: +k.toFixed(3),
    slackW: Math.round(availW - natSize.w * k),
    slackH: Math.round(availH - natSize.h * k),
  };

  // 纸的大小定了，现在可以让页边栏按"两条空白最小"重新自动分配宽度。
  // 只有用户没手动拖过时它才会动手；算出的值不变时它会直接返回。
  railAuto.apply();
}

function setPage(i) {
  if (!pages || !pages.length) return;
  pageIndex = Math.max(0, Math.min(pages.length - 1, i));
  showPage(blocks, pages, pageIndex);
  const paper = $('paper');
  paper.classList.toggle('is-overflow', overflowing.has(pageIndex));
  paper.scrollTop = 0;
  $('page-prev').disabled = pageIndex === 0;
  $('page-next').disabled = pageIndex === pages.length - 1;
  updateProgress();
}

function goPage(delta) {
  setPage(pageIndex + delta);
}

/** 跳到包含某元素的页。 */
function goToPageContaining(el) {
  if (!pages) return;
  for (let i = 0; i < pages.length; i++) {
    for (const b of pages[i]) {
      // 块可能是 el 的子孙（.md 容器里的段落），所以两个方向都要看
      if (b === el || (el.contains && el.contains(b))) { setPage(i); return; }
    }
  }
}

/** 跳到包含某个节点的页。
 *
 * 两个方向都要检查：节点可能**在块里面**（一条高亮 <mark>、一个 Markdown
 * 段落），也可能**包着块**（整条消息的容器）。只查一个方向的话，
 * 「跳到某条消息」在翻页模式下永远找不到页 —— 注释锚点那种场景恰好在
 * 另一个方向，所以两种都试。
 */
function goToPageOf(node) {
  if (!pages) return;
  for (let i = 0; i < pages.length; i++) {
    for (const b of pages[i]) {
      if (b === node || b.contains(node) || (node.contains && node.contains(b))) {
        setPage(i);
        return;
      }
    }
  }
}

// ── 模式切换 ──────────────────────────────────────────────────────

/** 当前读到的最上面那个顶层块。两种模式之间拿它当桥。 */
function topVisibleBlock() {
  const line = readingLine();
  let best = null;
  for (const el of $('paper').children) {
    if (el.getBoundingClientRect().top <= line) best = el;
    else break;
  }
  return best;
}

function setMode(next) {
  // 切换前先记住"读到哪个块"。
  // 两种模式各有自己的位置表示（滚动位置 / 第几页），但**块是同一个块** ——
  // 用内容做锚，不用呈现方式做锚。
  // （这里原来写死了 scrollTop = 0，所以"翻页读到末尾、切滚动会跳回开头"。）
  const here = mode === 'scroll'
    ? topVisibleBlock()
    : (pages && pages[pageIndex] ? pages[pageIndex][0] : null);

  mode = next;
  localStorage.setItem(KEY_MODE, next);

  const isPage = next === 'page';
  document.body.classList.toggle('is-page', isPage);
  $('mode-toggle').textContent = isPage ? t('controls.toScroll') : t('controls.toPage');
  $('page-nav').hidden = !isPage;

  $('sheet').style.zoom = '';

  if (isPage) {
    relayout();
    if (here) goToPageOf(here);      // 落到刚才那块所在的那一页
  } else {
    clearPages();
    if (here) here.scrollIntoView({ block: 'start' });
    else $('scroller').scrollTop = 0;
    updateProgress();
  }

  // 两种模式下"纸需要多宽"完全不同（翻页是缩放后的，滚动是自然宽），
  // 自动宽度要跟着换算法。
  railAuto.apply();
}

// ── 两态 ──────────────────────────────────────────────────────────

/** 书架现在有「分组 → 书」两级，书的数量要自己数。 */
function bookCount(lib) {
  return (lib.groups || []).reduce((n, g) => n + (g.books || []).length, 0);
}

//: `refresh:false` 只给「刚取过书架」的启动兜底路径用 —— 否则同一个
//: `/api/library` 会连着请求两次（一次 boot，一次回到书架）。
//: 注意按钮直接把它当事件处理器用，传进来的是 Event，`refresh` 为 undefined → 仍然刷新。

//: 展开中的筛选菜单的拆卸函数（移除全局监听、收起面板）。
//: 行被重建（切语言、导入后刷新书架）时必须先拆掉旧的，否则监听会越积越多。
let filterMenuCleanup = null;

function closeFilterMenu() {
  if (filterMenuCleanup) {
    filterMenuCleanup();
    filterMenuCleanup = null;
  }
}

/**
 * 书架顶部的 AI 来源筛选。
 *
 * 形态是一个下拉触发键 + 面板，而不是一排 chip：来源多起来（Claude Code、
 * Kimi Code、Gemini、ChatGPT、豆包…）会把目录栏挤满。面板里可单选也可多选，
 * 点选立刻生效；「全部」清空选择。
 *
 * 触发表面上的字：没选 =「全部」，选 1 个 = 那个名字，选 n 个 =
 *「第一个…（n）」。顺序取面板里的顺序，不取点击顺序 —— 同样的选择
 * 永远得到同样的摘要。
 *
 * 筛选是纯前端视图：不重新请求 `/api/library`，分组结构不动，
 * 只是把不匹配的书藏起来、空分组整组隐藏。
 */
function renderShelfFilter() {
  const host = $('shelf-filter');
  if (!host) return;
  closeFilterMenu();
  host.replaceChildren();
  if (!library) return;

  const labels = aiFilterOptions(library);
  const active = activeAiFilter();
  // 选中的来源可能随着最后一本书一起消失了（删掉了唯一一本 ChatGPT 书）。
  // 不清理的话书架会一片空白，触发键却写着「全部」—— 看不出在筛什么。
  const known = new Set(labels);
  const stale = [...active].filter(
    (v) => v !== TRASH_FILTER && !known.has(v));
  if (stale.length) {
    for (const v of stale) active.delete(v);
    setAiFilter(active);
  }
  if (!filterRowVisible(library, active)) {
    host.hidden = true;
    return;
  }
  host.hidden = false;

  const pick = document.createElement('div');
  pick.className = 'shelf-filter__pick';

  const trigger = document.createElement('button');
  trigger.type = 'button';
  trigger.className = 'shelf-filter__trigger';
  trigger.setAttribute('aria-haspopup', 'true');
  trigger.setAttribute('aria-expanded', 'false');
  trigger.title = t('shelf.filterTitle');
  const triggerLabel = document.createElement('span');
  triggerLabel.className = 'shelf-filter__label';
  const caret = document.createElement('span');
  caret.className = 'shelf-filter__caret';
  caret.setAttribute('aria-hidden', 'true');
  caret.textContent = '▾';
  trigger.append(triggerLabel, caret);
  pick.append(trigger);

  const menu = document.createElement('div');
  menu.className = 'shelf-filter__menu';
  menu.hidden = true;

  //: 面板里的每个来源选项 → 按钮。摘要和勾选状态都从这份表同步。
  const options = [];
  let allBtn = null;
  let trashBtn = null;

  const syncUi = () => {
    const now = activeAiFilter();
    const picked = labels.filter((label) => now.has(label));
    const trashOn = now.has(TRASH_FILTER);
    // 回收站是互斥视图：它选中时摘要写「已删除」，不是「全部」。
    triggerLabel.textContent = trashOn
      ? t('shelf.trashFilter')
      : picked.length === 0
        ? t('shelf.filterAll')
        : picked.length === 1
          ? picked[0]
          : t('shelf.filterMore', { name: picked[0], n: picked.length });
    trigger.classList.toggle('is-active', trashOn || picked.length > 0);
    if (allBtn) {
      const on = !trashOn && picked.length === 0;
      allBtn.classList.toggle('is-on', on);
      allBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
    if (trashBtn) {
      trashBtn.classList.toggle('is-on', trashOn);
      trashBtn.setAttribute('aria-pressed', trashOn ? 'true' : 'false');
    }
    for (const [label, btn] of options) {
      const on = now.has(label);
      btn.classList.toggle('is-on', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
  };

  // 点选项只重画书架，不重建这一行（keepFilter），菜单才能保持展开。
  const apply = (next) => {
    setAiFilter(next);
    rerenderShelf(true);
    syncUi();
  };

  const optionButton = (label) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'shelf-filter__opt';
    btn.dataset.value = label;
    btn.setAttribute('aria-pressed', 'false');
    const box = document.createElement('span');
    box.className = 'shelf-filter__box';
    box.setAttribute('aria-hidden', 'true');
    box.textContent = '✓';
    const text = document.createElement('span');
    text.className = 'shelf-filter__optlabel';
    text.textContent = label;
    btn.append(box, text);
    return btn;
  };

  // 「全部」= 零选择，和复选框一样有勾选位，列才对得齐。
  allBtn = optionButton(t('shelf.filterAll'));
  allBtn.classList.add('shelf-filter__opt--all');
  allBtn.addEventListener('click', () => apply(new Set()));
  menu.append(allBtn);

  for (const label of labels) {
    const btn = optionButton(label);
    btn.addEventListener('click', () => {
      const next = activeAiFilter();
      next.delete(TRASH_FILTER);      // 选了来源就离开回收站视图
      if (next.has(label)) next.delete(label);
      else next.add(label);           // 一个都不选 = 全部
      apply(next);
    });
    options.push([label, btn]);
    menu.append(btn);
  }

  // 「已删除」也放进面板，和来源选项**互斥**：勾它就清空来源，勾来源
  // 就退出它。放在分隔线下面 —— 语义上是"另一类视图"，不是一个 AI 来源。
  const sep = document.createElement('div');
  sep.className = 'shelf-filter__sep';
  menu.append(sep);

  trashBtn = optionButton(t('shelf.trashFilter'));
  trashBtn.classList.add('shelf-filter__opt--trash');
  trashBtn.addEventListener('click', () => {
    const next = activeAiFilter();
    if (next.has(TRASH_FILTER)) {
      next.clear();                 // 再点一次 = 退出回收站，回到全部
    } else {
      next.clear();                 // 与来源筛选互斥
      next.add(TRASH_FILTER);
    }
    apply(next);
  });
  menu.append(trashBtn);

  pick.append(menu);
  host.append(pick);

  // 开合：点触发键切换；点面板外 / 按 Esc 收起。
  const onDown = (ev) => {
    if (!pick.contains(ev.target)) closeFilterMenu();
  };
  const onKey = (ev) => {
    if (ev.key === 'Escape') closeFilterMenu();
  };
  trigger.addEventListener('click', () => {
    if (!menu.hidden) { closeFilterMenu(); return; }
    menu.hidden = false;
    trigger.setAttribute('aria-expanded', 'true');
    document.addEventListener('pointerdown', onDown, true);
    document.addEventListener('keydown', onKey, true);
    filterMenuCleanup = () => {
      document.removeEventListener('pointerdown', onDown, true);
      document.removeEventListener('keydown', onKey, true);
      menu.hidden = true;
      trigger.setAttribute('aria-expanded', 'false');
    };
  });

  syncUi();
}

/** 「我已知晓」的记录：按书存 key，而不是只存一个数量。
 *
 * 只存数量的话，以后又多丢一本书、恰好又恢复一本，总数没变就不会再提醒。
 * 按 key 存可以做到：新丢一本会重新出现，只是恢复旧书则继续安静。
 */
const MISSING_ACK_KEY = 'recto.missingAck';

function loadMissingAck() {
  try {
    const raw = JSON.parse(localStorage.getItem(MISSING_ACK_KEY) || 'null');
    return {
      keys: Array.isArray(raw && raw.keys)
        ? raw.keys.filter((k) => typeof k === 'string') : [],
      partial: Number(raw && raw.partial) || 0,
    };
  } catch {
    return { keys: [], partial: 0 };
  }
}

function saveMissingAck(ack) {
  try {
    localStorage.setItem(MISSING_ACK_KEY, JSON.stringify(ack));
  } catch {
    // 隐私模式或存储已满：忽略。最坏情况是下次启动再提醒一次。
  }
}

function missingKey(it) {
  return it.book_id || `${it.title || ''}\u0000${it.group || ''}`;
}

/**
 * 书架顶部的“源会话缺失”提示。
 *
 * 后端会把 layout 里源已经没了的书单独算出来（`library.missing`）。
 * 不做这条提示的话，用户只会看到“书少了”，不知道是 Claude Code
 * 把会话清理掉了 —— 2026-11-29 的事故就是这样被发现的。
 *
 * 用户点过「我已知晓」的书不再出现；新丢的书仍然会提醒。
 */
function shelfMissingBanner(lib) {
  const m = lib && lib.missing;
  if (!m) return null;

  const ack = loadMissingAck();
  const acked = new Set(ack.keys);
  const items = Array.isArray(m.items) ? m.items : [];
  const listed = items.filter((it) => !acked.has(missingKey(it)));
  // items 后端最多给 200 条；超出部分没有明细，只能按数量补上。
  const uncounted = Math.max(0, (m.books || 0) - items.length);
  const booksLeft = listed.length + uncounted;
  const partialLeft = Math.max(0, (m.partial || 0) - ack.partial);
  if (!booksLeft && !partialLeft) return null;

  const box = document.createElement('div');
  box.className = 'shelf__missing';

  const title = document.createElement('div');
  title.className = 'shelf__missing__title';
  title.textContent = booksLeft
    ? t('shelf.missingTitle', { n: booksLeft })
    : t('shelf.missingPartial', { n: partialLeft });
  box.append(title);

  if (booksLeft) {
    const body = document.createElement('div');
    body.textContent = t('shelf.missingBody');
    box.append(body);
  }
  if (booksLeft && partialLeft) {
    const partial = document.createElement('div');
    partial.textContent = t('shelf.missingPartial', { n: partialLeft });
    box.append(partial);
  }

  const actions = document.createElement('div');
  actions.className = 'shelf__missing__actions';

  if (booksLeft) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'shelf__missing__btn';
    btn.textContent = t('shelf.missingDetails');
    btn.addEventListener('click', () => {
      const lines = listed.map((it) => t('shelf.missingItem', {
        title: it.title || '—', group: it.group || '—',
      }));
      if (listed.length < booksLeft) {
        lines.push(t('shelf.missingMore', { n: booksLeft - listed.length }));
      }
      info({
        title: t('shelf.missingListTitle'),
        message: lines.join('\n') || t('shelf.missingBody'),
        extraClass: 'dlg--list',
      });
    });
    actions.append(btn);
  }

  const settingsBtn = document.createElement('button');
  settingsBtn.type = 'button';
  settingsBtn.className = 'shelf__missing__btn';
  settingsBtn.textContent = t('shelf.missingSettings');
  settingsBtn.addEventListener('click', () => openSettings());
  actions.append(settingsBtn);

  const ackBtn = document.createElement('button');
  ackBtn.type = 'button';
  ackBtn.className = 'shelf__missing__btn';
  ackBtn.textContent = t('shelf.missingAck');
  ackBtn.addEventListener('click', () => {
    const keys = new Set(ack.keys);
    for (const it of items) keys.add(missingKey(it));
    saveMissingAck({ keys: [...keys], partial: m.partial || 0 });
    box.remove();
  });
  actions.append(ackBtn);

  box.append(actions);
  return box;
}

function showShelf(opts = {}) {
  const refresh = !opts || opts.refresh !== false;

  // 离开书页 = 结束这一轮对话。流还在跑就 abort，服务端不会落盘半截回答。
  live.abort();
  live.reset();
  liveMode = false;
  builtinMode = false;
  liveAnswer = null;
  clearLivePaint();
  clearLiveError();
  document.body.classList.remove('is-live', 'is-builtin', 'is-imported',
                                  'is-streaming');
  $('composer').hidden = true;
  $('composer-status').textContent = '';
  $('mode-toggle').disabled = false;

  currentBook = null;
  localStorage.removeItem(KEY_BOOK);
  payload = null;
  units = [];
  measurePoints = [];
  pages = null;
  // 「本书 / 本章」两项在书架页没有意义 —— 让筛选面板跟着变灰。
  if (searchScope) searchScope.syncContext();

  const hint = document.createElement('div');
  hint.className = 'shelf-hint';
  hint.textContent = t('main.shelfHint');
  $('paper').replaceChildren(hint);

  $('running-head').textContent = t('shelf.title');
  $('plabel').textContent = '';
  $('pbar').style.width = '0';
  $('back-to-shelf').hidden = true;
  $('book-title').textContent = t('shelf.title');
  $('book-meta').textContent = '';
  $('toc-foot-text').textContent = library
    ? t('shelf.metaSummary', { turns: library.total, books: bookCount(library) })
    : '';
  document.title = t('shelf.titleDoc');

  // 书架态没有「书」，就不该摆一张纸，也不该有进度
  document.body.classList.add('is-shelf');
  $('shelf-tools').hidden = false;
  $('read-tools').hidden = true;
  resetShelfSearch();

  // 批注清单是**当前这本书**的东西。回到书架后书都没了，
  // 清单却还挂在目录下方 —— 清掉 DOM，也清掉数据，免得它跟着下一本书串味。
  annCache = [];
  annFilter = null;
  $('ann-list').hidden = true;
  $('ann-list').replaceChildren();

  // 计划是「当前这本书」的状态，和批注清单同理：回到书架就收起。
  tutorPlan.clear();

  if (library) {
    renderShelfFilter();
    renderShelf($('toc'), library, {
      onOpen: openBook, onOrganize: aiOrganizeGroup,
      onRestoreTrash: restoreTrashBook, onPurgeTrash: purgeTrashBook,
    });
    const warn = shelfMissingBanner(library);
    if (warn) $('toc').prepend(warn);
    markCurrentBook($('toc'), null);
  }
  resetRail($('rail-body'));

  // 先用手里的数据渲染（不闪白），再去后端换一份新的。
  // 启动兜底路径刚取过 `/api/library`，不必再取一次。
  if (refresh) refreshShelfView();
}

/** 回到书架后再取一次书架数据。
 *
 * 书架上的待办书签是**标注的函数** —— 后端每次请求现算（`_decorate_todos`），
 * 而标注在阅读中随时会变。只用启动时取的那一份，就会出现
 * 「书里新增待办 → 回到书架还是旧数字 → 刷新一下才出来」。
 *
 * 这里保留 `library` 作为启动时的兜底：取失败时书架照常显示，不会变空。
 */
let shelfSeq = 0;
async function refreshShelfView() {
  const seq = ++shelfSeq;
  let lib;
  try {
    lib = await (await fetch('/api/library')).json();
  } catch (_) {
    return;
  }
  // 请求期间用户可能已经点开一本书 —— 不能拿书架盖掉他的目录。
  // seq 用来丢掉"调用方的意图已经变了"的旧响应（例如连点两次书架）。
  if (seq !== shelfSeq || currentBook) return;

  library = lib;
  $('book-meta').textContent = '';
  $('toc-foot-text').textContent = t('shelf.metaSummary', {
    turns: lib.total, books: bookCount(lib),
  });
  renderShelfFilter();
  renderShelf($('toc'), library, {
    onOpen: openBook, onOrganize: aiOrganizeGroup,
    onRestoreTrash: restoreTrashBook, onPurgeTrash: purgeTrashBook,
  });
  const warn = shelfMissingBanner(library);
  if (warn) $('toc').prepend(warn);
  markCurrentBook($('toc'), null);
}

/** 左栏的清单：我的批注 / 问 AI 两栏切换。点一条跳到它；点顶部的档位可以筛。 */
let annCache = [];
let searchQuery = '';          // 当前搜索词（用来丢弃过期的异步结果）
let annTab = 'mine';           // 'mine' | 'thread' —— 顶部的两个切换按钮
let annFilter = null;          // null = 全部；否则是某一档的 key（只对"我的"生效）

/* 批注清单一长就把目录挤没了。收起状态存 localStorage，下次还收着。 */
const ANN_COLLAPSE_KEY = 'acb.annCollapsed';
let annCollapsed = (() => {
  try { return localStorage.getItem(ANN_COLLAPSE_KEY) === '1'; }
  catch (_) { return false; }
})();

function renderAnnList(anns) {
  // 两类都收进来，但**分栏显示**：
  //   · kind === 'thread' 是"问过 AI 的文段"，它是对话不是批注，
  //     混进四档清单里会让"哪些是我自己标的"变得模糊
  //   · `_hidden` 是"所在章节已被删除"的标注 —— 数据还在（保存时会一起写回），
  //     但这一页不该列出来
  annCache = (anns || []).filter((a) => !a._hidden);
  drawAnnList();
}

function drawAnnList() {
  const host = $('ann-list');

  // 两类分开算：我的批注 / 问过 AI 的文段
  const mineList = annCache.filter((a) => a.kind !== 'thread');
  const threadList = annCache.filter((a) => a.kind === 'thread');

  if (!mineList.length && !threadList.length) {
    host.hidden = true;
    annFilter = null;
    host.classList.remove('is-collapsed');
    host.replaceChildren();
    return;
  }
  host.hidden = false;
  host.replaceChildren();
  host.classList.toggle('is-collapsed', annCollapsed);

  // 标题栏就是折叠开关；收起后仍显示总数，提示"这里还有东西"。
  const head = document.createElement('div');
  head.className = 'annlist__head';
  const toggle = document.createElement('button');
  toggle.type = 'button';
  toggle.className = 'annlist__toggle';
  toggle.title = t(annCollapsed ? 'pane.expand' : 'pane.collapse');
  toggle.setAttribute('aria-expanded', String(!annCollapsed));
  const caret = document.createElement('span');
  caret.className = 'pane__caret';
  caret.textContent = annCollapsed ? '▸' : '▾';
  const title = document.createElement('span');
  title.className = 'annlist__title';
  title.textContent = t('main.annPanelTitle');
  const count = document.createElement('span');
  count.className = 'annlist__count';
  count.textContent = String(annCache.length);
  toggle.append(caret, title, count);
  toggle.addEventListener('click', () => {
    annCollapsed = !annCollapsed;
    try { localStorage.setItem(ANN_COLLAPSE_KEY, annCollapsed ? '1' : '0'); }
    catch (_) { /* 记不住偏好不影响使用 */ }
    drawAnnList();
  });
  head.append(toggle);
  host.append(head);

  // 折叠时只隐藏 body；标题和计数继续占一行。
  const body = document.createElement('div');
  body.className = 'annlist__body';
  host.append(body);

  // ── 顶部：我的批注 / 问 AI 一键切换。
  //    「哪句是我自己标的」和「哪段我问过 AI」是两件事，默认不混着看。
  //    问 AI 的条目**不占四档** —— 四档是留给人的判断的。
  const tabs = document.createElement('div');
  tabs.className = 'anntabs';

  const mkTab = (key, label, n) => {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'anntab' + (annTab === key ? ' is-on' : '');
    b.append(document.createTextNode(label),
      Object.assign(document.createElement('span'),
        { className: 'anntab__n', textContent: String(n) }));
    b.addEventListener('click', () => {
      if (annTab === key) return;
      annTab = key;
      annFilter = null;
      drawAnnList();
    });
    tabs.append(b);
  };
  mkTab('mine', t('main.tabMine'), mineList.length);
  mkTab('thread', t('main.tabThread'), threadList.length);
  body.append(tabs);

  // 当前这一页的全部条目
  const base = annTab === 'thread' ? threadList : mineList;

  // 右键删除：对不上的标注**没有高亮可点**，正文里弹不出右键菜单，
  // 所以清单这里必须留一个入口。删除仍走 marks.js 的 acb:ann-delete，
  // 由它负责重绘、存盘和关掉页边栏卡片。
  const attachAnnMenu = (btn, a, ok) => {
    if (a.demo) return;                // 教程示例是只读的
    btn.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      showMenu(e.clientX, e.clientY, [{
        label: ok ? t('main.deleteAnn') : t('main.deleteLostAnn'),
        danger: true,
        onClick: async () => {
          const yes = await confirmDelete({
            title: t('main.deleteAnnTitle'),
            message: t('main.deleteAnnMsg', {
              text: (a.quote && (a.quote.display || a.quote.exact))
                || t('main.quoteLost'),
            }),
          });
          if (!yes) return;
          document.dispatchEvent(new CustomEvent('acb:ann-delete', {
            detail: { id: a.ann_id },
          }));
        },
      }]);
    });
  };

  // ── 四档筛选：只在"我的批注"下有意义
  if (annTab === 'mine') {
    const chips = document.createElement('div');
    chips.className = 'annlist__chips';

    const addChip = (key, mark, label, n) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'annchip' + (annFilter === key ? ' is-on' : '');
      b.disabled = n === 0 && key !== null;
      const i = document.createElement('i');
      i.textContent = mark;
      b.append(i, document.createTextNode(label), Object.assign(
        document.createElement('span'), { className: 'annchip__n', textContent: String(n) }));
      b.addEventListener('click', () => {
        annFilter = annFilter === key ? null : key;
        drawAnnList();
      });
      chips.append(b);
    };

    addChip(null, '', t('main.filterAll'), base.length);
    for (const k of KINDS) {
      addChip(k.key, k.mark, k.label, base.filter((a) => a.color === k.key).length);
    }
    body.append(chips);
  }

  // 对不上的**不隐藏**，明确告诉用户有东西要处理（设计上从不静默丢弃）
  const lost = base.filter((a) => a.state && a.state !== 'found').length;
  if (lost) {
    const warn = document.createElement('div');
    warn.className = 'annlist__warn';
    warn.textContent = t('main.lostCount', { n: lost });
    body.append(warn);
  }

  const shown = (annTab === 'mine' && annFilter)
    ? base.filter((a) => a.color === annFilter)
    : base;
  if (!shown.length) {
    const empty = document.createElement('div');
    empty.className = 'annlist__warn';
    empty.textContent = annTab === 'thread'
      ? t('main.emptyThreads')
      : t('main.emptyNotes');
    body.append(empty);
    return;
  }

  // ── 问 AI 栏：每一条是一个**对话**，不是批注。
  //    点它先跳到那段文字，再把抽屉拉起来 —— 两件事一起做，
  //    因为「我在这问过什么」和「我要接着问」本来就是同一个动作。
  if (annTab === 'thread') {
    for (const a of shown) {
      const ok = !a.state || a.state === 'found';
      const msgs = Array.isArray(a.messages) ? a.messages : [];
      const asks = msgs.filter((m) => m.role === 'user');

      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'annlist__item is-thread' + (ok ? '' : ' is-lost');

      const i = document.createElement('i');
      i.textContent = '💬';

      const ex = document.createElement('span');
      ex.className = 'annlist__excerpt';
      // display 是给「人看的文本」（公式还原成 $TeX$）；老数据没有它时
      // 退回 exact —— 那是含 KaTeX 副本的匹配用文本，至少不吞内容。
      ex.innerHTML = inlineHtml(
        (a.quote && (a.quote.display || a.quote.exact)) || t('main.quoteLost'),
        { math: true });
      btn.append(i, ex);

      if (asks.length) {
        const cnt = document.createElement('span');
        cnt.className = 'annlist__angle';
        cnt.textContent = t('main.asksCount', { n: asks.length });
        btn.append(cnt);
      }

      // 预览最后一次提问。空线程（例如数据恢复时丢掉内容的）要明说，
      // 否则点开一个空抽屉会让人以为功能坏了。
      const note = document.createElement('span');
      note.className = 'annlist__note';
      const lastQ = asks[asks.length - 1];
      note.innerHTML = inlineHtml(lastQ
        ? t('main.questionPreview', { text: lastQ.text })
        : t('main.emptyThread'), { math: true });
      btn.append(note);

      btn.addEventListener('click', () => {
        if (ok) jumpToAnn(a);
        openMarkThread(a);
      });
      attachAnnMenu(btn, a, ok);
      body.append(btn);
    }
    return;
  }

  for (const a of shown) {
    // 对不上的仍然列出来，但标灰 —— 它们**没有消失**，只是需要你重锚
    const ok = !a.state || a.state === 'found';
    const k = KINDS.find((x) => x.key === a.color) || KINDS[0];
    const btn = document.createElement('button');
    btn.className = 'annlist__item' + (ok ? '' : ' is-lost');
    btn.type = 'button';
    const i = document.createElement('i');
    i.textContent = k.mark;
    // 摘录包在 span 里，靠 CSS 出省略号 —— 长文本不该把清单格子撑破
    const ex = document.createElement('span');
    ex.className = 'annlist__excerpt';
    ex.innerHTML = inlineHtml(a.quote.display || a.quote.exact || '',
                              { math: true });
    btn.append(i, ex);

    // 教程自带的示例：标出来，免得用户以为是自己以前划的
    if (a.demo) {
      const tag = document.createElement('span');
      tag.className = 'annlist__angle';
      tag.textContent = t('main.demoTag');
      btn.append(tag);
    }

    // 自己写的话也列出来 —— 摘录只说"哪一段"，批注才说"为什么"
    if (a.body) {
      const note = document.createElement('span');
      note.className = 'annlist__note';
      note.innerHTML = inlineHtml(a.body, { math: true });
      btn.append(note);
    }
    if (ok) btn.addEventListener('click', () => jumpToAnn(a));
    else btn.title = t('main.lostTitle') + ' · ' + t('main.rightClickDelete');
    attachAnnMenu(btn, a, ok);
    body.append(btn);
  }
}

function jumpToAnn(a) {
  const el = document.querySelector(`mark.hl[data-ann="${a.ann_id}"]`);
  if (!el) return;
  if (mode === 'page') goToPageOf(el);
  else el.scrollIntoView({ block: 'center' });
  el.classList.add('hl--flash');
  setTimeout(() => el.classList.remove('hl--flash'), 1000);
}

/** 清单页点一条标注：打开那本书 → 跳到这一处 → 问 AI 的直接拉开抽屉。 */
async function openAnnFromCatalog(item) {
  if (!item || !item.book_id) return;
  if (currentBook !== item.book_id) {
    const ok = await openBook(item.book_id);
    if (!ok) return;
  }
  const a = allMarks().find((x) => x.ann_id === item.ann_id);
  if (!a) return;
  jumpToAnn(a);
  if (a.kind === 'thread') openMarkThread(a);
}

/** 跳到第 idx 章（从 0 数）。
 *
 * 滚动模式下目标是**章首标记**，不是章里的第一个段落 —— 章首标记
 * （"第 N 章" + 标题 + 分隔线）在段落**上面**，只滚到段落的话章首就被
 * 滚出屏幕了。而且页眉是粘性的，靠 `.chapter-start` 的 `scroll-margin-top`
 * 给它让位。
 */
function jumpToChapter(idx) {
  const ch = payload && payload.chapters[idx];
  if (!ch) return;
  const head = document.querySelector(`.chapter-start[data-chapter="${idx}"]`);
  const first = units[ch.start_index] && units[ch.start_index]._el;
  const target = head || first;
  if (!target) return;

  if (mode === 'page') {
    goToPageContaining(target);
  } else {
    target.scrollIntoView({ block: 'start' });
  }

  // 立刻重算一次「我在第几章」。
  //
  // scrollIntoView 改的是滚动位置，而页眉/目录高亮挂在 scroll 事件上 ——
  // 事件是异步的，于是视图已经跳到第 4 章了、目录却还停在第 3 章。
  // 显式跳转必须**同步**把状态更新掉，不能指望副作用。
  updateProgress();
}

/** 书架数据里找书名，给「正在打开…」的提示用。 */
function bookTitleById(id) {
  for (const group of (library && library.groups) || []) {
    for (const b of group.books || []) {
      if (b.id === id) return b.title || '';
    }
  }
  return '';
}

async function openBook(bookId) {
  // 切书 = 上一轮的对话结束。先 abort，别让旧流写进新书的 DOM。
  live.abort();
  liveAnswer = null;
  clearLivePaint();
  clearLiveError();
  document.body.classList.remove('is-streaming');

  // 先收起来：加载期间左栏还挂着上一本书的计划，会让人以为新书也学到这里了。
  tutorPlan.clear();

  const seq = ++openSeq;
  $('book-title').textContent = t('book.loading');
  // 打开书要解析会话、清洗、分章、排版，几秒都可能；给一个和「AI 归置」
  // 同款的全屏转圈，让人知道程序在干活，而不是卡死了。
  showBusy(t('book.loadingBusy', {
    title: bookTitleById(bookId) || t('shelf.title'),
  }), t('book.loadingHint'));
  const finishOpen = (value) => {
    // 用户中途点了另一本书：旧请求不能把新书的遮罩撤掉。
    if (seq === openSeq) hideBusy();
    return value;
  };
  // 载入中 / 失败都没有「书」可操作，按钮先收起来；成功后再放出来
  $('read-tools').hidden = true;

  let p;
  try {
    // 统一走「书」路由：AI 布局里的书、旧复合书、一整场会话都能解析。
    p = await (await fetch('/api/book/' + encodeURIComponent(bookId))).json();
  } catch (e) {
    if (seq !== openSeq) return finishOpen(false);  // 已切到别的书，别报错盖标题
    $('book-title').textContent = t('book.loadFailed', { msg: e.message });
    return finishOpen(false);
  }
  // 在**改任何 DOM / 全局状态之前**判断：这次响应还作数吗？
  if (seq !== openSeq) return finishOpen(false);
  if (p.error) {
    $('book-title').textContent = t('book.loadFailed', { msg: apiError(p) });
    return finishOpen(false);
  }

  payload = p;
  currentBook = (p.book && p.book.id) || bookId;
  localStorage.setItem(KEY_BOOK, currentBook);
  document.body.classList.remove('is-shelf');
  $('shelf-tools').hidden = true;
  $('read-tools').hidden = false;
  pageIndex = 0;

  // ── live 书：底部输入框 + 强制滚动 ──
  // 判定以 payload 的 `live` 为准；旧深链（/api/book/<sid>）也要认出来。
  liveMode = Boolean(p.live);
  builtinMode = Boolean(p.builtin);
  document.body.classList.toggle('is-builtin', builtinMode);
  document.body.classList.toggle('is-live', liveMode);
  // 导入书才有「补图 / 换图」：genui.js 据此决定右键是否接管。
  document.body.classList.toggle('is-imported', Boolean(p.imported));
  $('composer').hidden = !liveMode;
  $('mode-toggle').disabled = liveMode;
  $('composer-status').textContent = '';
  // live 书可以 AI 重新分章（后端按快照 + 新内容「一轮一章」续接）。
  const liveSid = p.live_session_id
    || (p.session && p.session.source === 'live' ? p.session.session_id : '');
  if (liveMode) {
    // 翻页模式下的流式分页本阶段不做 —— 内容每一帧都在变，
    // 分页点会不停漂移。先强制滚动。
    if (mode === 'page') setMode('scroll');
    live.attach(liveSid);
  } else {
    live.reset();
  }
  // 辅导书：从会话的 plan.json 拉计划。普通书 clear 之后不会发请求。
  // `tutor_session_id` 由后端给出，用的是**源会话 id**，不是书的视图 id。
  if (p.tutor) void tutorPlan.load(p.tutor_session_id || liveSid);
  if (builtinMode) {
    // 教程的章节来自内置 JSON：没有「重新分章」这个动作。
    $('read-tools').hidden = true;
  }

  const meta = p.session;
  document.title = meta.title;
  $('book-title').textContent = meta.title;
  $('book-meta').textContent = t('book.meta', {
    source: meta.source,
    cwd: meta.cwd,
    date: (meta.started_at || '').slice(0, 16).replace('T', ' '),
    paras: p.stats.prose,
    chars: fmtNumber(p.total_chars),
  });
  $('toc-foot-text').textContent = t('book.chapterCount', { n: p.chapters.length });
  $('back-to-shelf').hidden = false;

  units = p.units;
  measurePoints = renderReader($('paper'), p, { onCard: openCard });
  renderToc($('toc'), p, { onJump: (c) => jumpToChapter(c.index) });

  // 标注要在正文渲染出来之后才能对锚 —— 它靠的是渲染完的 DOM 里的文字。
  // 这一步会顺带把上次标注里"原文已变、对不上的"标成待重锚，而不是丢掉。
  //
  // ⚠ 标注挂在**源会话**上，不挂在书 id 上（书只是视图）。
  // 一本拼接书可能涉及多场源会话，所以把 `annotation_sources` **整组**
  // 交给 marks.js：它负责按源会话分发加载/保存（阶段 2）。
  // `legacy_annotation_books` 是旧复合书 id —— 老标注的 book 还是它们。
  const sources = p.annotation_sources
    || (p.annotation_scope ? [p.annotation_scope] : []);
  await loadMarks($('paper'), sources, renderAnnList,
                  p.hidden_blocks || [], p.legacy_annotation_books || []);
  // 标注加载也是一次 await；这期间用户可能已经点开了另一本书。
  if (seq !== openSeq) return finishOpen(false);

  resetRail($('rail-body'));
  $('scroller').scrollTop = 0;

  if (mode === 'page') relayout();
  else updateProgress();
  railAuto.apply();     // 书的字号/尺寸定下来之后再算自动宽度

  return finishOpen(true);
}

// ── 改名 / 删除（右键菜单） ───────────────────────────────────────
//
// 三个层级（书架分组 / 书架条目 / 目录章节）共用一套流程：
//   右键 → 菜单 → 弹窗 → POST /api/edit → 刷新
//
// 后端只写 `library/overrides.json`。界面上的"删除"在源文件里只是 hidden ——
// 原始对话和标注一条都不销毁（理由见 book/overrides.py 顶部）。

async function postEdit(body) {
  const res = await fetch('/api/edit', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  let data = {};
  try {
    data = await res.json();
  } catch (_) {
    // 非 JSON 响应 —— 下面统一报 HTTP 状态
  }
  if (!res.ok || data.error) throw new Error(apiError(data, 'err.edit.failed'));
  return data;
}

/** 改完书架结构后：重新取数据，只在读者还停在书架时才重画。
 *
 * `refreshLibrary()` 要等后端把整片书架重算一遍（书多时要好几秒）。这段
 * 时间里用户常常已经点开了一本书 —— 那时再调 `showShelf` 就会把正在读
 * 的书一脚踢回书架，看起来像「打开书闪退回书架」。书架数据已经更新进
 * `library`，以后回书架时自然是最新的。
 */
async function refreshShelfAfterEdit() {
  await refreshLibrary();
  // 正在读书（或已在打开另一本书）就别动界面：只保留刚取到的新书架数据。
  if (!currentBook && document.body.classList.contains('is-shelf')) {
    showShelf({ refresh: false });
  }
}

async function refreshLibrary() {
  library = await (await fetch('/api/library')).json();
}

/** 在本地书架数据里找一本书。 */
function findShelfBook(bookId) {
  for (const g of shelfGroups()) {
    const books = g.books || [];
    const i = books.findIndex((b) => b.id === bookId);
    if (i >= 0) return { group: g, book: books[i], index: i };
  }
  return null;
}

/** 改完书名 / 换完分组：先改本地数据立刻重画书架，再等于后台的整表重建。
 *
 * 后端改完 overrides 后，下一次 `/api/library` 要把整张书架重新拼一遍
 * （150+ 本书约 1.5~2 秒）。用户只是改了一个字、挪了一本书，界面不该
 * 等这两秒才有反应。`mutate(library)` 先动本地数据并立刻重画；随后照常
 * `refreshShelfAfterEdit()` 用服务端的权威结果覆盖（真的失败了也只是
 * 回到刷新前的样子，数据不丢）。
 */
function applyLocalEdit(mutate) {
  if (!library) return;
  try { mutate(library); } catch (_) { return; }
  if (!currentBook && document.body.classList.contains('is-shelf')) {
    showShelf({ refresh: false });
  }
}

async function restoreTrashBook(it) {
  showBusy(t('main.restoringBusy', { title: it.title || '' }), '');
  try {
    await postEdit({ action: 'restore_trash_book', trash_id: it.id });
    await refreshLibrary();
    rerenderShelf();
  } catch (e) {
    hideBusy();                 // 错误弹窗必须能点
    editFailed(e);
    return;
  }
  hideBusy();
}

async function purgeTrashBook(it) {
  const ok = await confirmDelete({
    title: t('main.purgeTitle'),
    message: t('main.purgeMsg', { title: it.title || '' }),
    confirmLabel: t('main.purgeConfirm'),
  });
  if (!ok) return;
  showBusy(t('main.purgingBusy', { title: it.title || '' }), '');
  try {
    await postEdit({ action: 'purge_trash_book', trash_id: it.id });
    await refreshLibrary();
    rerenderShelf();
  } catch (e) {
    hideBusy();
    editFailed(e);
    return;
  }
  hideBusy();
}

function rerenderShelf(keepFilter = false) {
  if (!library) return;
  // keepFilter:筛选面板里的点击不要重建这一行 —— 重建会把展开的面板
  // 一起销毁，用户每点一个选项都得重新打开。
  if (!keepFilter) renderShelfFilter();
  renderShelf($('toc'), library, {
    onOpen: openBook, onOrganize: aiOrganizeGroup,
    onRestoreTrash: restoreTrashBook, onPurgeTrash: purgeTrashBook,
  });
  const warn = shelfMissingBanner(library);
  if (warn) $('toc').prepend(warn);
  markCurrentBook($('toc'), null);
}

function editFailed(e) {
  return info({
    title: t('main.opFailed'),
    message: (e && e.message) ? e.message : String(e),
  });
}

// ── 书架结构搜索：分组 / 书名 / 章节名 ─────────────────────────────
// 和右栏「搜索全书架」是两件事：这里只搜标题结构，不搜正文。
let shelfSearchTimer = null;
let shelfSearchSeq = 0;

function restoreShelfList() {
  const results = $('shelf-search-results');
  if (results) {
    results.hidden = true;
    results.replaceChildren();
  }
  const toc = $('toc');
  if (toc) toc.hidden = false;
}

function resetShelfSearch() {
  shelfSearchSeq += 1;
  clearTimeout(shelfSearchTimer);
  const input = $('shelf-search');
  if (input) input.value = '';
  const clear = $('shelf-search-clear');
  if (clear) clear.hidden = true;
  restoreShelfList();
}

/** 把 text 里命中 terms 的片段包成 <mark>（大小写不敏感）。 */
function appendMarked(el, text, terms) {
  const source = String(text || '');
  const lower = source.toLowerCase();
  const ranges = [];
  for (const raw of terms || []) {
    const term = String(raw || '').toLowerCase();
    if (!term) continue;
    let from = 0;
    while (from <= lower.length) {
      const i = lower.indexOf(term, from);
      if (i < 0) break;
      ranges.push([i, i + term.length]);
      from = i + Math.max(1, term.length);
    }
  }
  ranges.sort((a, b) => a[0] - b[0] || b[1] - a[1]);
  const merged = [];
  for (const r of ranges) {
    const last = merged[merged.length - 1];
    if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
    else merged.push([r[0], r[1]]);
  }
  if (!merged.length) {
    el.append(document.createTextNode(source));
    return;
  }
  let pos = 0;
  for (const [s, e] of merged) {
    if (s > pos) el.append(document.createTextNode(source.slice(pos, s)));
    const mark = document.createElement('mark');
    mark.textContent = source.slice(s, e);
    el.append(mark);
    pos = e;
  }
  if (pos < source.length) el.append(document.createTextNode(source.slice(pos)));
}

/** 打开书并跳到第 chapterIndex 章（书架搜索结果点章节用）。 */
async function openBookAt(bookId, chapterIndex) {
  const ok = await openBook(bookId);
  if (!ok || !payload) return;
  const idx = (payload.chapters || []).findIndex(
    (c) => Number(c.index) === Number(chapterIndex));
  if (idx >= 0) jumpToChapter(idx);
}

/** 点分组搜索结果：回到正常书架、展开并把该分组滚到可见处。 */
function revealShelfGroup(item) {
  const input = $('shelf-search');
  if (input) { input.value = ''; input.blur(); }
  shelfSearchSeq += 1;
  clearTimeout(shelfSearchTimer);
  const clear = $('shelf-search-clear');
  if (clear) clear.hidden = true;
  restoreShelfList();
  const heads = [...document.querySelectorAll('#toc .shelf__grouphead')];
  const head = (item.id && heads.find((h) => h.dataset.group === item.id))
    || heads.find((h) => h.dataset.title === item.title);
  if (!head) return;
  const sec = head.closest('.shelf__group');
  if (sec && sec.classList.contains('is-collapsed')) head.click();
  head.scrollIntoView({ block: 'start' });
  head.classList.add('is-flash');
  setTimeout(() => head.classList.remove('is-flash'), 1200);
}

function renderShelfSearchResults(data, q) {
  const host = $('shelf-search-results');
  host.replaceChildren();
  const terms = (data.terms && data.terms.length) ? data.terms : [q.toLowerCase()];
  if (!data.total) {
    const p = document.createElement('p');
    p.className = 'shelf-search__hint';
    p.textContent = t('shelf.searchEmpty');
    host.append(p);
    return;
  }
  const section = (titleKey, rows, cls, build) => {
    if (!rows.length) return;
    const sec = document.createElement('div');
    sec.className = 'shelf-search__section';
    const h = document.createElement('button');
    h.type = 'button';
    h.className = 'shelf-search__heading';
    let open = true;
    const body = document.createElement('div');
    body.className = 'shelf-search__body';
    const label = () => {
      h.textContent = `${open ? '▾' : '▸'} ${t(titleKey)}`;
    };
    h.setAttribute('aria-expanded', 'true');
    h.addEventListener('click', () => {
      open = !open;
      body.hidden = !open;
      h.setAttribute('aria-expanded', String(open));
      label();
    });
    label();
    for (const row of rows) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'shelf-search__item ' + cls;
      build(btn, row);
      body.append(btn);
    }
    sec.append(h, body);
    host.append(sec);
  };
  section('shelf.searchTitleGroup', data.groups || [], 'is-group', (btn, g) => {
    const name = document.createElement('span');
    appendMarked(name, g.title, terms);
    btn.append(name);
    btn.addEventListener('click', () => revealShelfGroup(g));
  });
  section('shelf.searchTitleBook', data.books || [], 'is-book', (btn, b) => {
    const name = document.createElement('span');
    appendMarked(name, b.title, terms);
    btn.append(name);
    if (b.group_title) {
      const sub = document.createElement('span');
      sub.className = 'shelf-search__sub';
      sub.textContent = b.group_title;
      btn.append(sub);
    }
    btn.addEventListener('click', () => { void openBook(b.id); });
  });
  section('shelf.searchTitleChapter', data.chapters || [], 'is-chapter', (btn, c) => {
    const name = document.createElement('span');
    appendMarked(name, c.title, terms);
    btn.append(name);
    const sub = document.createElement('span');
    sub.className = 'shelf-search__sub';
    sub.textContent = t('shelf.searchChapterBook', { book: c.book_title });
    btn.append(sub);
    btn.addEventListener('click', () => { void openBookAt(c.book_id, c.index); });
  });
}

async function runShelfSearch(q) {
  const seq = ++shelfSearchSeq;
  const clear = $('shelf-search-clear');
  if (clear) clear.hidden = !q;
  const results = $('shelf-search-results');
  const toc = $('toc');
  if (!q) {
    restoreShelfList();
    return;
  }
  results.hidden = false;
  toc.hidden = true;
  results.replaceChildren(Object.assign(document.createElement('p'), {
    className: 'shelf-search__hint',
    textContent: t('shelf.searching'),
  }));
  try {
    const res = await fetch('/api/shelf/search?q=' + encodeURIComponent(q),
      { cache: 'no-store' });
    const data = await res.json();
    if (seq !== shelfSearchSeq) return;
    if (!document.body.classList.contains('is-shelf')) return;
    renderShelfSearchResults(data || {}, q);
  } catch (e) {
    if (seq !== shelfSearchSeq) return;
    results.replaceChildren(Object.assign(document.createElement('p'), {
      className: 'shelf-search__hint',
      textContent: t('shelf.searchFailed', { msg: e.message || String(e) }),
    }));
  }
}

$('shelf-search').addEventListener('input', (e) => {
  clearTimeout(shelfSearchTimer);
  const q = e.target.value.trim();
  shelfSearchTimer = setTimeout(() => { void runShelfSearch(q); }, 170);
});
$('shelf-search').addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    e.preventDefault();
    e.target.value = '';
    shelfSearchSeq += 1;
    clearTimeout(shelfSearchTimer);
    const clear = $('shelf-search-clear');
    if (clear) clear.hidden = true;
    restoreShelfList();
  }
});
$('shelf-search-clear').addEventListener('click', () => {
  const input = $('shelf-search');
  input.value = '';
  input.focus();
  shelfSearchSeq += 1;
  clearTimeout(shelfSearchTimer);
  const clear = $('shelf-search-clear');
  if (clear) clear.hidden = true;
  restoreShelfList();
});

// ── 阶段 5：AI 重新分章 ─────────────────────────────────────────────
//
// 为什么按钮只在阅读态出现：它改的是**源会话**的分章缓存，一场会话
// 可能被好几本书引用。没打开书的时候按它，用户根本不知道会改到哪些书。

// 小额花费固定两位小数会被抹成 0；低于一毛时多给一位
const fmtUsd = (v) => (v < 0.1 ? `$${v.toFixed(3)}` : `$${v.toFixed(2)}`);
const fmtCny = (v) => (v < 1 ? `¥${v.toFixed(2)}` : `¥${v.toFixed(1)}`);

/** 耗时操作的全屏提示：转圈 + 正在做什么。
 *
 * AI 归置/重新分章可能等几分钟；打开书、删除、恢复也要一到几秒。
 * 没有反馈用户会以为卡死，所以统一用这一层，顺便挡住重复点击。
 */
function showBusy(text, hintText = t('main.busyHint')) {
  hideBusy();
  busyEl = document.createElement('div');
  busyEl.className = 'ai-busy';
  busyEl.setAttribute('role', 'status');
  busyEl.setAttribute('aria-live', 'polite');
  busyEl.setAttribute('aria-busy', 'true');

  const box = document.createElement('div');
  box.className = 'ai-busy__box';

  const spin = document.createElement('div');
  spin.className = 'ai-busy__spin';
  spin.setAttribute('aria-hidden', 'true');

  const main = document.createElement('div');
  main.className = 'ai-busy__text';
  main.textContent = text;

  box.append(spin, main);
  if (hintText) {
    const hint = document.createElement('div');
    hint.className = 'ai-busy__hint';
    hint.textContent = hintText;
    box.append(hint);
  }
  busyEl.append(box);
  document.body.append(busyEl);
}

function hideBusy() {
  if (busyEl) {
    busyEl.remove();
    busyEl = null;
  }
}

/** 按块 ID 找回阅读位置。块是内容锚，页/滚动位置都会漂。 */
function restoreToBlock(anchorId) {
  if (!anchorId) return false;
  const node = [...$('paper').querySelectorAll('[data-block-id]')]
    .find((n) => n.dataset.blockId === anchorId);
  if (!node) return false;
  if (mode === 'page') goToPageContaining(node);
  else node.scrollIntoView({ block: 'start' });
  updateProgress();
  return true;
}

async function aiRechapter() {
  if (rechapterRunning || !currentBook || !payload) return;

  const est = payload.rechapter_estimate
    || { sessions: 0, eligible_sessions: 0, usd: 0, cny: 0 };
  if (!est.eligible_sessions) {
    return info({
      title: t('main.noRechaptersTitle'),
      message: t('main.noRechaptersMsg'),
    });
  }

  // 价目表认不出当前模型时，后端给 est.cost_known=false —— 不能把兜底
  // 猜出来的数字当成报价展示给用户。
  const estimateKnown = est.cost_known !== false;
  const message = [
    t('main.rechapterSummary', { sessions: est.sessions, eligible: est.eligible_sessions }),
    estimateKnown
      ? t('main.rechapterEstimate', { usd: fmtUsd(est.usd), cny: fmtCny(est.cny) })
      : t('main.rechapterUnknownCost'),
  ];
  if (estimateKnown) {
    message.push(t('main.rechapterNote'));
  }
  message.push(
    t('main.rechapterOnce'),
    t('main.rechapterManual'),
    t('main.rechapterAffects'),
  );

  // 「未归置」里的书是现算的视图，改不了名 —— 那种书不显示勾选框。
  const canRename = !payload.unplaced;
  const choice = await confirmAction({
    title: t('main.rechapterTitle'),
    message: message.join('\n'),
    confirmLabel: t('main.rechapterStart'),
    ...(canRename ? {
      checkboxLabel: t('main.rechapterRename'),
      checkboxChecked: true,
    } : {}),
  });
  if (!choice) return;
  const renameTitle = Boolean(choice && choice.checked);

  const bookId = currentBook;
  const anchorId = (() => {
    const here = topVisibleBlock();
    return here && here.dataset ? here.dataset.blockId : '';
  })();
  // 汇率由后端给出；旧响应没有这个字段时用估算值反推
  const rate = est.cny_rate || (est.usd > 0 ? est.cny / est.usd : 7.2);

  rechapterRunning = true;
  $('ai-rechapter').disabled = true;
  showBusy(t('main.rechapterRunning'));

  try {
    const res = await fetch('/api/ai/rechapter', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ book_id: bookId, rename_title: renameTitle }),
    });
    let data = {};
    try { data = await res.json(); } catch (_) { /* 统一报 HTTP 状态 */ }
    if (!res.ok || data.error) throw new Error(apiError(data, 'err.rechapter.failed'));

    hideBusy();     // 结果已经回来，先把"正在跑"的提示撤掉，再弹汇总
    // 第一次成功调用可能刚开始试用计时，徽标要跟着变。
    document.dispatchEvent(new CustomEvent('acb:license-changed'));

    const results = data.results || [];
    const done = results.filter((r) => !r.error && !r.skipped).length;
    const skipped = results.filter((r) => r.skipped).length;
    const failed = results.filter((r) => r.error).length;
    const cost = Number(data.total_cost) || 0;
    const costCnyRaw = Number(data.total_cost_cny);
    const costCny = Number.isFinite(costCnyRaw) ? costCnyRaw : cost * rate;

    // 分章缓存变了，书架上的章节数/待办归属也可能变
    await refreshLibrary();
    // 用户中途回到书架就不强行把书重新打开（尊重他当前在做的事）
    if (currentBook === bookId) {
      const stillHere = await openBook(bookId);
      if (stillHere && !restoreToBlock(anchorId)) jumpToChapter(0);
    }

    const costKnown = data.total_cost_known !== false;
    const lines = [
      t('main.rechapterDone', { done, skipped, failed }),
      costKnown
        ? t('main.rechapterCost', { usd: fmtUsd(cost), cny: fmtCny(costCny) })
        : t('main.rechapterCostUnknown'),
    ];
    const rename = data.rename;
    if (rename && rename.changed && rename.title) {
      lines.push(t('main.rechapterRenamed', { title: rename.title }));
    } else if (rename && rename.error) {
      lines.push(t('main.rechapterRenameFailed', {
        error: apiError(rename, 'err.rechapter.failed'),
      }));
    }
    for (const r of results) {
      if (r.error) {
        lines.push(t('main.rechapterError', {
          title: r.title, error: apiError(r, 'err.rechapter.failed'),
        }));
      }
      else if (r.skipped) lines.push(t('main.rechapterSkipped', { title: r.title }));
    }
    await info({ title: t('main.rechapterDoneTitle'), message: lines.join('\n') });
  } catch (e) {
    hideBusy();     // 错误弹窗必须能点：先撤掉全屏遮罩
    await editFailed(e);
  } finally {
    hideBusy();
    rechapterRunning = false;
    const btn = $('ai-rechapter');
    if (btn) btn.disabled = false;
  }
}

// ── AI 归置：只决定「书在哪个分组」 ─────────────────────────────
//
// 和「AI 重新分章」的区别：这里不碰章节、不改书名、不合并。它只回答
// 「这本书该放进哪个分组」，而且只对「未归置」和「导入的对话」生效。
//
// 两阶段：先用 plan 拿到建议（这一步花钱），让用户逐本复核（换分组 /
// 暂不移动），再用 apply 应用。复核不会重新调 AI。

/** 设置弹窗里「现有分组」的提示：去掉合成组和未归置，只列真正的分组。 */
function organizeHintGroups() {
  return ((library && library.groups) || [])
    .filter((g) => !g.unplaced && !g.synthetic && g.title);
}

async function aiOrganizeGroup(group) {
  if (organizeRunning || !group) return;
  const count = (group.books || []).length;
  if (!count) return;

  // 分类维度：第一次必须定（可以留空让 AI 推断）；之后沿用，想改才点「修改」。
  const saved = (library && library.organize) || {};
  let dimension = String(saved.dimension || '').trim();
  let allowNew = saved.allow_new !== false;
  let sendSettings = false;

  if (!dimension) {
    const cfg = await organizeSettings({
      dimension, allowNew, groups: organizeHintGroups(),
    });
    if (!cfg) return;
    dimension = cfg.dimension;
    allowNew = cfg.allowNew;
    sendSettings = true;
  } else {
    const ok = await confirmAction({
      title: t('main.organizeTitle', { group: group.title }),
      message: [
        group.unplaced
          ? t('main.organizeMsgUnplaced', { n: count })
          : t('main.organizeMsgImported', { n: count }),
        t('main.organizeDimLine', { dim: dimension }),
        allowNew ? '' : t('main.organizeAllowNewOff'),
        t('main.organizeManualNote'),
      ].filter(Boolean).join('\n'),
      confirmLabel: t('main.organizeStart'),
      extraLabel: t('main.organizeEditDimension'),
    });
    if (ok === 'extra') {
      const cfg = await organizeSettings({
        dimension, allowNew, groups: organizeHintGroups(),
      });
      if (!cfg) return;
      dimension = cfg.dimension;
      allowNew = cfg.allowNew;
      sendSettings = true;
    } else if (!ok) {
      return;
    }
  }

  organizeRunning = true;
  showBusy(t('main.organizeRunning'));
  try {
    const body = { group_id: group.id };
    if (sendSettings) {
      body.dimension = dimension;
      body.allow_new = allowNew;
    }
    const res = await fetch('/api/ai/organize', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = {};
    try { data = await res.json(); } catch (_) { /* 统一报 HTTP 状态 */ }
    if (!res.ok || data.error) throw new Error(apiError(data, 'err.organize.failed'));

    hideBusy();     // 复核面板要能操作，先把全屏遮罩撤掉
    // 归置建议这一步是付费调用，可能刚开始试用计时。
    document.dispatchEvent(new CustomEvent('acb:license-changed'));

    const items = data.items || [];
    if (!items.length) {
      await info({
        title: t('main.organizeDoneTitle'),
        message: t('main.organizeNothing'),
      });
      return;
    }

    const costKnown = data.cost_known !== false;
    const cost = Number(data.cost) || 0;
    const cnyRaw = Number(data.cost_cny);
    const costCny = Number.isFinite(cnyRaw) ? cnyRaw : cost * 7.2;
    const costLabel = costKnown
      ? t('main.organizeCost', { usd: fmtUsd(cost), cny: fmtCny(costCny) })
      : t('main.organizeCostUnknown');

    // 后端可能刚把 AI 推断出的维度存下来；先同步到本地，
    // 免得用户取消复核后下次还要重新填。
    if (data.dimension && library) {
      library.organize = {
        dimension: data.dimension,
        allow_new: data.allow_new !== false,
      };
    }

    let message = t('main.organizeReviewMsg', { n: items.length });
    if (data.dimension) {
      message += '\n' + t(
        data.dimension_source === 'inferred'
          ? 'main.organizeDimInferred'
          : 'main.organizeDimLine',
        { dim: data.dimension });
    }
    if ((data.new_blocked || []).length) {
      message += '\n' + t('main.organizeNewBlocked', {
        names: data.new_blocked.join(' · '),
      });
    }
    if (data.ignored) {
      message += '\n' + t('main.organizeIgnored', { n: data.ignored });
    }

    const assignments = await reviewAssignments({
      title: t('main.organizeReviewTitle', { group: group.title }),
      message,
      items,
      groups: data.groups || [],
      costLabel,
    });
    if (assignments === null) return;       // 用户取消：plan 的花费已发生，但不改书架
    if (!assignments.length) {
      return info({
        title: t('main.organizeDoneTitle'),
        message: t('main.organizeNothing'),
      });
    }

    const res2 = await fetch('/api/ai/organize/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ group_id: group.id, assignments }),
    });
    let applied = {};
    try { applied = await res2.json(); } catch (_) { /* 统一报 HTTP 状态 */ }
    if (!res2.ok || applied.error) {
      throw new Error(apiError(applied, 'err.organize.failed'));
    }

    await refreshShelfAfterEdit();

    const moved = (Number(applied.moved) || 0)
      + (Number(applied.placed) || 0);
    const lines = [t('main.organizeDone', {
      moved,
      created: Number(applied.created) || 0,
      skipped: Number(applied.skipped) || 0,
    })];
    if (applied.remaining) {
      lines.push(t('main.organizeRemaining', {
        group: group.title, n: applied.remaining,
      }));
    }
    if ((applied.remaining_titles || []).length) {
      lines.push(t('main.organizeRemainingNames', {
        names: applied.remaining_titles.join(' · '),
      }));
    }
    await info({
      title: t('main.organizeDoneTitle'),
      message: lines.join('\n'),
    });
  } catch (e) {
    hideBusy();
    await editFailed(e);
  } finally {
    hideBusy();
    organizeRunning = false;
  }
}

// ── 阶段 4：手动编辑（分组 / 书 / 章节区间） ─────────────────────
//
// 命名先理顺（旧代码里是反的）：
//   partMenu 其实是"书"，bookMenu 其实是"分组"。
//   现在 bookItemMenu = 一本书，groupMenu = 一个分组。
//
// 所有动作只写 `overrides.layout` 与 `overrides.hidden_ranges`；
// 源 jsonl 和 annotations.json 一个字节都不改。

function shelfGroups() {
  return (library && library.groups) || [];
}

/** 当前书架数据里是否还有这本书（移动章节后源书可能被移空删掉）。 */
function bookExists(bookId) {
  return shelfGroups().some((g) => (g.books || []).some((b) => b.id === bookId));
}

/** 选一个分组。`excludeGroupId` 用来排除"它现在就在这个组"。 */
function pickTargetGroup(ev, { excludeGroupId = '', onPick }) {
  const opts = shelfGroups().filter((g) => !g.unplaced && g.id !== excludeGroupId);
  if (!opts.length) {
    info({ title: t('main.noGroupsTitle'), message: t('main.noGroupsMsg') });
    return;
  }
  showMenu(ev.clientX, ev.clientY, opts.map((g) => ({
    label: g.title,
    onClick: () => onPick(g),
  })));
}

/** 选一本目标书（两级：先分组，再书）。`onPick(book, group, newTitle)`。 */
function pickTargetBook(ev, { excludeBookId = '', allowNew = true, onPick }) {
  pickTargetGroup(ev, {
    onPick: (group) => {
      const items = (group.books || [])
        .filter((b) => b.id !== excludeBookId)
        .map((b) => ({
          label: b.title,
          onClick: () => onPick(b, group, ''),
        }));
      if (allowNew) {
        items.push({
          label: t('main.newBookMenuItem'),
          onClick: async () => {
            const name = await askText({
              title: t('main.newBookTitle'),
              message: t('main.newBookMsg', { group: group.title }),
              placeholder: t('main.bookNamePlaceholder'),
              value: '',
            });
            if (!name) return;
            onPick(null, group, name);
          },
        });
      }
      if (!items.length) {
        info({ title: t('main.groupEmptyTitle'), message: t('main.groupEmptyMsg') });
        return;
      }
      showMenu(ev.clientX, ev.clientY, items);
    },
  });
}

/** 书架：一本书。 */
function bookItemMenu(ev, el) {
  const bookId = el.dataset.book || '';
  const title = el.dataset.title || '';
  const groupId = el.dataset.group || '';
  const unplaced = el.dataset.unplaced === '1';

  // 内置教程完全只读：不给菜单，比弹一个全灰的菜单更干净。
  if (el.dataset.builtin === '1') return;

  // 「我的对话」是合成组：书本身是**只读视图**，唯一能改的是书名。
  // 书名写到 overrides.parts（按源会话），不是布局里的书 id ——
  // 布局每次重算，书 id 没有稳定身份。
  if (el.dataset.live === '1') {
    const src = el.dataset.session
      || ((JSON.parse(el.dataset.sources || '[]') || [])[0] || '');
    showMenu(ev.clientX, ev.clientY, [{
      label: t('main.rename'),
      onClick: async () => {
        const name = await askText({
          title: t('main.renameBookTitle'),
          message: t('main.renameLiveMsg'),
          value: title,
        });
        if (!name || name === title || !src) return;
        try {
          await postEdit({ action: 'rename_part', session_id: src, title: name });
          applyLocalEdit(() => {
            const hit = findShelfBook(bookId);
            if (hit) hit.book.title = name;
          });
          await refreshShelfAfterEdit();
        } catch (e) { editFailed(e); }
      },
    }, {
      // 软删除：只记 hidden。会话文件、图片和批注都保留，确认框要说明。
      label: t('main.deleteLive'),
      danger: true,
      onClick: async () => {
        if (!src) return;
        const ok = await confirmDelete({
          title: t('main.deleteLiveTitle'),
          message: t('main.deleteLiveMsg', { title }),
          confirmLabel: t('main.deleteLiveConfirm'),
        });
        if (!ok) return;
        showBusy(t('main.deletingBusy', { title }), '');
        try {
          await postEdit({ action: 'delete_part', session_id: src });
          await refreshShelfAfterEdit();
        } catch (e) {
          hideBusy();
          editFailed(e);
          return;
        }
        hideBusy();
      },
    }]);
    return;
  }

  // 导入的书：内容只读，能改的只有显示名，以及删掉这份应用内副本。
  if (el.dataset.imported === '1') {
    const src = el.dataset.session
      || ((JSON.parse(el.dataset.sources || '[]') || [])[0] || '');
    showMenu(ev.clientX, ev.clientY, [
      {
        label: t('main.rename'),
        onClick: async () => {
          const name = await askText({
            title: t('main.renameBookTitle'),
            message: t('main.renameImportedMsg'),
            value: title,
          });
          if (!name || name === title || !src) return;
          try {
            await postEdit({ action: 'rename_part', session_id: src, title: name });
            applyLocalEdit(() => {
              const hit = findShelfBook(bookId);
              if (hit) hit.book.title = name;
            });
            await refreshShelfAfterEdit();
          } catch (e) { editFailed(e); }
        },
      },
      {
        label: t('main.deleteImport'),
        danger: true,
        onClick: async () => {
          const ok = await confirmDelete({
            title: t('main.deleteImportTitle'),
            message: t('main.deleteImportMsg', { title }),
            confirmLabel: t('main.deleteImportConfirm'),
          });
          if (!ok) return;
          showBusy(t('main.deletingBusy', { title }), '');
          try {
            // 和普通书一样先进回收站：只隐藏，导入副本和划线都保留。
            await postEdit({ action: 'delete_part', session_id: src });
            await refreshShelfAfterEdit();
          } catch (e) {
            hideBusy();
            editFailed(e);
            return;
          }
          hideBusy();
        },
      },
    ]);
    return;
  }

  showMenu(ev.clientX, ev.clientY, [
    {
      // 固定 = 立刻把这本书的源会话复制进 Recto 自己的存档，
      // 不依赖设置里的“每次打开自动备份”。Claude Code 清理源文件后，
      // 这本书仍然能从存档读出来。
      label: t('main.pinBook'),
      onClick: async () => {
        let sids = [];
        try { sids = JSON.parse(el.dataset.sources || '[]'); } catch (_) { sids = []; }
        if (!Array.isArray(sids) || !sids.length) {
          await info({
            title: t('main.pinDoneTitle'),
            message: t('main.pinNoSources'),
          });
          return;
        }
        try {
          const res = await fetch('/api/claude-backup/pin', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ session_ids: sids }),
          });
          let data = {};
          try { data = await res.json(); } catch (_) { /* 非 JSON */ }
          if (!res.ok || data.error) {
            throw new Error(apiError(data, 'err.claude_backup.no_sessions'));
          }
          const n = (Number(data.copied) || 0) + (Number(data.skipped) || 0);
          const miss = Array.isArray(data.missing) ? data.missing.length : 0;
          await info({
            title: t('main.pinDoneTitle'),
            message: miss
              ? t('main.pinMissingMsg', { n: miss })
              : t('main.pinDoneMsg', { n }),
          });
        } catch (e) {
          await info({
            title: t('main.pinDoneTitle'),
            message: t('main.pinFailed', { msg: e.message }),
          });
        }
      },
    },
    {
      label: unplaced ? t('main.renameMoveFirst') : t('main.rename'),
      disabled: unplaced,
      onClick: async () => {
        const name = await askText({
          title: t('main.renameBookTitle'),
          message: t('main.renameBookMsg'),
          value: title,
        });
        if (!name || name === title) return;
        try {
          await postEdit({ action: 'rename_view_book', book_id: bookId, title: name });
          applyLocalEdit(() => {
            const hit = findShelfBook(bookId);
            if (hit) hit.book.title = name;
          });
          await refreshShelfAfterEdit();
        } catch (e) { editFailed(e); }
      },
    },
    {
      label: t('main.moveToGroup'),
      onClick: () => {
        pickTargetGroup(ev, {
          excludeGroupId: groupId,
          onPick: async (g) => {
            try {
              await postEdit({ action: 'move_view_book', book_id: bookId, group_id: g.id });
              applyLocalEdit((lib) => {
                const hit = findShelfBook(bookId);
                if (!hit) return;
                hit.group.books.splice(hit.index, 1);
                const target = (lib.groups || []).find((x) => x.id === g.id);
                if (target) {
                  target.books = target.books || [];
                  target.books.push(hit.book);
                }
              });
              await refreshShelfAfterEdit();
            } catch (e) { editFailed(e); }
          },
        });
      },
    },
    {
      label: t('main.mergeInto'),
      onClick: () => {
        pickTargetBook(ev, {
          excludeBookId: bookId,
          allowNew: false,
          onPick: async (target) => {
            if (!target) return;
            const ok = await confirmDelete({
              title: t('main.mergeTitle'),
              message: t('main.mergeMsg', { source: title, target: target.title }),
              confirmLabel: t('main.mergeConfirm'),
            });
            if (!ok) return;
            try {
              await postEdit({
                action: 'merge_view_books',
                source_id: bookId,
                target_id: target.id,
              });
              await refreshShelfAfterEdit();
            } catch (e) { editFailed(e); }
          },
        });
      },
    },
    {
      label: t('main.deleteBook'),
      danger: true,
      onClick: async () => {
        const ok = await confirmDelete({
          title: t('main.deleteFromShelf'),
          message: t('main.deleteBookMsg', { title }),
        });
        if (!ok) return;
        showBusy(t('main.deletingBusy', { title }), '');
        try {
          await postEdit({ action: 'delete_view_book', book_id: bookId });
          await refreshShelfAfterEdit();
        } catch (e) {
          hideBusy();
          editFailed(e);
          return;
        }
        hideBusy();
      },
    },
  ]);
}

/** 书架：一个分组。 */
function groupMenu(ev, el) {
  const groupId = el.dataset.group || '';
  const title = el.dataset.title || '';
  const unplaced = el.dataset.unplaced === '1';

  showMenu(ev.clientX, ev.clientY, [
    {
      label: unplaced ? t('main.renameGroupUnplaced') : t('main.renameGroup'),
      disabled: unplaced,
      onClick: async () => {
        const name = await askText({
          title: t('main.renameGroup'),
          message: t('main.renameGroupMsg'),
          value: title,
        });
        if (!name || name === title) return;
        try {
          await postEdit({ action: 'rename_view_group', group_id: groupId, title: name });
          applyLocalEdit((lib) => {
            const g = (lib.groups || []).find((x) => x.id === groupId);
            if (g) g.title = name;
          });
          await refreshShelfAfterEdit();
        } catch (e) { editFailed(e); }
      },
    },
    {
      label: t('main.newBookMenuItemPlain'),
      disabled: unplaced,
      onClick: async () => {
        const name = await askText({
          title: t('main.newBookTitle'),
          message: t('main.newBookMsg2'),
          placeholder: t('main.bookNamePlaceholder'),
          value: '',
        });
        if (!name) return;
        try {
          await postEdit({ action: 'create_view_book', group_id: groupId, title: name });
          await refreshShelfAfterEdit();
        } catch (e) { editFailed(e); }
      },
    },
    {
      label: t('main.deleteGroup'),
      danger: true,
      disabled: unplaced,
      onClick: async () => {
        const ok = await confirmDelete({
          title: t('main.deleteGroupTitle'),
          message: t('main.deleteGroupMsg', { title }),
        });
        if (!ok) return;
        try {
          await postEdit({ action: 'delete_view_group', group_id: groupId });
          await refreshShelfAfterEdit();
        } catch (e) { editFailed(e); }
      },
    },
  ]);
}

/** 这一章在**书里**实际开始的那一块（原始块 ID）。
 *
 * 不能用 `source_block_id` 就完事：跨书边界合成的「（续）」章，
 * 它的源章块在区间起点**之前**，拿它做切点会把这一章前面的内容
 * 一起切走。书里实际渲染的首块才是正确的切点。
 */
function chapterCutBlock(ch) {
  const u = payload && payload.units && payload.units[ch.start_index];
  if (u && u.block_id) return rawBlockId(u.block_id);
  return ch.source_block_id || '';
}

/** 「移到另一本书」只搬这一章：终点是下一章的开头。
 *
 * 下一章属于另一场源会话时终点留空 —— 后端按"这场会话在这本书里
 * 剩下的全部内容"来切。跨会话的区间没法用一个块 ID 表达。
 */
function nextChapterCutBlock(ch) {
  const i = payload.chapters.indexOf(ch);
  const next = payload.chapters[i + 1];
  if (!next) return '';
  const a = ch.source_session || currentBook;
  const b = next.source_session || currentBook;
  return a === b ? chapterCutBlock(next) : '';
}

/** 阅读态：目录里的一章 */
function chapterMenu(ev, el) {
  // live 书的章是对话自动形成的；教程的章来自内置 JSON ——
  // 改名/删除/拆书都不成立（后端也会拒绝）。
  if (liveMode || builtinMode) return;
  const idx = Number(el.dataset.chapter);
  const ch = payload && payload.chapters[idx];
  if (!ch) return;

  const hasOther = payload.chapters.length > 1;

  // 拼接书里的章带着它自己的来源身份。写 overrides 必须用**源会话 id +
  // 源块 id**，不能拿 currentBook —— 它可能是书 id，写进去就是一个
  // 不存在的会话：改名看起来成功，刷新后消失。
  const editSid = ch.source_session
    || (payload && payload.imported_session_id) || currentBook;
  const editBlock = ch.source_block_id || ch.block_id || '';
  const editStart = Number.isInteger(ch.source_start_index)
    ? ch.source_start_index
    : ch.start_index;
  // 跨书边界合成的「（续）」章没有源章身份，改名/删除会改到别的章上。
  const canEdit = !ch.continued;

  // 改名/删除写的是 `overrides.chapters[源会话 id]`，所以要先弄清
  // **除了当前这本，还有哪几本书也收录了这场源会话**。
  //
  // 以前的判断是 `ch.source_session !== currentBook`：currentBook 是
  // 书视图 id（`b-…`），source_session 是源会话 id，两者永远不相等，
  // 于是几乎每章都误报「这一章属于另一场源会话」。现在按书架上真实
  // 的 `sources` 数，只有确实还被别的书收录时才提示。
  const otherBooks = booksSharingSession(
    shelfGroups(), currentBook, ch.source_session || '');

  // 导入的书只能改章名 / 删章：拆分和移动会写进手动布局，
  // 而导入书的身份来自文件内容 hash（后端也会拒绝）。
  const importedBook = Boolean(payload && payload.imported);

  const items = [
    {
      label: canEdit ? t('main.renameChapter') : t('main.renameChapterContinued'),
      disabled: !canEdit,
      onClick: async () => {
        if (!canEdit) return;
        const name = await askText({
          title: t('main.renameChapter'),
          message: t('main.renameChapterMsg')
            + (otherBooks.length
              ? t('main.renameChapterOtherSession', { n: otherBooks.length })
              : ''),
          value: ch.title,
          confirmLabel: t('common.save'),
        });
        if (!name || name === ch.title) return;
        try {
          await postEdit({
            action: 'rename_chapter',
            session_id: editSid,
            start_index: editStart,
            block_id: editBlock,
            title: name,
          });
          ch.title = name;
          renderToc($('toc'), payload, { onJump: (c) => jumpToChapter(c.index) });
          updateProgress();      // 页眉如果正显示这一章，跟着改
          // 章名变长可能让章首多占一行 —— 翻页模式的切分点要重算
          if (mode === 'page') relayout();
        } catch (e) { editFailed(e); }
      },
    },
    {
      label: !canEdit ? t('main.deleteChapterContinued')
        : (hasOther ? t('main.deleteChapter') : t('main.deleteChapterLast')),
      danger: true,
      disabled: !canEdit || !hasOther,
      onClick: async () => {
        if (!canEdit) return;
        const ok = await confirmDelete({
          title: t('main.deleteChapter'),
          message: t('main.deleteChapterMsg', { title: ch.title })
            + (otherBooks.length
              ? t('main.deleteChapterOtherSession', { n: otherBooks.length })
              : ''),
        });
        if (!ok) return;

        // 记住当前读到哪个块 —— 删章之后重排，尽量把读者放回原地。
        // 块用 data-block-id 认，**不用页码/滚动位置**（会漂）。
        const here = topVisibleBlock();
        const anchorId = here && here.dataset ? here.dataset.blockId : '';

        try {
          await postEdit({
            action: 'delete_chapter',
            session_id: editSid,
            start_index: editStart,
            block_id: editBlock,
          });
          await openBook(currentBook);

          if (anchorId) {
            const node = [...$('paper').querySelectorAll('[data-block-id]')]
              .find((n) => n.dataset.blockId === anchorId);
            if (node) {
              if (mode === 'page') goToPageContaining(node);
              else node.scrollIntoView({ block: 'start' });
              updateProgress();
              return;
            }
          }
          // 原来读的那块正好在被删的章里 —— 落到原章节位置（现在是后一章，
          // 如果删的是最后一章就落到新的最后一章）。
          jumpToChapter(Math.min(idx, Math.max(0, payload.chapters.length - 1)));
        } catch (e) { editFailed(e); }
      },
    },
    {
      // 续章也能拆：拆的是"书里的位置"，不是源会话里的章身份。
      label: t('main.splitChapter'),
      onClick: () => {
        const sid = ch.source_session || currentBook;
        const block = chapterCutBlock(ch);
        if (!sid || !block) {
          info({ title: t('main.cannotSplitTitle'), message: t('main.cannotSplitMsg') });
          return;
        }

        const run = async (groupId) => {
          try {
            const res = await postEdit({
              action: 'split_view_book',
              book_id: currentBook,
              session_id: sid,
              from_block: block,
              group_id: groupId || '',
              title: t('main.splitTitle', {
                book: (payload.book && payload.book.title) || t('main.bookFallback'),
                chapter: ch.title,
              }),
            });
            await refreshLibrary();
            const ok = await openBook(res.book_id);
            if (ok) jumpToChapter(0);
          } catch (e) { editFailed(e); }
        };

        // 书已经在某个分组里 → 新书放同一个组；未归置的书要先选组。
        const gid = payload.group && payload.group.id;
        if (gid && gid !== 'g-unplaced') run(gid);
        else pickTargetGroup(ev, { onPick: (g) => run(g.id) });
      },
    },
    {
      label: t('main.moveChapter'),
      onClick: () => {
        const sid = ch.source_session || currentBook;
        const from = chapterCutBlock(ch);
        const to = nextChapterCutBlock(ch);
        if (!sid || !from) {
          info({ title: t('main.cannotMoveTitle'), message: t('main.cannotMoveMsg') });
          return;
        }

        pickTargetBook(ev, {
          excludeBookId: currentBook,
          allowNew: true,
          onPick: async (target, group, newTitle) => {
            const body = target
              ? {
                action: 'move_chapter', book_id: currentBook,
                session_id: sid, from_block: from, to_block: to,
                target_book_id: target.id,
              }
              : {
                action: 'move_chapter', book_id: currentBook,
                session_id: sid, from_block: from, to_block: to,
                group_id: group.id, new_book_title: newTitle,
              };
            try {
              await postEdit(body);
              await refreshLibrary();
              // 源书可能被移空而消失（尤其是「未归置」里的书，id 是现算的）。
              if (bookExists(currentBook)) await openBook(currentBook);
              else showShelf({ refresh: false });
            } catch (e) { editFailed(e); }
          },
        });
      },
    },
  ];
  showMenu(ev.clientX, ev.clientY,
    importedBook ? items.slice(0, 2) : items);
}

function onTocContextMenu(ev) {
  if (document.body.classList.contains('is-shelf')) {
    const book = ev.target.closest('.shelf__book');
    if (book) {
      ev.preventDefault();
      bookItemMenu(ev, book);
      return;
    }
    const group = ev.target.closest('.shelf__grouphead');
    if (group) {
      ev.preventDefault();
      // 合成的「我的对话」组没有可编辑的身份，右键不弹菜单。
      if (group.dataset.synthetic === '1') return;
      groupMenu(ev, group);
      return;
    }
  } else {
    const item = ev.target.closest('.toc__item');
    if (item) {
      ev.preventDefault();
      chapterMenu(ev, item);
    }
  }
}

$('toc').addEventListener('contextmenu', onTocContextMenu);

// ── 启动 ──────────────────────────────────────────────────────────
let claudeBackupAsked = false;

/**
 * 首次启动问一次：要不要自动备份 Claude Code 聊天记录。
 *
 * 只问 `configured=false` 的情况：用户选过「保持」或「关闭」之后，
 * 后端写 configured=true，以后不再打扰。点取消/关窗则保持默认状态，
 * 下次启动还会问 —— 这正是“默认状态”的含义。
 */
async function maybeAskClaudeBackup() {
  if (claudeBackupAsked) return;
  claudeBackupAsked = true;
  let st;
  try {
    const res = await fetch('/api/claude-backup', { cache: 'no-store' });
    if (!res.ok) return;                 // 旧后端没有这个接口：不弹
    st = await res.json();
  } catch (_) {
    return;
  }
  if (!st || st.configured) return;

  const choice = await confirmAction({
    title: t('claudeBackup.title'),
    message: t('claudeBackup.message'),
    confirmLabel: t('claudeBackup.keep'),
    extraLabel: t('claudeBackup.off'),
    extraValue: 'off',
  });
  if (choice === false) return;           // 取消/关窗：保持默认，下次再问
  const auto = choice !== 'off';
  try {
    await fetch('/api/claude-backup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ auto_backup: auto }),
    });
    if (auto) {
      // 选「保持」时顺手跑一次，用户不需要再去设置里点“立即备份”。
      void fetch('/api/claude-backup/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      }).catch(() => {});
    }
  } catch (_) { /* 设置面板里还能再改 */ }
}

async function boot() {
  const params = new URLSearchParams(location.search);

  const fs = localStorage.getItem(KEY_FS);
  if (fs) document.documentElement.style.setProperty('--font-size', fs + 'px');
  const ln = localStorage.getItem(KEY_LINES);
  if (ln) document.documentElement.style.setProperty('--page-lines', ln);
  const me = localStorage.getItem(KEY_MEASURE);
  if (me) document.documentElement.style.setProperty('--measure', me + 'em');

  const wantMode = params.get('mode');
  if (wantMode === 'page' || wantMode === 'scroll') mode = wantMode;
  setMode(mode);

  try {
    library = await (await fetch('/api/library')).json();
  } catch (e) {
    $('book-title').textContent = t('book.shelfLoadFailed', { msg: e.message });
    return;
  }

  // 书架数据到手后再问：即使弹窗失败也不影响阅读。
  void maybeAskClaudeBackup();

  // 深链 `?book=<会话id>&chapter=<第几章>&mode=<scroll|page>` 可以直接打开
  // 某本书的某一章（也能用来分享）。否则就是「上次读到哪本，接着读哪本」——
  // 这是「我读到哪」那个功能，自动的、隐形的，所以不需要书签。
  const last = params.get('book') || localStorage.getItem(KEY_BOOK);

  // 首次启动：把教程当成「第一本书」自动打开，但**只打开一次**。
  // 迁移来的老用户 first_run=false，不会被劫持；教程仍然固定排在
  // 书架第一组，随时能找到。
  const seenKey = `${KEY_TUTORIAL_SEEN}.${lang()}`;
  if (!last && library && library.first_run
      && localStorage.getItem(seenKey) !== '1'
      && library.tutorial && library.tutorial.book_id
      && await openBook(library.tutorial.book_id)) {
    localStorage.setItem(seenKey, '1');
    return;
  }

  if (!last || !(await openBook(last))) {
    showShelf({ refresh: false });   // 上面刚取过书架，别再取一遍
    return;
  }

  const ch = Number(params.get('chapter'));
  if (Number.isInteger(ch) && ch > 0) jumpToChapter(ch - 1);
}

// ── 授权徽标 ──────────────────────────────────────────────────────
// 只在未激活时显示。它不做权限判断（后端闸门才是唯一防线），
// 只是让「为什么 AI 用不了、去哪激活」有个一直看得见的入口。
async function refreshLicenseBadge() {
  const badge = $('license-badge');
  if (!badge) return;
  try {
    const res = await fetch('/api/license', { cache: 'no-store' });
    if (!res.ok) throw new Error(String(res.status));
    const st = await res.json();
    if (st.active) {
      badge.hidden = true;
      return;
    }
    const trial = st.trial || null;
    const trialState = trial ? String(trial.state || '') : '';
    badge.hidden = false;
    if (trialState === 'active') {
      badge.textContent = t('controls.licenseTrial',
                             { n: Number(trial.days_left) || 0 });
      badge.title = t('controls.licenseTitleTrial');
    } else if (trialState === 'unused') {
      badge.textContent = t('controls.licenseTrialUnused');
      badge.title = t('controls.licenseTitleTrial');
    } else {
      badge.textContent = t('controls.licenseInactive');
      badge.title = t('controls.licenseTitle');
    }
  } catch {
    badge.hidden = true;        // 旧后端 / 临时失败：不拿它干扰阅读
  }
}
$('license-badge').addEventListener('click', () => openSettings({ focusLicense: true }));
document.addEventListener('acb:license-changed', refreshLicenseBadge);
refreshLicenseBadge();

// ── 控件 ──────────────────────────────────────────────────────────
$('settings-btn').addEventListener('click', () => openSettings());

// 检查更新（左栏最底部）：只在用户点击时联网。发现新版本后同一个按钮
// 变成强调色的「更新到 x.y.z」，再点就在新标签页打开商店页（或 version.json
// 指定的地址）。和设置面板里的按钮共用 updatecheck.js 里的结果。
let refreshUpdateButton = () => {};   // 启动检查拿到结果后刷新左栏按钮
function initUpdateCheck() {
  const btn = $('update-check');
  if (!btn) return;
  let timer = 0;
  const renderLabel = () => {
    const f = foundUpdate();
    btn.classList.toggle('is-update', !!f);
    if (f) {
      btn.textContent = t('settings.updateNow', { v: f.latest });
      btn.title = t('settings.updateFound', { v: f.latest, cur: f.current });
    } else {
      btn.textContent = t('settings.checkUpdate');
      btn.title = t('settings.checkUpdate');
    }
  };
  const flash = (text, cls, ms) => {
    clearTimeout(timer);
    btn.classList.remove('is-update', 'is-ok', 'is-err');
    btn.textContent = text;
    btn.classList.add(cls);
    timer = setTimeout(() => {
      btn.classList.remove('is-ok', 'is-err');
      renderLabel();
    }, ms);
  };
  refreshUpdateButton = renderLabel;
  btn.addEventListener('click', async () => {
    const f = foundUpdate();
    if (f && f.url) {
      await promptAndOpenUpdate(f);
      return;
    }
    if (btn.disabled) return;
    btn.disabled = true;
    clearTimeout(timer);
    btn.classList.remove('is-update', 'is-ok', 'is-err');
    btn.textContent = t('settings.checkingUpdate');
    try {
      const res = await checkForUpdate();
      if (res.has_update) {
        renderLabel();
      } else {
        btn.title = t('settings.upToDate', { v: res.current });
        flash(t('settings.upToDateShort'), 'is-ok', 2500);
      }
    } catch (e) {
      const msg = e && e.code
        ? e.message
        : t('settings.updateFail', { msg: e.message });
      btn.title = msg;
      flash(t('settings.updateFailShort'), 'is-err', 3500);
      info({ title: t('settings.updateFailTitle'), message: msg });
    } finally {
      btn.disabled = false;
    }
  });
  renderLabel();
}
initUpdateCheck();

/** 启动时自动检查一次更新：发现新版本就弹窗提醒；已是最新 / 失败都静默，
 *  不打扰用户（只有用户手动点「检查更新」时才把失败原因弹出来）。 */
async function startupUpdateCheck() {
  let res;
  try {
    res = await checkForUpdate();
  } catch (_) {
    return;
  }
  refreshUpdateButton();
  if (!res.has_update) return;
  await promptAndOpenUpdate({
    latest: res.latest, current: res.current, url: res.url,
  });
}
$('fs-up').addEventListener('click', () => bumpSize(+1));
$('fs-down').addEventListener('click', () => bumpSize(-1));
$('mode-toggle').addEventListener('click', () => {
  if (liveMode) return;            // 书内对话强制滚动（本阶段）
  setMode(mode === 'page' ? 'scroll' : 'page');
});
$('page-prev').addEventListener('click', () => goPage(-1));
$('page-next').addEventListener('click', () => goPage(+1));
// 页边栏**常驻，没有开关**。
//
// 一度做过"临时 / 钉住"两态，后来想明白了：页边栏占的正是纸旁边的**留白**，
// 关掉它 = 把留白还给留白，什么都得不到，而且页面看着更空。
// **一个开关只有在"关掉之后有好处"时才成立** —— 这里没有，
// 所以不是改默认，是这个开关本身不该存在。
$('back-to-shelf').addEventListener('click', showShelf);
$('ai-rechapter').addEventListener('click', () => aiRechapter().catch(editFailed));

// 导入：先选「文件 / ZIP」还是「ChatGPT 分享链接」。
const importHooks = {
  onImported: async () => {
    await refreshLibrary();
    // 正在读书时导入：只更新数据，不把读者踢回书架。
    if (document.body.classList.contains('is-shelf')) {
      showShelf({ refresh: false });
    }
  },
  openBook: (id) => openBook(id),
};

async function importFromShareLink() {
  const url = await askText({
    title: t('import.shareTitle'),
    message: t('import.shareMsg'),
    placeholder: t('import.sharePlaceholder'),
    confirmLabel: t('import.shareConfirm'),
  });
  if (!url) return;
  await openImportShare(url, importHooks);
}

$('import-file-btn').addEventListener('click', (ev) => {
  const r = ev.currentTarget.getBoundingClientRect();
  showMenu(r.left, r.bottom + 4, [
    { label: t('import.menuFile'), onClick: () => $('import-file').click() },
    { label: t('import.menuShare'), onClick: () => void importFromShareLink() },
  ]);
});
// 文件导入：原生文件选择器 → importer.js 上传 + 进度 + 结果确认。
$('import-file').addEventListener('change', (ev) => {
  const input = ev.target;
  const file = input.files && input.files[0];
  input.value = '';                 // 允许再次选同一个文件（重复导入要能测）
  if (!file) return;
  openImport(file, importHooks);
});

// 书签导入：书签在**另一个标签页**里写库，当前页收不到通知。
// 回到本页时顺手刷一下书架，用户就不会觉得"点了没反应"。
$('bookmark-btn').addEventListener('click', () => openBookmarkDialog());
let lastFocusRefresh = 0;
window.addEventListener('focus', async () => {
  if (!document.body.classList.contains('is-shelf')) return;
  if (Date.now() - lastFocusRefresh < 3000) return;
  lastFocusRefresh = Date.now();
  try {
    await refreshLibrary();
    rerenderShelf();
  } catch (e) { /* 刷新失败不打断阅读 */ }
});

// 批注清单：书架态和阅读态共用一个入口（左栏底部）。
$('ann-catalog').addEventListener('click', () => {
  const groups = ((library && library.groups) || []).map((g) => ({
    id: g.id,
    title: g.title,
    // 清单页顶部的「单本书」下拉用它列出每本书。
    books: (g.books || []).map((b) => ({ id: b.id, title: b.title })),
  }));
  openAnnCatalog({
    currentBookId: currentBook || '',
    currentBookTitle: currentBook ? $('book-title').textContent : '',
    groups,
    onOpen: openAnnFromCatalog,
  });
});

$('new-group').addEventListener('click', async () => {
  const name = await askText({
    title: t('main.newGroupTitle'),
    message: t('main.newGroupMsg'),
    placeholder: t('main.groupNamePlaceholder'),
    value: '',
  });
  if (!name) return;
  try {
    await postEdit({ action: 'create_view_group', title: name });
    await refreshShelfAfterEdit();
  } catch (e) { editFailed(e); }
});

// 页边栏宽度：**自动**按"纸两边空白最小"分配，不提供手动拖拽。
// 翻页模式下纸会跟着重新缩放（fit）；滚动模式下纸宽固定，只需重算进度。
const railAuto = installRailWidth({
  onResize: () => {
    if (mode === 'page') fit();
    else onScroll();
  },
  getFit: () => lastFit,     // 自动宽度要知道纸按高度能有多大
});

// ── 搜索 ──────────────────────────────────────────────────────────
// 覆盖全书架，但**按书分组、当前书优先展开**。
// 不设"系列"那一层 —— 噪声用分组解决，不用新造一个要靠 AI 判断的层级。
let searchTimer = null;
//: 搜索请求序号。和 openBook 同理：输入框连续变化时，
//: 早发出的请求可能晚回来，不能让旧结果盖掉新结果。
let searchSeq = 0;
//: 搜索结果那一整块 DOM。点「对照」时它会被临时换下去，
//: 返回时原样装回来 —— **节点不销毁**，所以事件和折叠状态都还在。
let searchView = null;

$('search').addEventListener('input', (e) => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  searchTimer = setTimeout(() => runSearch(q), 260);
});

$('search').addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { e.target.value = ''; runSearch(''); }
});

// 搜索范围筛选（搜索框右边的按钮）：分组 → 书 → 章节 三级勾选树。
// 勾选变了就按当前关键词立刻重搜（没关键词时不用做事）。
searchScope = installSearchScope({
  button: $('search-scope-btn'),
  panel: $('search-scope'),
  getContext: () => ({
    bookId: currentBook || '',
    chapter: currentChapterIndex(),
  }),
  onChange: () => {
    const q = $('search').value.trim();
    if (q) runSearch(q);
  },
});

/** 搜索接口的 URL：scope 只在不是「全书架」时才带上。 */
function searchUrl(path, q) {
  let url = path + '?q=' + encodeURIComponent(q);
  const sc = searchScope.param();
  if (sc) url += '&scope=' + encodeURIComponent(sc);
  return url;
}

//: 当前搜索请求的 AbortController。改了搜索词就掐掉上一条流 ——
//: 否则旧请求还会继续解析会话、继续往页边栏里写。
let searchAbort = null;

async function runSearch(q) {
  // 搜索结果进**页边栏**（它宽，结果没那么挤），左栏目录不动
  const host = $('rail-body');
  const seq = ++searchSeq;
  searchQuery = q;
  searchView = null;          // 旧结果作废，别再被「返回」拉回来
  if (searchAbort) { searchAbort.abort(); searchAbort = null; }

  if (!q) { resetRail(host); return; }

  // 一个范围都没勾：不发请求，直接说明原因（比「没有找到」准确）。
  if (searchScope.isEmpty()) {
    host.replaceChildren(Object.assign(document.createElement('p'), {
      className: 'rail__empty',
      textContent: t('search.scopeEmpty'),
    }));
    return;
  }

  const ctrl = new AbortController();
  searchAbort = ctrl;
  const view = createSearchView(host);

  try {
    await streamSearch(q, seq, view, ctrl.signal);
  } catch (err) {
    if (seq !== searchSeq || err.name === 'AbortError') return;
    // 流接口不可用（旧版后端 / 反向代理抹掉了流）：退回一次性接口。
    // 已经收到结果时就别重来一遍 —— 增量显示比完整但慢的结果有用。
    if (view.groups.size) { view.fail(err.message); return; }
    try {
      const data = await (await fetch(searchUrl('/api/search', q),
        { signal: ctrl.signal })).json();
      if (seq !== searchSeq || searchQuery !== q) return;
      renderSearchResults(host, data);
    } catch (err2) {
      if (seq !== searchSeq || err2.name === 'AbortError') return;
      view.fail(err2.message);
    }
  } finally {
    if (searchAbort === ctrl) searchAbort = null;
  }
}

/** 搜索结果的骨架：一行状态 + 按书分组的列表。
 *
 *  和一次性版本的区别只有一个：**组和行是随事件长出来的**，不是一次性建好。
 *  组默认展开（用户要的是"搜出一条显示一条"），点标题仍可折叠。 */
function createSearchView(host) {
  const wrap = document.createElement('div');
  searchView = wrap;

  const summary = Object.assign(document.createElement('div'), {
    className: 'annlist__warn',
    textContent: t('main.searching'),
  });
  const list = document.createElement('div');
  const fuzzyBox = document.createElement('div');
  fuzzyBox.className = 'srch__fuzzy';
  fuzzyBox.hidden = true;
  const fuzzyHead = document.createElement('button');
  fuzzyHead.type = 'button';
  fuzzyHead.className = 'srch__fuzzy-head';
  const fuzzyList = document.createElement('div');
  fuzzyList.className = 'srch__fuzzy-list';
  fuzzyList.hidden = true;          // 拆词命中默认折叠在精确命中后面
  fuzzyBox.append(fuzzyHead, fuzzyList);
  wrap.append(summary, list, fuzzyBox);
  host.replaceChildren(wrap);

  const view = {
    wrap, summary, list, fuzzyBox, fuzzyHead, fuzzyList,
    groups: new Map(),
    fuzzyGroups: new Map(),
    seen: new Set(),          // 去重只用于"共 N 处"：同一命中可能属于两本书
    fuzzySeen: new Set(),
    n: 0,
    fuzzyN: 0,
    fuzzyOpen: false,
    groupIn(map, container, info) {
      const id = info.book_id || '';
      let g = map.get(id);
      if (g) return g;

      const sec = document.createElement('div');
      sec.className = 'srch__group';
      sec.dataset.book = id;

      const head = document.createElement('button');
      head.type = 'button';
      head.className = 'srch__book';

      const body = document.createElement('div');

      g = { info, sec, head, body, n: 0, open: true };
      head.addEventListener('click', () => {
        g.open = !g.open;
        body.hidden = !g.open;
        head.textContent = headLabel(g);
      });
      sec.append(head, body);
      container.append(sec);
      map.set(id, g);
      head.textContent = headLabel(g);
      return g;
    },
    summaryText() {
      if (!view.n && !view.fuzzyN) return t('main.searchNone');
      if (view.fuzzyN) {
        return t('main.searchSummaryFuzzy', {
          n: view.n + view.fuzzyN, m: view.fuzzyN,
        });
      }
      return t('main.searchSummary', { n: view.n });
    },
    fuzzyLabel() {
      return t('main.searchFuzzyHeader', {
        arrow: view.fuzzyOpen ? '▾' : '▸', n: view.fuzzyN,
      });
    },
    add(info, hit) {
      const key = `${hit.block_id || ''}|${hit.offset || 0}`;
      if (hit.fallback) {
        if (!view.fuzzySeen.has(key)) {
          view.fuzzySeen.add(key);
          view.fuzzyN += 1;
        }
        const g = view.groupIn(view.fuzzyGroups, view.fuzzyList, info);
        g.body.append(searchHitRow(g.info, hit));
        g.n += 1;
        g.head.textContent = headLabel(g);
        view.fuzzyBox.hidden = false;
        view.fuzzyHead.textContent = view.fuzzyLabel();
      } else {
        if (!view.seen.has(key)) { view.seen.add(key); view.n += 1; }
        const g = view.groupIn(view.groups, list, info);
        g.body.append(searchHitRow(g.info, hit));
        g.n += 1;
        g.head.textContent = headLabel(g);
      }
      view.summary.textContent = view.summaryText();
    },
    done(data) {
      // 最终顺序以服务端为准（命中多的书在前），和一次性接口一致。
      const order = new Map((data.groups || []).map((g, i) => [g.book_id, i]));
      const rank = (el) => (order.has(el.dataset.book)
        ? order.get(el.dataset.book) : 1e9);
      const sortInto = (container) => {
        container.replaceChildren(
          ...[...container.children].sort((a, b) => rank(a) - rank(b)));
      };
      sortInto(view.list);
      sortInto(view.fuzzyList);
      if (view.fuzzyN) {
        view.fuzzyBox.hidden = false;
        view.fuzzyHead.textContent = view.fuzzyLabel();
      }
      view.summary.textContent = view.summaryText();
    },
    fail(msg) {
      view.summary.textContent = t('main.searchFailed', { msg });
    },
  };
  fuzzyHead.addEventListener('click', () => {
    view.fuzzyOpen = !view.fuzzyOpen;
    fuzzyList.hidden = !view.fuzzyOpen;
    fuzzyHead.textContent = view.fuzzyLabel();
  });
  return view;
}

function headLabel(g) {
  return t('main.searchBookHeader', {
    arrow: g.open ? '▾' : '▸',
    title: g.info.book_title || t('main.untitled'),
    unplaced: g.info.unplaced ? t('main.unplacedSuffix') : '',
    n: g.n,
  });
}

/** 搜索结果里的一行：正文跳转 + 「对照」两个并列按钮。
 *
 *  不能用嵌套 button（HTML 不允许），所以行是 div。 */
function searchHitRow(info, hit) {
  const row = document.createElement('div');
  row.className = 'srch__item';

  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'srch__hit';
  b.title = t('main.jumpToHit');

  const ch = document.createElement('span');
  ch.className = 'srch__chapter';
  ch.textContent = hit.chapter_title || '';

  // before / match / after 分开走 inlineHtml：既渲染公式，又保住 <mark> 高亮。
  const inlineSpan = (text) => {
    const s = document.createElement('span');
    s.innerHTML = inlineHtml(text || '', { math: true });
    return s;
  };
  const mk = document.createElement('mark');
  mk.innerHTML = inlineHtml(hit.match || '', { math: true });

  b.append(ch);
  if (hit.before) b.append(inlineSpan(hit.before));
  b.append(mk);
  if (hit.after) b.append(inlineSpan(hit.after));
  b.addEventListener('click', () => locateHit(info.book_id, hit));

  const side = document.createElement('button');
  side.type = 'button';
  side.className = 'srch__side';
  side.textContent = t('main.compare');
  side.title = t('main.compareTitle');
  side.addEventListener('click', () => { void showCompare(info, hit); });

  row.append(b, side);
  return row;
}

/** 读 NDJSON 流：一行一个事件，收到就画。 */
async function streamSearch(q, seq, view, signal) {
  const res = await fetch(searchUrl('/api/search/stream', q),
                          { signal });
  if (!res.ok || !res.body) throw new Error('HTTP ' + res.status);

  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = '';

  const handle = (line) => {
    if (!line || seq !== searchSeq || searchQuery !== q) return;
    let ev;
    try { ev = JSON.parse(line); } catch { return; }
    if (ev.type === 'hit') view.add(ev, ev.hit);
    else if (ev.type === 'done') view.done(ev);
    else if (ev.type === 'error') view.fail(ev.error || '');
  };

  for (;;) {
    const { value, done } = await reader.read();
    if (seq !== searchSeq || searchQuery !== q) {
      try { await reader.cancel(); } catch { /* 已断开 */ }
      return;
    }
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let nl;
    while ((nl = buf.indexOf('\n')) >= 0) {
      handle(buf.slice(0, nl).trim());
      buf = buf.slice(nl + 1);
    }
  }
  buf += dec.decode();
  if (buf.trim()) handle(buf.trim());
}

/** 一次性结果的渲染（流接口不可用时的退路）。 */
function renderSearchResults(host, data) {
  const view = createSearchView(host);
  if (!data.total) {
    view.summary.textContent = t('main.searchNone');
    return;
  }
  for (const g of data.groups || []) {
    for (const hit of g.hits || []) view.add(g, hit);
  }
  view.done(data);
}

// ── 搜索结果的两种出口 ───────────────────────────────────────────────
//
// ① 跳过去：落到**命中那一句所在的块**，不是整条消息的开头。
//    后端给了段内字符偏移，这里再用 md.js 打在块上的 data-off 换算成块。
// ② 对照：不动当前阅读位置，把命中所在的整段渲染到右栏。
//    桌面有空间就并列 —— 搜索也应该遵守这条（见页边栏的设计原则）。

/** 找到单元里覆盖某个字符偏移的那个渲染块。 */
function blockAtOffset(u, offset) {
  let best = u._el;
  let bestOff = -1;
  for (const el of u._el.querySelectorAll('[data-off]')) {
    const off = Number(el.dataset.off) || 0;
    if (off <= offset && off > bestOff) {
      best = el;
      bestOff = off;
    }
  }
  return best;
}

/** 用 CSS Highlight API 高亮命中文字 —— **不改 DOM**。
 *
 * 改 DOM 包 <mark> 会拆分文本节点，可能影响标注锚点的内容匹配；
 * 这里只是临时高亮，没必要冒这个险。
 */
function clearMatchHighlight() {
  try {
    if (window.CSS && CSS.highlights) CSS.highlights.delete('srch-target');
  } catch { /* 老浏览器没有这个 API，忽略 */ }
}

function highlightMatch(root, needle) {
  clearMatchHighlight();
  if (!needle || !window.Highlight || !window.CSS || !CSS.highlights) return;

  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = walker.nextNode())) {
    const at = n.nodeValue.indexOf(needle);
    if (at < 0) continue;
    const r = document.createRange();
    r.setStart(n, at);
    r.setEnd(n, at + needle.length);
    CSS.highlights.set('srch-target', new Highlight(r));
    return;
  }
}

let flashTimer = null;
function flashTarget(el) {
  el.classList.add('is-search-target');
  clearTimeout(flashTimer);
  flashTimer = setTimeout(() => {
    el.classList.remove('is-search-target');
    clearMatchHighlight();
  }, 2600);
}

/** 搜索结果 → 跳到命中位置。
 *
 * ⚠ **用块 id 找，不用索引找**（阶段 3）。后端给的是源会话坐标里的
 * `source_unit_index`；拼接书把多场会话接在一起，那个索引会指向别处。
 * 块 id 是内容锚 —— 它在哪本书里、拼到第几个位置都不影响。
 */
async function locateHit(bookId, hit) {
  // 同一本书**不重新渲染**：重渲染会把页码、滚动位置、标注都对一遍，
  // 而读者只是想在这一章里挪一下视线。只有换书才 openBook。
  if (currentBook !== bookId || !payload) {
    if (!(await openBook(bookId))) return;
  }

  const raw = rawBlockId(hit.block_id || '');
  // DOM 里的块 id 带视图前缀（拼接书是 `<会话前8位>:`），锚点是无前缀的。
  const u = raw ? units.find((x) => rawBlockId(x.block_id || '') === raw) : null;
  if (!u || !u._el) {
    // 布局变过（章被删/被移走）或者搜索结果过期 —— 说清楚，别静默无事发生。
    info({
      title: t('main.hitNotFoundTitle'),
      message: t('main.hitNotFoundMsg'),
    });
    return;
  }

  const target = blockAtOffset(u, hit.offset || 0);

  if (mode === 'page') goToPageOf(target);
  else {
    target.scrollIntoView({ block: 'center' });
    updateProgress();
  }

  flashTarget(target);
  highlightMatch(target, hit.match);

  // 结果列表留在右栏，方便接着看下一条（openBook 换书时会被 resetRail 冲掉）
  restoreSearchRail();
}

/** 返回搜索结果（若还留着）。 */
function restoreSearchRail() {
  if (!searchView) return;
  const host = $('rail-body');
  if (host.firstElementChild !== searchView) host.replaceChildren(searchView);
}

// ── 对照阅读（命中摘录 → 按需展开整章上下文）───────────────────────
// 同一本书连续点「对照」不重复拉 /api/book。
let compareBook = null;      // { id, payload }
let compareSeq = 0;
let compareState = null;

function clearCompareHighlight() {
  try {
    if (window.CSS && CSS.highlights) CSS.highlights.delete('srch-compare');
  } catch { /* 老浏览器没有这个 API，忽略 */ }
}

/** 对照里要高亮的关键词：精确命中用搜索词本身；拆词命中用命中的词条。 */
function compareTerms(hit) {
  if (hit && hit.fallback && Array.isArray(hit.terms_matched)
      && hit.terms_matched.length) {
    return [...new Set(hit.terms_matched.map((x) => String(x)).filter(Boolean))];
  }
  const q = (searchQuery || '').trim();
  if (q) return [q];
  return hit && hit.match ? [hit.match] : [];
}

/** 在一个容器里把 terms 的所有出现位置都高亮（CSS Highlight API，不改 DOM）。 */
function highlightCompareTerms(root, terms) {
  clearCompareHighlight();
  if (!window.Highlight || !window.CSS || !CSS.highlights) return;
  const wanted = (terms || []).map((x) => String(x || '').toLowerCase())
    .filter(Boolean);
  if (!wanted.length) return;
  const ranges = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = walker.nextNode())) {
    const value = n.nodeValue || '';
    if (!value) continue;
    const parent = n.parentElement;
    if (parent && parent.closest('.katex-mathml')) continue;
    const lower = value.toLowerCase();
    const spans = [];
    for (const term of wanted) {
      let from = 0;
      while (from <= lower.length) {
        const at = lower.indexOf(term, from);
        if (at < 0) break;
        spans.push([at, at + term.length]);
        from = at + Math.max(1, term.length);
      }
    }
    spans.sort((a, b) => a[0] - b[0] || b[1] - a[1]);
    const merged = [];
    for (const r of spans) {
      const last = merged[merged.length - 1];
      if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]);
      else merged.push([r[0], r[1]]);
    }
    for (const [s, e] of merged) {
      const range = document.createRange();
      range.setStart(n, s);
      range.setEnd(n, e);
      ranges.push(range);
    }
  }
  if (ranges.length) {
    CSS.highlights.set('srch-compare', new Highlight(...ranges));
  }
}

async function loadCompareBook(bookId) {
  if (compareBook && compareBook.id === bookId) return compareBook.payload;
  const res = await fetch('/api/book/' + encodeURIComponent(bookId));
  const data = await res.json();
  if (!res.ok || (data && data.error)) {
    throw new Error(data && data.error ? apiError(data) : ('HTTP ' + res.status));
  }
  compareBook = { id: bookId, payload: data };
  return data;
}

/** 定位图标：一个圆圈加十字（准星），无文字。 */
function crosshairIcon() {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', '0 0 16 16');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.4');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('aria-hidden', 'true');
  const add = (tag, attrs) => {
    const el = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
    svg.append(el);
  };
  add('circle', { cx: '8', cy: '8', r: '4.2' });
  add('path', { d: 'M8 1.2v2.6M8 12.2v2.6M1.2 8h2.6M12.2 8h2.6' });
  return svg;
}

/** 搜索结果 → 在页边栏对照着看，**不离开当前阅读位置**。
 *
 *  初始只显示命中那一句（高亮所有关键词）；点「显示上下文」才拉整章、
 *  以可滚动形式排在页边栏并滚到命中处；「定位」把命中块持续标出。
 *  按钮都在标题栏里，正文只在标题栏下面滚动。 */
async function showCompare(group, hit) {
  const host = $('rail-body');
  const seq = ++compareSeq;
  clearMatchHighlight();
  clearCompareHighlight();

  const card = document.createElement('div');
  card.className = 'card srch__compare';

  const head = document.createElement('div');
  head.className = 'card__head srch__compare-head';
  const title = document.createElement('span');
  title.className = 'card__title';
  title.textContent = t('main.compareHeader', {
    title: group.book_title || '',
    unplaced: group.unplaced ? t('main.unplacedSuffix') : '',
    chapter: hit.chapter_title ? ` · ${hit.chapter_title}` : '',
  });

  const tools = document.createElement('div');
  tools.className = 'srch__compare-tools';

  const toggleBtn = document.createElement('button');
  toggleBtn.type = 'button';
  toggleBtn.className = 'btn srch__compare-btn';
  const lockBtn = document.createElement('button');
  lockBtn.type = 'button';
  lockBtn.className = 'btn srch__iconbtn srch__lock';
  lockBtn.replaceChildren(crosshairIcon());
  const jump = document.createElement('button');
  jump.type = 'button';
  jump.className = 'btn srch__compare-btn';
  jump.textContent = t('main.jumpToHit');
  jump.addEventListener('click', () => locateHit(group.book_id, hit));

  const back = document.createElement('button');
  back.type = 'button';
  back.className = 'srch__back';
  back.textContent = t('main.backToResults');
  back.addEventListener('click', () => {
    compareSeq += 1;
    compareState = null;
    clearMatchHighlight();
    clearCompareHighlight();
    restoreSearchRail();
  });
  tools.append(toggleBtn, lockBtn, jump, back);
  head.append(title, tools);

  const body = document.createElement('div');
  body.className = 'card__body';

  const content = document.createElement('div');
  content.className = 'srch__chapter-scroll';
  body.append(content);

  card.append(head, body);
  host.replaceChildren(card);

  const state = {
    group, hit, card, content, toggleBtn, lockBtn,
    terms: compareTerms(hit),
    payload: null,
    expanded: false,
    target: null,
    slice: null,
  };
  compareState = state;

  const updateButtons = () => {
    toggleBtn.textContent = state.expanded
      ? t('main.hideContext') : t('main.showContext');
    lockBtn.title = t('main.lockHitTitle');
    lockBtn.setAttribute('aria-label', t('main.lockHit'));
  };

  const renderExcerpt = () => {
    content.replaceChildren();
    state.target = null;
    const md = document.createElement('div');
    md.className = 'md srch__ctx';
    md.append(renderMarkdown(hit.excerpt
      || (hit.before || '') + (hit.match || '') + (hit.after || '')));
    content.append(md);
    highlightCompareTerms(content, state.terms);
  };

  const renderChapter = () => {
    const data = state.payload;
    const chapters = data.chapters || [];
    const ci = chapters.findIndex(
      (c) => Number(c.index) === Number(hit.chapter));
    const start = ci >= 0 ? Number(chapters[ci].start_index || 0) : 0;
    const end = (ci >= 0 && chapters[ci + 1])
      ? Number(chapters[ci + 1].start_index)
      : (data.units || []).length;
    const slice = (data.units || []).slice(start, end);
    if (!slice.length) { renderExcerpt(); return false; }
    content.replaceChildren();
    state.slice = slice;
    slice.forEach((u, j) => {
      appendUnit(content, u, start + j, { onCard: () => {} });
    });
    const raw = rawBlockId(hit.block_id || '');
    const u = slice.find((x) => rawBlockId(x.block_id || '') === raw);
    state.target = u ? blockAtOffset(u, hit.offset || 0) : null;
    highlightCompareTerms(content, state.terms);
    return true;
  };

  const scrollToTarget = () => {
    if (!state.target || !state.target.isConnected) return;
    requestAnimationFrame(() => {
      if (!state.target || !state.target.isConnected) return;
      state.target.scrollIntoView({ block: 'center' });
    });
  };

  const toggleContext = async () => {
    if (seq !== compareSeq || !card.isConnected) return;
    if (state.expanded) {
      state.expanded = false;
      renderExcerpt();
      updateButtons();
      return;
    }
    state.expanded = true;
    updateButtons();
    if (!state.payload) {
      content.replaceChildren();
      const loading = document.createElement('div');
      loading.className = 'annlist__warn';
      loading.textContent = t('main.compareLoading');
      content.append(loading);
      try {
        state.payload = await loadCompareBook(group.book_id);
      } catch (e) {
        state.expanded = false;
        if (seq === compareSeq && card.isConnected) {
          renderExcerpt();
          updateButtons();
          info({
            title: t('main.compareFailedTitle'),
            message: t('main.compareFailedMsg'),
          });
        }
        return;
      }
      if (seq !== compareSeq || !card.isConnected) return;
    }
    if (!renderChapter()) {
      state.expanded = false;
      updateButtons();
      return;
    }
    updateButtons();
    scrollToTarget();
  };

  // 「锁定位置」= 定位到关键词出现的位置（不是禁止滚动）：
  // 上下文还没展开就先展开，然后滚到命中块并闪一下；之后仍可自由滚动。
  const locateKeyword = async () => {
    if (seq !== compareSeq || !card.isConnected) return;
    if (!state.expanded) await toggleContext();
    if (seq !== compareSeq || !card.isConnected) return;
    scrollToTarget();
    if (state.target && state.target.isConnected) flashTarget(state.target);
  };

  toggleBtn.addEventListener('click', () => { void toggleContext(); });
  lockBtn.addEventListener('click', () => { void locateKeyword(); });

  renderExcerpt();
  updateButtons();
}

// 「思考」块是折叠的，只占一行；一展开可能几百行 —— 那一页立刻被撑爆，
// 而且后面所有页的切分点全错。所以要重算分页。
// （`toggle` 事件不冒泡，必须用捕获阶段。）
$('paper').addEventListener('toggle', (e) => {
  if (mode === 'page' && e.target.tagName === 'DETAILS') relayout();
}, true);

// 图片是**异步加载**的：渲染那一刻它还是 0 高，分页按 0 高切，等图片
// 解码完把内容顶开，页就溢出了。所以图片一加载完就重排一次。
// （`load` 事件不冒泡，用捕获阶段；连续多张图用定时器合并，别排 N 次。）
let imgTimer = null;
$('paper').addEventListener('load', (e) => {
  if (!e.target || e.target.tagName !== 'IMG') return;
  clearTimeout(imgTimer);
  imgTimer = setTimeout(() => {
    if (mode === 'page') relayout();
    else updateProgress();
  }, 60);
}, true);

// Mermaid 图也是**异步**长出来的（还要先按需加载 5MB 的渲染器）。
// 图和渲染前的高度不一样，翻页模式必须重新量一次，否则页边界会切错。
// 和图片一样用定时器合并连续到达的事件。
let richTimer = null;
$('paper').addEventListener('acb:rich', () => {
  clearTimeout(richTimer);
  richTimer = setTimeout(() => {
    if (mode === 'page') relayout();
    else updateProgress();
  }, 60);
});

/** 组件里的按钮动作。只做三件事，而且都能被用户看见：
 *  · issueNewTurn：把提示词**填进**输入框，不自动发送（不悄悄花钱）；
 *  · openUrl：只放行 http(s)，新标签打开；
 *  · copy：写剪贴板，失败有提示。 */
function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text);
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.append(ta);
  ta.select();
  try { document.execCommand('copy'); } finally { ta.remove(); }
  return Promise.resolve();
}

document.addEventListener('acb:genui-action', (ev) => {
  const d = ev.detail || {};
  if (d.kind === 'issueNewTurn') {
    const prompt = String(d.prompt || '').trim();
    if (!prompt) return;
    if (liveMode) {
      const input = $('composer-input');
      input.value = prompt;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.focus();
    } else {
      // 导入的书没有常驻输入框：用「问 AI」抽屉，保持停留在书里。
      prefillThread(prompt);
    }
    return;
  }
  if (d.kind === 'openUrl') {
    const url = String(d.url || '');
    if (/^https?:\/\//i.test(url)) {
      window.open(url, '_blank', 'noopener,noreferrer');
    }
    return;
  }
  if (d.kind === 'copy') {
    copyText(String(d.text || '')).then(() => {
      info({ title: t('genui.copiedTitle'), message: t('genui.copiedMsg') });
    }).catch(() => {
      info({ title: t('genui.copyFailedTitle'),
             message: t('genui.copyFailedMsg') });
    });
  }
});


$('scroller').addEventListener('scroll', onScroll, { passive: true });
window.addEventListener('resize', () => {
  if (mode === 'page') fit();
  else onScroll();
});

// 翻页的键盘操作：书应该能只用键盘读
window.addEventListener('keydown', (e) => {
  // 弹窗（设置 / 改名 / 确认）打开时，方向键不能穿透到背后的书页。
  if (document.querySelector('.dlg__overlay')) return;
  // 组件里的按钮 / 链接 / 输入框要能正常用键盘，不能被翻页键抢走。
  if (mode !== 'page' || e.target.matches(
      'input, textarea, select, button, a, [contenteditable="true"]')) return;
  if (e.key === 'ArrowRight' || e.key === 'PageDown' || e.key === ' ') {
    e.preventDefault();
    goPage(+1);
  } else if (e.key === 'ArrowLeft' || e.key === 'PageUp') {
    e.preventDefault();
    goPage(-1);
  }
});

// ── 书内对话：增量渲染 ─────────────────────────────────────────────
//
// 契约和整本渲染完全一样：每个单元一个 DOM 节点，测量点吃 `_charStart`。
// 区别只在「不重排前面」—— 用户正在读的那一段不能因为新来一句话就消失。
//
// ⚠ 客户端追加的 `data-block-id` 必须用**视图前缀**
//   （`<sid8>:<msgid>:0`），和后端 assemble() 拼出来的完全一致。
//   存盘时 marks.js 的 rawBlockId() 会剥掉前缀 —— 标注永远挂原始 id。

//: 人民币换算只在展示层做。后端只认美元（价目表是美元）。
const CNY_PER_USD = 7.2;

function clearLivePaint() {
  if (livePaintTimer) {
    clearTimeout(livePaintTimer);
    livePaintTimer = null;
  }
}

function nearBottom() {
  const sc = $('scroller');
  return sc.scrollHeight - sc.scrollTop - sc.clientHeight < 120;
}

function scrollToBottom() {
  const sc = $('scroller');
  sc.scrollTop = sc.scrollHeight;
}

function updateBookMeta() {
  if (!payload) return;
  const meta = payload.session || {};
  $('book-meta').textContent = t('book.meta', {
    source: meta.source,
    cwd: meta.cwd,
    date: (meta.started_at || '').slice(0, 16).replace('T', ' '),
    paras: payload.stats.prose,
    chars: fmtNumber(payload.total_chars),
  });
  $('toc-foot-text').textContent = t('book.chapterCount', { n: payload.chapters.length });
}

/** 某个单元的字变了 → 它的测量点整组换掉。数组位置不变，所以顺序仍是 DOM 顺序。 */
function replaceUnitPoints(u) {
  if (!u._el) return;
  const at = measurePoints.findIndex((p) => p.unit === u);
  if (at < 0) return;
  let n = 0;
  while (at + n < measurePoints.length && measurePoints[at + n].unit === u) n++;
  measurePoints.splice(at, n, ...pointsForUnit(u, u._el));
}

/** 把正在生长的回答重新渲染一次（节流后的真正重绘）。 */
function paintLiveAnswer() {
  if (!liveAnswer || !liveAnswer._mdEl) return;
  liveAnswer._mdEl.replaceChildren(renderMarkdown(liveAnswer.text));
  replaceUnitPoints(liveAnswer);
  // 字数、页眉、进度都在长 —— 跟着这一帧一起更新，别等回答结束才跳一下。
  updateBookMeta();
  updateProgress();
  if (followLive) scrollToBottom();
}

function scheduleLivePaint() {
  if (livePaintTimer) return;
  livePaintTimer = setTimeout(() => {
    livePaintTimer = null;
    paintLiveAnswer();
  }, 60);
}

function clearLiveError() {
  if (liveErrorEl) {
    liveErrorEl.remove();
    liveErrorEl = null;
  }
}

function showLiveError(message) {
  clearLiveError();
  const box = document.createElement('div');
  box.className = 'live-error';
  const text = document.createElement('span');
  text.textContent = message || t('main.liveFailed');
  const retry = document.createElement('button');
  retry.type = 'button';
  retry.textContent = t('main.retry');
  retry.addEventListener('click', () => {
    clearLiveError();
    live.retry();
  });
  box.append(text, retry);
  $('paper').append(box);
  liveErrorEl = box;
  liveErrorEl.scrollIntoView({ block: 'nearest' });
}

function cleanupLiveAnswer() {
  clearLivePaint();
  if (!liveAnswer) return;
  const gone = liveAnswer;
  liveAnswer = null;
  if (gone._el) gone._el.remove();
  payload.total_chars = Math.max(0, payload.total_chars - (gone.text || '').length);
  payload.stats.prose = Math.max(0, payload.stats.prose - 1);
  const at = units.indexOf(gone);
  if (at >= 0) units.splice(at, 1);
  measurePoints = measurePoints.filter((p) => p.unit !== gone);
  updateBookMeta();
}

function onLiveUserTurn(turn) {
  if (!payload || !liveMode) return;

  // 每轮人话开一章。start_index 以**前端当前的单元数**为准 ——
  // 它是这本书的坐标系，和后端返回的块序号在 live 书里本来就应该相等。
  const ch = turn.chapter;
  if (ch && ch.index === payload.chapters.length) {
    const c = { ...ch, index: payload.chapters.length, start_index: units.length };
    payload.chapters.push(c);
    $('paper').append(renderChapterStart(c));
    renderToc($('toc'), payload, { onJump: (x) => jumpToChapter(x.index) });
  }

  // 一条消息可能是「文字 + N 张图」。旧服务端只给 message，没有 blocks —
  // 那种情况下退回成一段文字，页面不会因为版本错位而空白。
  const blocks = (Array.isArray(turn.blocks) && turn.blocks.length)
    ? turn.blocks
    : [{
      block_id: turn.message.view_block_id,
      kind: 'text', role: 'human', placement: 'prose',
      text: turn.message.text || '',
    }];

  for (const b of blocks) {
    // 三种块：文字（prose）、图片（card/image）、文件（card/attachment）。
    const kind = b.kind === 'image' ? 'image'
      : (b.kind === 'file' ? 'file' : 'text');
    const isCard = kind !== 'text';
    const text = b.text || '';
    const u = {
      // 增量渲染的块 id 必须和整本重开时一致（带 sid8 前缀的 view id），
      // 否则这条消息上的批注在重开后会找不到锚点。
      block_id: b.view_block_id || b.block_id,
      kind,
      role: 'human',
      // 附件走 card 分支：reader.js 先判 placement==='prose'，
      // 标成 prose 会把图/文件当成空文字段落吃掉。
      placement: isCard ? 'card' : 'prose',
      card: kind === 'image' ? 'image' : (kind === 'file' ? 'attachment' : ''),
      text: isCard ? '' : text,
      image_url: b.image_url || '',
      image_mime: b.image_mime || '',
      image_page: b.image_page || 0,
      file_name: b.file_name || '',
      file_mime: b.file_mime || '',
      file_size: b.file_size || 0,
      file_url: b.file_url || '',
      file_text_id: b.file_text_id || '',
      file_chars: b.file_chars || 0,
      file_pages: b.file_pages || 0,
      file_note: b.file_note || '',
      file_truncated: Boolean(b.file_truncated),
      caption: b.caption || '',
      tool: '', input: {}, result: '', result_data: null,
      images: [], ts: '',
      chapter: Math.max(0, payload.chapters.length - 1),
    };
    u._charStart = payload.total_chars;
    if (isCard) {
      payload.stats.card = (payload.stats.card || 0) + 1;
    } else {
      payload.total_chars += text.length;
      payload.stats.prose += 1;
    }
    u._index = units.length;
    units.push(u);
    measurePoints.push(...appendUnit($('paper'), u, u._index, { onCard: openCard }));
  }

  clearLiveError();
  updateBookMeta();
  scrollToBottom();
  updateProgress();
}

function onLiveStart(ev) {
  if (!payload || !liveMode) return;
  // 「原本就在底部」要在插入空单元**之前**判断：插入会让 scrollHeight 变一点。
  followLive = nearBottom();

  const u = {
    block_id: ev.view_block_id,
    kind: 'text', role: 'assistant', placement: 'prose', card: '',
    text: '', tool: '', input: {}, result: '', result_data: null,
    images: [], ts: '',
    chapter: Math.max(0, payload.chapters.length - 1),
  };
  u._charStart = payload.total_chars;
  u._index = units.length;
  liveAnswer = u;
  units.push(u);
  payload.stats.prose += 1;
  measurePoints.push(...appendUnit($('paper'), u, u._index, { onCard: openCard }));

  document.body.classList.add('is-streaming');
  setReadOnly(true);            // 正文每 60ms 重绘一次，此刻不能划锚点
  if (followLive) scrollToBottom();
}

function onLiveDelta(ev) {
  if (!liveMode || !liveAnswer) return;
  const piece = ev.text || '';
  if (!piece) return;
  liveAnswer.text += piece;
  payload.total_chars += piece.length;
  scheduleLivePaint();
}

function onLiveDone(ev) {
  // 已经切走了（或者从来没开始）—— 旧响应不能改新书的界面。
  if (!liveMode || !liveAnswer) return;
  clearLivePaint();
  if (liveAnswer) {
    // done 里的全文是权威版本（引擎可能补了 reasoning 之类）。
    if (typeof ev.text === 'string' && ev.text !== liveAnswer.text) {
      payload.total_chars += ev.text.length - liveAnswer.text.length;
      liveAnswer.text = ev.text;
    }
    paintLiveAnswer();
  }

  document.body.classList.remove('is-streaming');
  setReadOnly(false);
  // 流式期间没有重画标注；现在正文终于稳定了，重建索引再重画一遍。
  refreshIndex($('paper'));
  clearLiveError();
  updateBookMeta();
  updateProgress();

  // 辅导模式：这一轮可能刚刚解析出第一份计划（或者模型没给计划）。
  // 重新拉一次是幂等的；普通对话的 sid 为空，reload 会直接返回。
  // 重新规划失败时，旧计划要原样保留，并在面板上给一句提示。
  const replanWarn = ev.plan_replan === 'failed'
    ? t('tutor.replanFailed') : '';
  void tutorPlan.reload({ warn: replanWarn });

  if (ev.cost_known) {
    const usd = Number(ev.cost) || 0;
    live.setStatus(t('main.turnCost', {
      usd: fmtUsd(usd), cny: fmtCny(usd * CNY_PER_USD),
    }) + (ev.model ? ` · ${ev.model}` : ''));
  } else {
    // 绝不显示 $0.00 —— 服务商没给 usage 就是不知道。
    live.setStatus(t('main.turnCostUnknown'));
  }

  // 这一轮已经完整结束。**必须清空 liveAnswer**：否则下一轮如果连
  // /message 都没发出去（409 / 断网），onError 会把上一轮的成品当成
  // 半截回答删掉。
  liveAnswer = null;
}

function onLiveError(err) {
  if (!liveMode) return;
  cleanupLiveAnswer();
  document.body.classList.remove('is-streaming');
  setReadOnly(false);
  updateProgress();
  showLiveError(err && err.message ? err.message : String(err));
  live.setStatus(t('main.liveFailedShort'));
}

function onLiveAbort() {
  if (!liveMode) return;
  cleanupLiveAnswer();
  document.body.classList.remove('is-streaming');
  setReadOnly(false);
  updateProgress();
  live.setStatus(t('main.stopped'));
}

const live = createLive({
  form: $('composer'),
  input: $('composer-input'),
  sendBtn: $('composer-send'),
  stopBtn: $('composer-stop'),
  statusEl: $('composer-status'),
  attachBtn: $('composer-attach'),
  fileInput: $('composer-file'),
  attachmentsEl: $('composer-attachments'),
  hintEl: $('composer-hint'),
  boxEl: $('composer-box'),
  modeEl: $('composer-mode'),
  onOpenBook: (bookId) => openBook(bookId),
  onUserTurn: onLiveUserTurn,
  onStart: onLiveStart,
  onDelta: onLiveDelta,
  onDone: onLiveDone,
  onError: onLiveError,
  onAbort: onLiveAbort,
  // 生成期间计划面板也要锁住勾选和「重新规划」，避免和模型写入打架。
  onBusyChange: (on) => tutorPlan.setBusy(on),
});

// 左栏顶部的学习计划面板。非辅导书调用 clear()，一直 hidden。
const tutorPlan = createTutorPlan({
  host: $('tutor-plan'),
  input: $('composer-input'),
  onReplan: (text) => live.send(text, { replan: true }),
});

// ── 导入书的 AsyncImage 手动补图 ───────────────────────────────────
// ChatGPT 的生成图在导出包里只有 query，没有字节；用户点占位框上的
// 「补图」，选一张本机图片，服务端存进 media 并记到 sidecar。
// 只有导入的单本书允许（复合书没有 imported 标记，先不开放）。
let fillInput = null;
let fillTarget = null;

function requestFillImage(detail) {
  if (!payload || !payload.imported) return false;
  if (!detail || !detail.blockId
      || !Number.isInteger(detail.occurrence)) return false;
  fillTarget = detail;
  if (!fillInput) {
    fillInput = document.createElement('input');
    fillInput.type = 'file';
    fillInput.accept = 'image/*';
    fillInput.hidden = true;
    document.body.append(fillInput);
    fillInput.addEventListener('change', () => {
      const file = fillInput.files && fillInput.files[0];
      fillInput.value = '';
      if (file) void fillImageFile(file);
    });
  }
  fillInput.click();
  return true;
}

async function fillImageFile(file) {
  const target = fillTarget;
  fillTarget = null;
  if (!target) return;
  try {
    const img = await live.prepareImageFile(file);
    if (img.preview) URL.revokeObjectURL(img.preview);
    const res = await fetch('/api/import/image', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        block_id: target.blockId,
        occurrence: target.occurrence,
        query: target.query,
        data: img.data,
        mime: img.mime,
      }),
    });
    let data = {};
    try { data = await res.json(); } catch (_) { /* 非 JSON */ }
    if (!res.ok || data.error) {
      throw new Error(apiError(data, 'import.fillImageFailed'));
    }
    const image = document.createElement('img');
    image.src = data.src;
    image.alt = target.query || '';
    image.title = t('import.replaceImageHint');
    image.loading = 'lazy';
    target.el.classList.remove('w-image--fillable');
    target.el.classList.add('w-image--replaceable');
    // 提示在 .w-image-wrap 里、图片框外面，换图不会把它删掉。
    target.el.replaceChildren(image);
  } catch (e) {
    info({
      title: t('import.fillImageFailed'),
      message: e && e.message ? e.message : String(e),
    });
  }
}

document.addEventListener('acb:fill-image', (e) => {
  // 只有真的能补图（导入书）时才吃掉事件：genui.js 用 cancelable 的
  // 同一个事件判断要不要接管右键，别的书仍然弹浏览器自己的菜单。
  if (e && e.detail && requestFillImage(e.detail)) e.preventDefault();
});

// GenUI 里的图片（AsyncImage / 搜图插图）：点一下进页边栏看原图，
// 和正文普通图片（reader.js 的 figure）同一个分工。
document.addEventListener('acb:open-image-card', (e) => {
  const d = e && e.detail;
  if (!d || !d.src) return;
  const blockId = String(d.blockId || '');
  const occ = (d.occurrence === '' || d.occurrence == null)
    ? '' : String(d.occurrence);
  const key = blockId
    ? `${blockId}:w${occ !== '' ? occ : ':' + String(d.src)}`
    : '';
  openCard({
    block_id: key, kind: 'image', card: 'image',
    image_url: String(d.src),
    tool: '', input: {}, result: '', result_data: null, images: [],
  }, d.el || null);
});

/** 书架上的「＋ 新对话」：铺一张空白页，等第一句话。
 *
 *  ``tutor`` 决定这张空白页是不是「辅导模式」——模式在会话创建时
 *  就固定，中途不切换，所以必须在这里定下来。
 */
function startNewChat(tutor = false) {
  tutor = Boolean(tutor);
  live.abort();
  live.reset();
  liveAnswer = null;
  clearLivePaint();
  clearLiveError();

  currentBook = null;
  localStorage.removeItem(KEY_BOOK);
  payload = null;
  units = [];
  measurePoints = [];
  pages = null;
  liveMode = true;
  followLive = true;

  document.body.classList.remove('is-shelf', 'is-imported', 'is-streaming');
  document.body.classList.add('is-live');
  $('mode-toggle').disabled = true;
  if (mode === 'page') setMode('scroll');
  else $('page-nav').hidden = true;

  $('shelf-tools').hidden = true;
  $('read-tools').hidden = true;
  $('composer').hidden = false;
  $('composer-status').textContent = '';
  $('back-to-shelf').hidden = false;
  $('book-title').textContent = t(tutor ? 'book.newTutorChat' : 'book.newChat');
  $('book-meta').textContent = t(tutor ? 'book.newTutorChatMeta' : 'book.newChatMeta');
  $('running-head').textContent = t(tutor ? 'book.newTutorChat' : 'book.newChat');
  $('toc').replaceChildren();
  $('toc-foot-text').textContent = '';
  $('plabel').textContent = '';
  $('pbar').style.width = '0';
  document.title = t(tutor ? 'book.newTutorChatDoc' : 'book.newChatDoc');

  annCache = [];
  annFilter = null;
  $('ann-list').hidden = true;
  $('ann-list').replaceChildren();

  // 新草稿还没有计划 —— 第一条回答给出计划后，onLiveDone 会重新拉一次。
  tutorPlan.clear();

  const hint = document.createElement('div');
  hint.className = 'live-draft';
  hint.textContent = t(tutor ? 'main.newTutorHint' : 'main.newChatHint');
  $('paper').replaceChildren(hint);
  resetRail($('rail-body'));

  live.startDraft({ tutor });
  $('composer-input').focus();
}

// “＋ 新对话”不是直接开普通对话，而是先问一句：普通对话，还是辅导模式？
// 模式在会话创建时固定，所以必须在新建这一刻选，不能等进去再切。
$('new-chat').addEventListener('click', (ev) => {
  const r = ev.currentTarget.getBoundingClientRect();
  showMenu(r.left, r.bottom + 4, [
    { label: t('shelf.newChatNormal'), onClick: () => startNewChat(false) },
    { label: t('shelf.newTutorChat'), onClick: () => startNewChat(true) },
  ]);
});

// ── 批注展开到页边栏 ────────────────────────────────────────────
// marks.js 只负责正文里的弹层；完整批注交给右栏。两边用自定义事件通信，
// 谁也不 import 谁 —— 和 rail 的图片缩放（acb:rail-shown）是同一个做法。
let annCardId = '';
document.addEventListener('acb:ann-open', (e) => {
  if (!e.detail) return;
  annCardId = e.detail.annId || '';
  openAnnotationCard(e.detail);
});
document.addEventListener('acb:ann-changed', (e) => {
  if (!annCardId) return;
  const d = e.detail || {};
  if (d.deleted || d.id !== annCardId) {
    closeAnnotationCard();
    annCardId = '';
    return;
  }
  // 编辑之后刷新卡片内容（不重新拍快照，返回仍然回到原来的页面）。
  const a = allMarks().find((x) => x.ann_id === annCardId);
  if (!a) { closeAnnotationCard(); annCardId = ''; return; }
  const k = KINDS.find((x) => x.key === a.color) || KINDS[0];
  openAnnotationCard({
    kindLabel: k.label,
    exact: (a.quote && (a.quote.display || a.quote.exact)) || '',
    body: a.body,
    annId: a.ann_id,
  });
});
// 用户自己按 × 关掉批注卡之后，别再因为「批注被编辑」把它弹回来。
document.addEventListener('acb:ann-card-closed', () => { annCardId = ''; });

installMarks($('paper'));
boot().then(() => { void startupUpdateCheck(); });
