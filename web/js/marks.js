/* 标注层 —— 划线、落锚、在内容变动之后把标注找回来。
 *
 * 锚点的实现和理由在 anchor.js。这一层负责：
 *   选中 → 弹四档 → 落锚 → 画高亮 → 存盘 → 左栏列出来
 *
 * 已定的设计：
 *   · **四档颜色固定**（便于筛选），但每档**都配一个小标记** ——
 *     不能只靠颜色区分（色弱、深色模式、黑白打印）
 *   · 标注锚在 `uuid:块序号.段序号` 上，**不是页码** —— 所以改字号、
 *     换滚动/翻页、让 AI 重新分章，标注一个都不会错位
 *   · 标注是**用户数据，永不自动重建**，单独存在 annotations.json
 */

import {
  captureQuote, resolve, normalizeAnchor, rawBlockId, anchorBlock,
} from './anchor.js?v=44';
import { openThread } from './thread.js?v=50';
import { info } from './editmenu.js?v=50';
import { inlineHtml } from './md.js?v=55';
import { t } from './i18n.js?v=5';
import { apiError } from './errors.js?v=1';

// 用 getter 取 label：模块加载时字典还没到（main.js 的顶层 await 在
// import 之后才跑），所以**不能**在顶层直接调 t() 建常量表。
// getter 每次访问都现查，调用处仍然写 `k.label`，一行都不用改。
//
// ⚠ 不能写成 `{...lazyLabel(k)}` —— 对象展开会**当场调用 getter** 取值，
// 又变回模块加载时的空字典了。
/** 四档。颜色固定四档便于筛选；名称以后可以让用户改，档数不动。 */
export const KINDS = [
  { key: 'important', get label() { return t('marks.kind.important'); }, mark: '★' },
  { key: 'todo', get label() { return t('marks.kind.todo'); }, mark: '☐' },
  { key: 'question', get label() { return t('marks.kind.question'); }, mark: '?' },
  { key: 'material', get label() { return t('marks.kind.material'); }, mark: '✂' },
];

const KIND_BY_KEY = new Map(KINDS.map((k) => [k.key, k]));

let paperEl = null;
let onChange = null;
let anns = [];                 // 当前这本书涉及的全部标注（含 _hidden）
let currentBook = '';          // 当前书的第一个源会话 id（兜底用）
let sourceIds = [];            // 当前书涉及的全部源会话 id
let legacyBooks = [];          // 旧复合书 id —— 老标注的 book 可能是它们
let bar = null;                // 四档工具条
let pop = null;                // 点已有高亮弹的小卡片

//: 原始块 id → DOM 单元。锚点一律用原始块 id 存，DOM 里却带
//: `<会话前8位>:` 前缀，所以每次渲染都要重建这张反查表。
let elByRaw = new Map();

// ── 保存状态（阶段 2 的数据安全闸门） ──────────────────────────────
//
// `loaded` 是 fail-closed 的开关：**只有成功读到过标注文件，才允许写**。
// 读失败时如果还拿内存里的空数组去 POST，就是把整个文件的标注删光 ——
// 比 2026-10-17 那次事故更隐蔽，因为界面上什么异常都看不到。
let loaded = false;
let lastVersion = '';          // /api/annotations 下发、POST 时回传的乐观锁
let dirty = false;
let saveTimer = null;
let saveChain = Promise.resolve();
let saveFailureNotified = false;

//: 每本书「打开时看到过哪些 ann_id」。409 重放时用它做三方合并：
//: 只有**本地确实删掉**的 id 才不复活；另一个标签页新加的会留下。
//: 没有这份基线，重放会把别人刚写的条目当成"这本书里没有"而删掉。
let baseIdsByBook = new Map();

//: 换书请求序号。openBook 自己也会丢弃过期响应，但标注加载是**第二个**
//: await —— 两本书的请求可能在这里交错，旧的那次回来时不能再改 `anns`，
//: 否则界面正文是新书、标注清单是旧书的。
let loadSeq = 0;

// ── 锚点 ──────────────────────────────────────────────────────────

/** 往上找最近的、带某属性的祖先。 */
function closestWith(node, attr) {
  let el = node.nodeType === 1 ? node : node.parentElement;
  while (el && el !== paperEl) {
    if (el.hasAttribute(attr)) return el;
    el = el.parentElement;
  }
  return null;
}

/**
 * 从 DOM 里的块 id 反推它属于哪个**源会话**。
 *
 * 拼接书的块 id 形如 `abcd1234:uuid:2`，前缀就是源会话 id 的前 8 位。
 * 没有前缀说明是单场会话的旧视图，直接返回唯一来源。
 */
function sourceOfBlock(blockId) {
  const m = /^([0-9a-f]{8}):/.exec(String(blockId || ''));
  if (m) {
    const hit = sourceIds.find((sid) => String(sid).slice(0, 8) === m[1]);
    if (hit) return hit;
  }
  return sourceIds.length === 1 ? sourceIds[0] : '';
}

/**
 * 一个块里**顶层**的 data-sub 元素。
 *
 * ⚠ `<details>` 里会递归渲染 Markdown，内层元素也带着自己的 data-sub（从 0
 *   重新数）。如果把它们也当成块级段落，`uuid:0.1` 会被内层的第 1 段
 *   **覆盖**掉 —— 标题“第10章 核心英文词汇库”明明还在，却怎么都对不上。
 *   这不是理论问题：2026-11-29 用户在《大学物理》里连续标了四次都不成功。
 *
 * 判断标准：从元素往上走到 unit，中间只要还有带 data-sub 的祖先，它就是
 * 嵌套的，不是独立段落。
 */
function topSubs(unit) {
  return [...unit.querySelectorAll('[data-sub]')].filter((s) => {
    let p = s.parentElement;
    while (p && p !== unit) {
      if (p.hasAttribute('data-sub')) return false;
      p = p.parentElement;
    }
    return true;
  });
}

/** 选区落在哪个**顶层** data-sub 里；嵌套时取最外层（details 整体）。 */
function outerSub(unit, node) {
  let el = node.nodeType === 1 ? node : node.parentElement;
  let found = null;
  while (el && el !== unit) {
    if (el.hasAttribute('data-sub')) found = el;
    el = el.parentElement;
  }
  return found;
}

/**
 * 造一个「锚点 → 该段纯文本」的表。
 *
 * 这是 resolve() 的输入：它要拿当前文档里每段的文字去跟标注存的
 * 内容引用比对。**每次重新渲染后都要重建** —— 因为文字可能变了。
 *
 * 索引的键**一律是原始块 id**（剥掉视图前缀）—— 标注存在源会话上，
 * 同一段内容在源会话视图和拼接书视图里必须是同一个锚点。
 */
export function buildIndex(root) {
  const index = new Map();
  elByRaw = new Map();
  for (const unit of root.querySelectorAll('[data-block-id]')) {
    const bid = rawBlockId(unit.dataset.blockId);
    elByRaw.set(bid, unit);
    const subs = topSubs(unit);
    if (subs.length) {
      for (const s of subs) index.set(`${bid}.${s.dataset.sub}`, s.textContent);
    } else {
      index.set(`${bid}.0`, unit.textContent);
    }
  }
  return index;
}

//: 流式回答期间关闸。只靠 CSS 挡不住工具条 —— selectionchange 照样会触发，
//: 而那个时候正文每 60ms 就被重绘一次，划出来的锚点下一帧就失效了。
let readOnly = false;

export function setReadOnly(on) {
  readOnly = Boolean(on);
  if (readOnly) hideBar();
}

/** 正文增量变化之后调用：重建索引 → 重新对锚并重画。 */
export function refreshIndex(root) {
  buildIndex(root);
  return repaint(root);
}

/** KaTeX 把每个公式渲染成两份：视觉版（`.katex-html`）和给读屏的
 *  MathML 版（`.katex-mathml`，里面还带原始 TeX）。两份都算进
 *  `textContent` —— 于是「选中一段带公式的文字」拿到的字符串是重复的
 *  碎片：MathML 文本 + 原始 TeX + 视觉文本。
 *
 *  2026-12-03 用户截图里左栏的 `P(X>32)={32237x2dx\displaystyle P…`
 *  就是这么来的。**给人看的文本必须跳过 MathML**，公式还原成 `$TeX$`，
 *  这样再喂给 inlineHtml 还能渲染回公式。 */
function katexTex(el) {
  const a = el.querySelector('annotation[encoding="application/x-tex"]');
  return (a && a.textContent) || '';
}

/** 把按 `textContent` 计的 `[start, start+len)` 换成「人看的文本」。
 *
 *  边界落在 KaTeX 内部时整体算一个公式 —— 宁可多带一个公式，也不要把
 *  `\frac{3}{2}` 切掉一半。偏移口径必须和 `wrapRange`/`captureQuote`
 *  一致（都是整棵 DOM 的 textContent 顺序），否则高亮会画错位置。 */
export function displaySlice(root, start, len) {
  const end = start + Math.max(0, len || 0);
  let out = '';
  let raw = 0;

  const walk = (node) => {
    if (node.nodeType === 3) {                    // TEXT_NODE
      const s = node.nodeValue || '';
      const a = Math.max(start, raw);
      const b = Math.min(end, raw + s.length);
      if (a < b) out += s.slice(a - raw, b - raw);
      raw += s.length;
      return;
    }
    if (node.nodeType !== 1) return;              // ELEMENT_NODE
    if (node.classList && node.classList.contains('katex')) {
      const total = (node.textContent || '').length;
      if (raw + total > start && raw < end) {
        const tex = katexTex(node);
        out += tex ? `$${tex}$` : (node.textContent || '');
      }
      raw += total;
      return;
    }
    for (const child of node.childNodes) walk(child);
  };

  walk(root);
  return out.trim();
}

/** 在一段**已经渲染好**的单元 DOM 里，按锚点取出给人看的摘录。
 *
 *  批注清单页没有打开书，但后端会把原始 Markdown 一起送来；用和阅读页
 *  相同的 renderMarkdown 渲染一个离屏单元，就能在这里补出老标注缺失的
 *  display，不必等用户逐本打开。 */
export function displayFromBlock(unit, anchor, offset, length) {
  const text = String(anchor || '');
  const dot = text.lastIndexOf('.');
  const sub = dot >= 0 ? text.slice(dot + 1) : '0';
  const el = topSubs(unit).find((s) => s.dataset.sub === sub) || unit;
  return displaySlice(el, offset, length);
}

/**
 * 把当前选区变成一个锚点。
 *
 * ⚠ 跨段选择（从一段拖到另一段）暂时不支持 —— 锚点是"段"级的，
 * 跨段就得拆成多条。先返回 null，别硬塞。
 */
export function locateSelection(root) {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
  const range = sel.getRangeAt(0);
  if (!root.contains(range.commonAncestorContainer)) return null;

  const unit = closestWith(range.startContainer, 'data-block-id');
  if (!unit) return null;

  const sub = outerSub(unit, range.startContainer);
  if (topSubs(unit).length && !sub) return null;    // 选在单元的空白处

  const el = sub || unit;
  // **锚点存原始块 id**：视图前缀只属于 DOM，不进用户数据。
  const bid = rawBlockId(unit.dataset.blockId);
  const anchor = `${bid}.${sub ? sub.dataset.sub : 0}`;
  // 归属要在剥前缀之前算 —— 前缀唯一标识源会话。
  const book = sourceOfBlock(unit.dataset.blockId);

  // 跨段选择（从一段拖到另一段）：**高亮做不了** —— 锚点是段级的，一段只能标一段。
  // 但"问 AI"和"复制"不需要高亮，所以这里不再拒绝，只把这件事标出来。
  //
  // 用 outerSub 而不是"最近的一个 data-sub"：<details> 内层的段落从 0 重新
  // 编号，拿内层编号当锚点会指到块开头的另一段，存下去就再也对不上。
  const cross = closestWith(range.endContainer, 'data-block-id') !== unit
             || outerSub(unit, range.endContainer) !== sub;

  const text = range.toString();
  if (!text.trim()) return null;

  // 段内偏移只在单段时有意义；跨段就退回"整块"，好让锚点仍然落得下去
  let start = 0;
  if (!cross) {
    const pre = document.createRange();
    pre.selectNodeContents(el);
    pre.setEnd(range.startContainer, range.startOffset);
    start = pre.toString().length;
  }
  const length = cross ? (el.textContent || '').length : text.length;

  // `text` 是给锚点匹配的原文（含 KaTeX 内部副本 —— 口径不能动，否则
  // 老标注全部对不上）；`display` 是给人看/发给 AI 的干净文本。
  const display = displaySlice(el, start, length) || text;

  return { anchor, book, el, start, length, text, display, cross,
           rect: range.getBoundingClientRect() };
}

// ── 画高亮 ────────────────────────────────────────────────────────

/** 把 [start, start+len) 这段文字包进 <mark>。可能会跨几个文本节点。 */
function wrapRange(root, start, len, className, annId, hasNote) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const jobs = [];
  let pos = 0;
  let node;
  while ((node = walker.nextNode())) {
    const s = pos;
    const e = pos + node.length;
    pos = e;
    const from = Math.max(start, s);
    const to = Math.min(start + len, e);
    if (from < to) jobs.push([node, from - s, to - s]);
  }

  for (const [tn, a, b] of jobs) {
    const r = document.createRange();
    r.setStart(tn, a);
    r.setEnd(tn, b);
    const m = document.createElement('mark');
    m.className = className;
    m.dataset.ann = annId;
    // 有批注的高亮带一个小记号 —— 不然"只标了色"和"还写了话"看起来一样，
    // 那批注就等于藏起来了。
    if (hasNote) m.dataset.note = '1';
    r.surroundContents(m);

  }
}

/** 清掉所有已画的高亮，让 DOM 回到干净状态。 */
function clearPainted(root) {
  for (const m of root.querySelectorAll('mark.hl')) {
    const parent = m.parentNode;
    if (!parent) continue;
    while (m.firstChild) parent.insertBefore(m.firstChild, m);
    parent.removeChild(m);
    parent.normalize();          // 把相邻文本节点合回去，免得越切越碎
  }
}

/**
 * 按当前 DOM 重新解析并画出全部标注。
 *
 * 每次渲染/加载后调一次。已画过的先清掉 —— 因为**每次的文字可能不一样**，
 * 得拿最新的文档重新对锚。
 */
export function repaint(root) {
  clearPainted(root);
  if (!anns.length) return { found: 0, ambiguous: 0, orphaned: 0 };

  const index = buildIndex(root);
  const stats = { found: 0, ambiguous: 0, orphaned: 0 };
  let repaired = false;

  for (const a of anns) {
    if (a._hidden) continue;          // 所属章节已被删除：保留数据，不画
    const r = resolve(a, index);
    a.state = r.state;
    if (r.state === 'found') {
      stats.found++;
      a.anchor = r.anchor;            // 位置失效过的话，记住新的
      a.offset = r.offset;
      const el = elementOf(root, r.anchor);
      // 内容被找回到另一段时，归属可能也跟着换了源会话。
      // 标注属于**内容**，book 只是它落盘时的分组 —— 要跟着内容走。
      if (r.moved && el) {
        const src = sourceOfBlock(el.dataset.blockId);
        if (src) a.book = src;
      }
      if (el) {
        // 老标注（本次修复之前存的）只有含 KaTeX 副本的 exact，没有给人看的
        // display。打开书时顺手补一份并落盘 —— 摘录/批注清单从此渲染公式，
        // 而不是一屏反斜杠。流式重绘期间不补：那时 DOM 只是半截。
        if (!a.demo && !readOnly && (!a.quote || !a.quote.display)) {
          const disp = displaySlice(el, r.offset, a.length);
          if (disp) {
            a.quote = a.quote || {};
            a.quote.display = disp;
            repaired = true;
          }
        }
        // 两种标记，样式不同：
        //   用户划线 = 四档底色 + 下划线
        //   问 AI 的对话 = 点线（点开能继续聊）
        const cls = a.kind === 'thread'
          ? 'hl hl--thread'
          : `hl hl--${a.color}`;
        wrapRange(el, r.offset, a.length, cls, a.ann_id,
                  !!(a.body && a.body.trim()));
      }
    } else if (r.state === 'ambiguous') {
      stats.ambiguous++;
    } else {
      stats.orphaned++;               // **不丢弃**，只是没画出来
    }
  }
  if (repaired && loaded) persist();  // 补好的 display 存回去，下次秒开
  return stats;
}

function elementOf(root, anchor) {
  const dot = anchor.lastIndexOf('.');
  const rawBid = rawBlockId(anchor.slice(0, dot));
  const sub = anchor.slice(dot + 1);
  // 锚点是原始块 id，DOM 里可能带前缀 —— 用 buildIndex 建好的反查表。
  const unit = elByRaw.get(rawBid)
    || root.querySelector(`[data-block-id="${CSS.escape(rawBid)}"]`)
    || root.querySelector(`[data-block-id="${CSS.escape(anchor.slice(0, dot))}"]`);
  if (!unit) return null;
  // 只认顶层段落：嵌套的 data-sub 编号会与块级段落重名（见 topSubs）。
  return topSubs(unit).find((s) => s.dataset.sub === sub) || unit;
}

// ── 工具条 / 小卡片 ───────────────────────────────────────────────

function ensureBar() {
  if (bar) return bar;
  bar = document.createElement('div');
  bar.className = 'markbar';
  bar.hidden = true;
  for (const k of KINDS) {
    const b = document.createElement('button');
    b.type = 'button';
    b.dataset.kind = k.key;
    b.innerHTML = `<i>${k.mark}</i><span>${k.label}</span>`;
    b.addEventListener('mousedown', (e) => e.preventDefault());   // 别让选区塌掉
    b.addEventListener('click', () => addFromSelection(k.key));
    bar.append(b);
  }

  // ── 常用的一行放完就收住：四档解决 90% 的场合。
  //    **其余收进 "⋯"** —— 一个浮条比选区还宽，就是在挡自己要标的东西。
  const sep = document.createElement('span');
  sep.className = 'markbar__sep';
  bar.append(sep);

  const copyBtn = document.createElement('button');
  copyBtn.type = 'button';
  copyBtn.className = 'markbar__extra';
  copyBtn.textContent = t('marks.copy');
  copyBtn.addEventListener('mousedown', (e) => e.preventDefault());
  copyBtn.addEventListener('click', () => {
    // 复制也走「给人看的文本」：公式带成 $TeX$，而不是 KaTeX 的
    // MathML 副本 + 视觉碎片。
    const loc = locateSelection(paperEl);
    const sel = (loc && loc.display) || String(window.getSelection());
    if (sel) navigator.clipboard.writeText(sel).catch(() => {});
    hideBar();
  });
  bar.append(copyBtn);

  // 「问 AI」放在**常用那一行**，不藏在 ⋯ 里 ——
  // 它是这个工具条里最有价值的一个动作，不该让人再点一次才找得到。
  const askBtn = document.createElement('button');
  askBtn.type = 'button';
  askBtn.className = 'markbar__ask';
  askBtn.textContent = t('marks.askAI');
  askBtn.title = t('marks.askAITitle');
  askBtn.addEventListener('mousedown', (e) => e.preventDefault());
  askBtn.addEventListener('click', askAIOpen);
  bar.append(askBtn);

  const more = document.createElement('button');
  more.type = 'button';
  more.className = 'markbar__more';
  more.textContent = '⋯';
  more.title = t('marks.moreTitle');
  more.addEventListener('mousedown', (e) => e.preventDefault());
  bar.append(more);

  // ── 平时收起的一行：只放不常用的
  const moreRow = document.createElement('div');
  moreRow.className = 'markbar__ai';
  moreRow.hidden = true;

  const web = document.createElement('button');
  web.type = 'button';
  web.textContent = t('marks.webSearch');
  web.addEventListener('mousedown', (e) => e.preventDefault());
  web.addEventListener('click', () => {
    const sel = String(window.getSelection()).trim();
    if (sel) {
      window.open('https://www.bing.com/search?q=' + encodeURIComponent(sel), '_blank', 'noopener');
    }
    hideBar();
  });
  moreRow.append(web);
  bar.append(moreRow);

  more.addEventListener('click', () => {
    moreRow.hidden = !moreRow.hidden;
    more.textContent = moreRow.hidden ? '⋯' : '−';
  });

  document.body.append(bar);
  return bar;
}

/** 让 AI 就选中的这段写一条批注。
 *
 * 每次调用都带约 2 万 token 的固定系统提示，再短的问题也要付这笔输入费 ——
 * 所以是**按一下花一次**，绝不做自动触发。
 * 四个角度各逼它产出不一样的东西；"点评"这种泛泛的问题只会得到套话。
 */
/**
 * 取选中处**所在这一章**的正文，作为 AI 的上下文。
 *
 * 为什么必须给：实测只给选中那一句时，AI 常常答不上来 ——
 * 因为答案往往就在下一段里。上下文是参考资料，不是答题边界：
 * 原文没解释的概念，提示词要求模型用通用知识直接讲。
 *
 * 只收正文性质的块：芯片、细线、折叠的思考都不算上下文。
 */
function chapterBounds(node) {
  const unit = (node.closest && node.closest('[data-block-id]')) || node;
  const kids = [...paperEl.children];
  const i = kids.indexOf(unit);
  if (i < 0) return null;
  let lo = i;
  while (lo > 0 && !kids[lo].classList.contains('chapter-start')) lo--;
  let hi = i;
  while (hi < kids.length - 1 && !kids[hi + 1].classList.contains('chapter-start')) hi++;
  return { kids, lo, hi };
}

function contextAround(node, limit = 8000) {
  const bounds = chapterBounds(node);
  if (!bounds) return '';
  const { kids, lo, hi } = bounds;

  const SKIP = new Set(['chip', 'folded', 'chapter-start', 'event']);
  const parts = [];
  let used = 0;

  for (let k = lo; k <= hi; k++) {
    const e = kids[k];
    if (e.tagName === 'DETAILS') continue;
    if ([...e.classList].some((c) => SKIP.has(c))) continue;
    // 用 displaySlice 而不是 textContent：公式还原成 $TeX$，不把
    // KaTeX 的 MathML 副本一起塞给模型。
    const part = displaySlice(e, 0, (e.textContent || '').length).trim();
    if (!part) continue;
    if (used + part.length > limit) break;
    used += part.length;
    parts.push(part);
  }
  return parts.join('\n');
}

/** 当前这一章里的图片（按出现顺序去重）。「参考本章图片」开关打开时
 *  随 /api/ai/ask 一起发给后端；后端只认 /media/ 与 /tutorial/ 本地图。 */
function chapterImages(node) {
  const bounds = chapterBounds(node);
  if (!bounds) return [];
  const { kids, lo, hi } = bounds;
  const SKIP = new Set(['chip', 'folded', 'chapter-start', 'event']);
  const out = [];
  const seen = new Set();
  for (let k = lo; k <= hi; k++) {
    const e = kids[k];
    if (e.tagName === 'DETAILS') continue;
    if ([...e.classList].some((c) => SKIP.has(c))) continue;
    for (const img of e.querySelectorAll('img')) {
      const src = img.getAttribute('src') || '';
      if (!/^\/(?:media|tutorial)\//.test(src) || seen.has(src)) continue;
      seen.add(src);
      out.push({ src, alt: img.getAttribute('alt') || '' });
    }
  }
  return out;
}

/** 打开一条已有对话（**必须重新算上下文**，否则重开之后就只剩一句能看）。 */
function openThreadFor(a) {
  const blockEl = elementOf(paperEl, a.anchor);
  const quote = (a.quote && (a.quote.display || a.quote.exact)) || '';
  openThread({
    anchor: a.anchor,
    offset: a.offset,
    length: a.length,
    quote,
    text: (blockEl && displaySlice(blockEl, a.offset, a.length)) || quote,
    context: contextAround(blockEl || paperEl),
    images: chapterImages(blockEl || paperEl),
    messages: a.messages || [],
    onSave: (messages) => {
      if (!canEdit()) return;
      a.messages = messages;
      persist();
      // 左栏「问 AI」清单要跟着变（问题预览、问答条数）
      if (onChange) onChange(anns);
    },
  });
}

/** 从左栏清单打开一条对话：按当前 DOM 重新算上下文，而不是用上次打开时的。
 *  这也是「同一个概念有两套入口」那条教训的落实 —— 重开对话的路径只有这一条。 */
export function openThreadOf(a) {
  if (!a || a.kind !== 'thread') return false;
  openThreadFor(a);
  return true;
}

function askAIOpen() {
  const loc = locateSelection(paperEl);
  if (!loc) return;
  hideBar();

  openThread({
    anchor: loc.anchor,
    offset: loc.start,
    length: loc.length,
    quote: loc.display,
    text: loc.display,
    context: contextAround(loc.el),
    images: chapterImages(loc.el),
    onSave: (messages) => upsertThread(loc, messages),
  });
}

/** 把一次对话存成一条 kind="thread" 的标注（挂在同一段上）。 */
function upsertThread(loc, messages) {
  if (!canEdit()) return;
  const text = loc.el.textContent || '';
  let a = anns.find((x) => x.kind === 'thread'
    && x.anchor === loc.anchor && x.offset === loc.start);

  if (!a) {
    const quote = captureQuote(text, loc.start,
      Math.min(loc.start + loc.length, text.length));
    quote.display = loc.display;
    a = {
      ann_id: newId(),
      // 归属跟着**锚点所在的内容**走，不跟当前书的视图 id 走。
      book: loc.book || currentBook,
      anchor: loc.anchor,
      offset: loc.start,
      length: loc.length,
      quote,
      color: '',
      kind: 'thread',
      body: '',
      messages: [],
      created_at: new Date().toISOString(),
      state: 'found',
    };
    anns.push(a);
  }

  a.messages = messages;
  repaint(paperEl);
  persist();
  if (onChange) onChange(anns);
}

// ── 右键菜单：改标记 / 问 AI / 删除 ──────────────────────────────
let menu = null;

function closeMenu() {
  if (menu) { menu.remove(); menu = null; }
}

function showMarkMenu(x, y, a) {
  closeMenu();
  menu = document.createElement('div');
  menu.className = 'markmenu';

  const el = elementOf(paperEl, a.anchor) || paperEl;

  // 四档：改标记。对话线程没有颜色，不显示这一行。
  // 教程示例也不显示 —— 改了会被下一次重绘还原，看起来像坏了。
  if (a.kind !== 'thread' && !a.demo) {
    const row = document.createElement('div');
    row.className = 'markmenu__row';
    for (const k of KINDS) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'markmenu__color' + (a.color === k.key ? ' is-on' : '');
      b.innerHTML = `<i>${k.mark}</i>${k.label}`;
      b.addEventListener('click', () => {
        if (!canEdit()) return;
        a.color = k.key;
        repaint(paperEl);
        persist();
        if (onChange) onChange(anns);
        closeMenu();
      });
      row.append(b);
    }
    menu.append(row);
  }

  if (a.demo) {
    const note = document.createElement('div');
    note.className = 'markmenu__row';
    note.style.color = 'var(--fg-faint)';
    note.style.fontSize = '11.5px';
    note.style.padding = '2px 6px';
    note.textContent = t('marks.demoNoteShort');
    menu.append(note);
  }

  const acts = document.createElement('div');
  acts.className = 'markmenu__row';

  const ask = document.createElement('button');
  ask.type = 'button';
  ask.className = 'markmenu__act';
  ask.textContent = t('marks.askAI');
  ask.addEventListener('click', () => {
    closeMenu();
    if (!canEdit()) return;
    // 已有对话就接着聊，没有就开一个新的（位置沿用这条标注）
    const th = anns.find((x) => x.kind === 'thread'
      && x.anchor === a.anchor && x.offset === a.offset);
    if (th) { openThreadFor(th); return; }
    openThread({
      anchor: a.anchor,
      offset: a.offset,
      length: a.length,
      quote: (a.quote && (a.quote.display || a.quote.exact)) || '',
      text: displaySlice(el, a.offset, a.length)
            || ((el.textContent || '').slice(a.offset, a.offset + a.length)),
      context: contextAround(el),
      images: chapterImages(el),
      onSave: (messages) => upsertThread(
        // book 沿用这条标注的归属 —— 它可能来自另一个源会话
        { anchor: a.anchor, start: a.offset, length: a.length, el, book: a.book },
        messages),
    });
  });

  acts.append(ask);
  if (!a.demo) {
    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'markmenu__act markmenu__act--danger';
    del.textContent = t('common.delete');
    del.addEventListener('click', () => {
      closeMenu();
      if (!canEdit()) return;
      // 连它上面挂的对话一起删 —— 否则对话会变成没有主人的孤儿
      anns = anns.filter((x) => !(x.anchor === a.anchor && x.offset === a.offset));
      repaint(paperEl);
      persist();
      if (onChange) onChange(anns);
    });
    acts.append(del);
  }
  menu.append(acts);

  document.body.append(menu);
  menu.style.left = Math.min(window.innerWidth - menu.offsetWidth - 8, x) + 'px';
  menu.style.top = Math.min(window.innerHeight - menu.offsetHeight - 8, y) + 'px';
}

function ensurePop() {
  if (pop) return pop;
  pop = document.createElement('div');
  pop.className = 'annpop';
  pop.hidden = true;
  // 只有按钮才拦 mousedown（防止选区塌掉）；输入框必须能正常聚焦
  pop.addEventListener('mousedown', (e) => {
    if (e.target.tagName !== 'TEXTAREA') e.preventDefault();
  });
  document.body.append(pop);
  return pop;
}

function hideBar() { if (bar) bar.hidden = true; }
function hidePop() { if (pop) pop.hidden = true; }

/**
 * fail-closed 的闸门：标注没加载成功时，禁止任何写入。
 *
 * 这不是"小心一点"的问题，而是**空数组 = 删除全部**的问题：
 * 后端按书整批替换，内存里的 `anns` 一旦是空的，POST 上去就会把
 * 那本书的标注全删掉。所以读失败必须同时关掉写入口。
 */
function canEdit() {
  if (loaded) return true;
  info({
    title: t('marks.notLoadedTitle'),
    message: t('marks.notLoadedMsg'),
  });
  return false;
}

/**
 * 把四档工具条摆在选区**下方**。
 *
 * 为什么不放上方：Edge 的 mini menu（搜索/复制/翻译/朗读）出现在**选区右上方**，
 * 我们的工具条放上面会跟它撞在一起。下方是相对安全的区域。
 * 下方放不下时（选区贴着屏幕下沿）才翻到上方 —— 那时候只能二选一。
 */
function showBar(loc) {
  const b = ensureBar();
  const rect = loc.rect;
  b.hidden = false;

  // 跨段选择：四档灰掉（一段只能标一段），但复制 / 问 AI 照常可用
  for (const btn of b.querySelectorAll('[data-kind]')) btn.disabled = !!loc.cross;

  const w = b.offsetWidth;
  const h = b.offsetHeight;
  const below = rect.bottom + 8;
  const fitsBelow = below + h <= window.innerHeight - 8;

  b.style.left = Math.max(8, Math.min(window.innerWidth - w - 8,
    rect.left + rect.width / 2 - w / 2)) + 'px';
  b.style.top = (fitsBelow ? below : Math.max(8, rect.top - h - 8)) + 'px';
}

// ── 增删 ──────────────────────────────────────────────────────────

function addFromSelection(color) {
  const loc = locateSelection(paperEl);
  hideBar();
  // 跨段选择没法高亮 —— 锚点是段级的，一段只能标一段
  if (!loc || loc.cross) return;
  if (!canEdit()) return;

  const quote = captureQuote(loc.el.textContent || '',
                             loc.start, loc.start + loc.length);
  quote.display = loc.display;
  anns.push({
    ann_id: newId(),
    // 归属跟着锚点所在内容走（拼接书里可能是任意一个来源会话）
    book: loc.book || currentBook,
    anchor: loc.anchor,
    offset: loc.start,
    length: loc.length,
    quote,
    color,
    kind: 'highlight',
    body: '',
    created_at: new Date().toISOString(),
    state: 'found',
  });

  window.getSelection().removeAllRanges();
  repaint(paperEl);
  persist();
  if (onChange) onChange(anns);
}

function removeAnn(id) {
  // 教程示例是现场注入的只读数据，删了刷新又会回来 —— 直接说清楚。
  const demo = anns.find((a) => a.ann_id === id && a.demo);
  if (demo) {
    info({
      title: t('marks.demoTitle'),
      message: t('marks.demoMsgRemove'),
    });
    return;
  }
  if (!canEdit()) return;
  anns = anns.filter((a) => a.ann_id !== id);
  hidePop();
  repaint(paperEl);
  persist();
  if (onChange) onChange(anns);
  // 页边栏如果正展开着这一条，删掉后就退回上一张卡片。
  document.dispatchEvent(new CustomEvent('acb:ann-changed', {
    detail: { id, deleted: true } }));
}

function newId() {
  return 'a' + Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
}

/** 拉一次全量标注。失败返回 null —— 调用方必须据此 fail-closed。 */
async function fetchAnnotations() {
  try {
    const res = await fetch('/api/annotations');
    if (!res.ok) return null;
    const data = await res.json();
    if (!Array.isArray(data.annotations)) return null;
    return { annotations: data.annotations, version: data.version || '' };
  } catch (_) {
    return null;
  }
}

function notifyLoadFailed() {
  info({
    title: t('marks.loadFailedTitle'),
    message: t('marks.loadFailedMsg'),
  });
}

function failSave(msg) {
  loaded = false;                    // 结果不确定时，绝不再写第二次
  console.error('[annotations] save failed: ' + msg);
  if (saveFailureNotified) return;
  saveFailureNotified = true;
  info({
    title: t('marks.saveFailedTitle'),
    message: t('marks.saveFailedMsg', { msg }),
  });
}

/**
 * 存盘。**按 book 分组**提交 —— `book` 是**源会话 id**，不是当前书的视图 id。
 *
 * 一次拼接书里可能同时改到多个来源会话的标注（例如这本书跨两场会话），
 * 于是要分别 POST。每组提交的都是「loadFor 载入的那本书的完整集合」，
 * 包含 `_hidden` 条目 —— 前后端契约的不变量：
 *
 *     loadFor 加载到的集合 == persist 提交的集合
 *
 * 后端据此做「按书整批替换」而不会把没提交的条目当成删除。
 *
 * 连续划线用 debounce 合并，再用一条 Promise 链**串行**发送：
 * 并发 POST 会各自基于旧版本合并，后写的覆盖先写的。版本号（409）
 * 是第二道保险，不是替代品。
 */
function persist() {
  if (!loaded) return;               // fail-closed：读失败时一个字都不写
  dirty = true;
  if (saveTimer) clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    saveTimer = null;
    saveChain = saveChain.then(saveNow).catch(() => { /* failSave 已提示 */ });
  }, 250);
}

async function saveNow() {
  if (!loaded || !dirty) return;
  dirty = false;

  const groups = new Map();
  for (const a of anns) {
    // 教程示例是现场注入的，不属于用户数据。连 POST 都不发 ——
    // 后端虽然也会按前缀过滤，但前后端都不该互相依赖对方的保险丝。
    if (a.demo) continue;
    const book = a.book || sourceOfBlock(a.anchor);
    if (!book) continue;             // 没有归属的标注不猜，宁可先不存
    if (!groups.has(book)) groups.set(book, []);
    groups.get(book).push(a);
  }

  for (const [book, items] of groups) {
    await saveBook(book, items);
    if (!loaded) return;
  }

  // 保存期间又改过 → 再来一轮（单飞队列，不会并发）。
  if (dirty) await saveNow();
}

/**
 * 409 之后的三方合并（只合并**同一本书**）。
 *
 * 为什么不能只换一个新版本号就重放：本次 `items` 是「打开这本书时看到的
 * 集合 + 本地改动」。另一个标签页在这期间新加了一条，重放会认为"本书
 * 没有它"而把它删掉 —— 乐观锁只挡住了静默覆盖，没挡住这次**有意的整批
 * 替换**。
 *
 * 三方合并的规则：
 *   · 基线里有、本地 items 里没有 → 用户在本标签页删的 → 不复活；
 *   · 基线里没有、fresh 里有       → 别的标签页新加的   → 保留；
 *   · 本地 items 里的（新增/编辑） → 以本地为准。
 *
 * 代价：如果另一个标签页删了某条，本标签页没删，它会保留（"删除输给
 * 未改动"）。对用户数据来说，宁可多留一条，也不要少一条。
 */
function mergeConflict(book, items, fresh) {
  const base = baseIdsByBook.get(book) || new Set();
  const local = new Map(items.map((a) => [a.ann_id, a]));
  const deletedHere = new Set([...base].filter((id) => !local.has(id)));

  const merged = new Map();
  for (const a of fresh) {
    if (a && a.ann_id && !deletedHere.has(a.ann_id)) merged.set(a.ann_id, a);
  }
  for (const [id, a] of local) merged.set(id, a);
  return [...merged.values()];
}

/** 存一本书的标注。版本不匹配时重拉版本、三方合并再重放一次。 */
async function saveBook(book, items) {
  for (let attempt = 0; attempt < 2; attempt++) {
    let res;
    try {
      res = await fetch('/api/annotations', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          book,
          annotations: items,
          base_version: lastVersion,
        }),
      });
    } catch (e) {
      failSave(t('marks.networkError', { msg: e && e.message ? e.message : e }));
      throw e;
    }

    if (res.status === 409) {
      // 另一个窗口/标签页刚写过。重拉 → 合并 → 用新版本号重放。
      const fresh = await fetchAnnotations();
      if (!fresh) {
        failSave(t('marks.reloadFailed'));
        throw new Error('reload failed');
      }
      // 教程示例是现场注入的，不进用户文件，合并时排除。
      const freshBook = fresh.annotations.filter((a) => a
        && a.book === book
        && !String(a.ann_id || '').startsWith('tut-demo-'));
      items = mergeConflict(book, items, freshBook);
      lastVersion = fresh.version;
      continue;
    }

    let data = {};
    try { data = await res.json(); } catch (_) { /* 非 JSON */ }
    if (!res.ok) {
      const msg = apiError(data, 'err.marks.save');
      failSave(msg);
      throw new Error(msg);
    }
    if (data.version) lastVersion = data.version;
    // 服务端现在正好是这份集合 —— 它就是下一次冲突的基线。
    baseIdsByBook.set(book, new Set(items.map((a) => a.ann_id)));
    return;
  }

  failSave(t('marks.versionConflict'));
  throw new Error('annotation version conflict');
}

/**
 * 点已有高亮：弹一个小卡片 —— 档位、原文、**写批注的框**、删除。
 *
 * 批注挂在**高亮**上，不是独立存在的。理由：批注要锚在某个地方才不飘，
 * 而高亮的锚点（位置 + 内容双 selector）已经做好了、也已经验证过能跨改版找回来。
 * 所以顺序是「先有高亮，才有批注」，两者共用同一套锚。
 */
/** 按标注 id 找当前的 <mark>。
 *
 * ⚠ repaint() 会把高亮拆掉重画，**旧元素引用立刻失效**（不在文档里，
 * getBoundingClientRect 返回全 0，弹层会飞到左上角）。所以每次定位前要重新找。
 */
function markOf(annId) {
  return paperEl && paperEl.querySelector(`mark.hl[data-ann="${CSS.escape(annId)}"]`);
}

/** 把弹层摆在高亮下方（下方放不下就翻上去）。 */
function placePop(p, m) {
  p.hidden = false;
  const r = m.getBoundingClientRect();
  p.style.left = Math.max(8, Math.min(window.innerWidth - p.offsetWidth - 8,
    r.left + r.width / 2 - p.offsetWidth / 2)) + 'px';
  p.style.top = Math.min(window.innerHeight - p.offsetHeight - 8, r.bottom + 8) + 'px';
}

function onPaperClick(e) {
  const m = e.target.closest && e.target.closest('mark.hl');
  if (!m) { hidePop(); return; }
  // ⚠ 这里是 let 不是 const —— 下面"优先给你的批注"会重新赋值。
  // 用 const 的话赋值会抛 TypeError，而事件处理函数里的异常是**静默的**，
  // 表现就是"点了完全没反应"。
  let a = anns.find((x) => x.ann_id === m.dataset.ann);
  if (!a) return;

  // 左键优先给你的批注：同一处可能既有你的高亮、又有对话线程。
  // 点开对话是**右键**的事（见 contextmenu），左键只该显示"我在这里写了什么"。
  if (a.kind === 'thread') {
    const owner = anns.find((x) => x.kind !== 'thread'
      && x.anchor === a.anchor && x.offset === a.offset);
    if (owner) { a = owner; } else {
      openThreadFor(a);
      return;
    }
  }

  const k = KIND_BY_KEY.get(a.color) || KINDS[0];

  // **「已批注」和「正在批注」是两种状态，样式必须不一样。**
  // 已经写完的还摆着一个输入框，会让人以为还没保存、还得再点一次。
  if (a.body && a.body.trim()) showReadPop(m, a, k);
  else showEditPop(m, a, k);
}

/** 已批注：只读卡片 —— 档位、原文、你写的话，另给「编辑」。 */
function showReadPop(m, a, k) {
  const p = ensurePop();
  p.replaceChildren();
  p.classList.add('is-read');

  const head = document.createElement('div');
  head.className = 'annpop__head';
  head.innerHTML = `<i>${k.mark}</i> ${k.label}`;

  // 小卡片**不放原文摘录**：原文就在高亮旁边，再抄一遍只会把卡片撑高，
  // 而且会把真正想看的批注挤到下面。摘录放到展开后的页边栏里（那里离
  // 正文远了，才需要它来做定位）。
  const body = document.createElement('div');
  const raw = String(a.body || '');
  // 「长」按行数或字数判断：三行以上、或者一百多字，卡片就太高了。
  const long = raw.split('\n').length > 4 || raw.length > 120;
  body.className = 'annpop__mybody' + (long ? ' annpop__mybody--clamp' : '');
  // 批注正文里也可能写公式；仍然先转义再解释行内语法。
  body.innerHTML = inlineHtml(raw, { math: true });

  if (a.demo) {
    // 教程示例：正文和写法都摆出来，但不给编辑/删除入口。
    // 它每次打开都在，改了也存不下来 —— 给入口只会让人白改一遍。
    const hint = document.createElement('div');
    hint.className = 'annpop__body';
    hint.style.color = 'var(--fg-faint)';
    hint.textContent = t('marks.demoNoteLong');
    p.append(head, body, hint);
    placePop(p, m);
    return;
  }

  const actions = document.createElement('div');
  actions.className = 'annpop__actions';

  if (long) {
    const expand = document.createElement('button');
    expand.type = 'button';
    expand.className = 'annpop__edit';
    expand.textContent = t('marks.expand');
    expand.addEventListener('click', () => {
      // 完整内容交给页边栏 —— 弹层贴在正文上，再长就没地方长了。
      document.dispatchEvent(new CustomEvent('acb:ann-open', {
        detail: {
          kindLabel: k.label,
          exact: a.quote.display || a.quote.exact || '',
          body: a.body,
          annId: a.ann_id,
        },
      }));
      hidePop();
    });
    actions.append(expand);
  }

  const edit = document.createElement('button');
  edit.type = 'button';
  edit.className = 'annpop__edit';
  edit.textContent = t('marks.edit');
  edit.addEventListener('click', () => showEditPop(m, a, k));

  const del = document.createElement('button');
  del.type = 'button';
  del.className = 'annpop__del';
  del.textContent = t('common.delete');
  del.addEventListener('click', () => removeAnn(a.ann_id));

  actions.append(edit, del);
  p.append(head, body, actions);
  placePop(p, m);
}

/** 正在批注（新建或编辑）：有输入框。 */
function showEditPop(m, a, k) {
  if (a.demo) { showReadPop(m, a, k); return; }   // 示例永远只读
  const p = ensurePop();
  p.replaceChildren();
  p.classList.remove('is-read');

  const head = document.createElement('div');
  head.className = 'annpop__head';
  head.innerHTML = `<i>${k.mark}</i> ${k.label}`;

  const excerpt = document.createElement('div');
  excerpt.className = 'annpop__body';
  // 摘录走 inlineHtml：display 里的公式是 `$TeX$`，能渲染回原样。
  excerpt.innerHTML = inlineHtml(a.quote.display || a.quote.exact || '',
                                 { math: true });

  const ta = document.createElement('textarea');
  ta.className = 'annpop__note';
  ta.rows = 3;
  ta.placeholder = t('marks.notePlaceholder');
  ta.value = a.body || '';

  const actions = document.createElement('div');
  actions.className = 'annpop__actions';

  const save = document.createElement('button');
  save.type = 'button';
  save.className = 'annpop__save';
  save.textContent = t('common.save');
  save.addEventListener('click', () => {
    if (!canEdit()) return;
    a.body = ta.value.trim();
    repaint(paperEl);        // 角标要跟着变（有批注的高亮多一个小记号）
    persist();
    if (onChange) onChange(anns);
    // 页边栏可能正展开着这条批注：让它刷新成新内容。
    document.dispatchEvent(new CustomEvent('acb:ann-changed', {
      detail: { id: a.ann_id } }));
    // repaint 之后旧的 m 已经不在文档里了 —— 必须重新找，否则弹层会飞到左上角
    const fresh = markOf(a.ann_id);
    if (a.body && fresh) showReadPop(fresh, a, k);   // 存完立刻切成只读态
    else hidePop();
  });

  const del = document.createElement('button');
  del.type = 'button';
  del.className = 'annpop__del';
  del.textContent = t('common.delete');
  del.addEventListener('click', () => removeAnn(a.ann_id));

  actions.append(save, del);
  p.append(head, excerpt, ta, actions);
  placePop(p, m);
  requestAnimationFrame(() => ta.focus());
}

// ── 对外接口 ──────────────────────────────────────────────────────

/**
 * 换书时调：拉这本书涉及的全部标注、画出来。
 *
 * @param {HTMLElement} root 正文容器
 * @param {string|string[]} sourcesIn 这本书的**源会话 id**（可多场）
 * @param {(anns:Array)=>void} cb 标注变化时的回调（左栏列表用）
 * @param {string[]} hiddenBlocks 后端告知的「已被删章」块 id（可能带视图前缀）
 * @param {string[]} legacyIn 旧复合书 id（老标注的 book 可能是它们）
 *
 * 三条关键规则（阶段 2）：
 *
 * ① **加载单位是源会话，不是书**。书是视图，随时会被重新归置；
 *    标注属于内容。同一个源会话出现在两本书里，看到的是同一份标注。
 * ② **可见性用渲染后的 DOM 判断**。块不在 `elByRaw` 里 = 本书看不见它
 *    （区间没覆盖、章被删、hidden_range）。打 `_hidden` 但**不丢弃** —
 *    丢弃会被下一次 persist 当成删除，重演 2026-10-17 事故。
 * ③ **读失败就 fail-closed**：`loaded=false`，禁止一切写入，
 *    绝不用空数组去 POST。
 */
export async function loadFor(root, sourcesIn, cb, hiddenBlocks = [],
                             legacyIn = []) {
  const seq = ++loadSeq;
  paperEl = root;
  onChange = cb;
  sourceIds = (Array.isArray(sourcesIn) ? sourcesIn : [sourcesIn])
    .filter(Boolean).map(String);
  legacyBooks = (Array.isArray(legacyIn) ? legacyIn : [legacyIn])
    .filter(Boolean).map(String);
  currentBook = sourceIds[0] || '';
  clearPainted(root);

  // 在加载新书前先关闸：这期间任何点击都不该写盘。
  loaded = false;
  dirty = false;
  saveFailureNotified = false;
  baseIdsByBook = new Map();
  if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }

  // 被用户删掉的章节里的块。挂在这些块上的标注**不绘制、不进列表** ——
  // 内容已经不在书里了，再把它们列成"对不上原文"只会让人以为删除没生效。
  // 但必须留在 `anns` 里（打 `_hidden`），否则保存时会被永久删掉。
  const hidden = new Set((hiddenBlocks || []).map(rawBlockId));
  const allowed = new Set([...sourceIds, ...legacyBooks]);

  const data = await fetchAnnotations();
  // 这期间已经切到别的书了：本次结果作废，**绝不改 anns / 重绘**。
  if (seq !== loadSeq) return null;
  if (!data) {
    anns = [];
    lastVersion = '';
    const stats = repaint(root);
    if (cb) cb(anns, stats);
    notifyLoadFailed();
    return stats;
  }

  lastVersion = data.version;
  buildIndex(root);                 // 填 elByRaw，下面判断可见性要用

  const picked = [];
  for (const a of data.annotations) {
    if (!a || typeof a !== 'object') continue;

    // 老数据兜底：锚点可能带视图前缀（复合书时代存进去的），统一归一化。
    const originalBlock = anchorBlock(a.anchor);
    a.anchor = normalizeAnchor(a.anchor);
    const raw = anchorBlock(a.anchor);

    if (!a.book) {
      // 没有归属的旧标注：**只有块在本书里可见时才加载**。
      // 按块 id 前缀反推源会话，在内存里补上 book —— 一次性迁移，
      // 绝不静默归到"当前这本书"（那会把别的内容的标注搬错家）。
      if (!elByRaw.has(raw)) continue;
      const src = sourceOfBlock(originalBlock);
      if (!src) continue;
      a.book = src;
    } else if (!allowed.has(a.book)) {
      continue;
    }

    // 可见性以 DOM 为准：覆盖"区间没包含这个块"和"章被删除"两种情况。
    a._hidden = !elByRaw.has(raw) || hidden.has(raw);
    picked.push(a);
  }

  anns = picked;
  // 记下这次的基线：409 重放时靠它区分「本地删除」和「别的窗口新增」。
  // `_hidden` 也必须记 —— 它们虽然不在列表里，但保存时会原样提交。
  for (const a of anns) {
    if (a.demo) continue;
    if (!baseIdsByBook.has(a.book)) baseIdsByBook.set(a.book, new Set());
    baseIdsByBook.get(a.book).add(a.ann_id);
  }
  loaded = true;                    // ← 只有到这里才开闸
  const stats = repaint(root);
  if (cb) cb(anns, stats);
  return stats;
}

export function all() { return anns; }

/** 装事件监听。整个应用只装一次。 */
export function install(root) {
  paperEl = root;

  // 页边栏的「编辑 / 删除」通过事件回到这里。
  // 编辑只有一套实现（这个模块里的输入框），页边栏不重复写一份 ——
  // 两份表单同步是最容易出错的地方。
  document.addEventListener('acb:ann-edit', (e) => {
    const a = anns.find((x) => x.ann_id === (e.detail && e.detail.id));
    const m = a && markOf(a.ann_id);
    if (!a || !m) return;
    showEditPop(m, a, KIND_BY_KEY.get(a.color) || KINDS[0]);
  });
  document.addEventListener('acb:ann-delete', (e) => {
    const id = e.detail && e.detail.id;
    if (id) removeAnn(id);
  });

  document.addEventListener('selectionchange', () => {
    // 流式输出中：正文还在变，此刻划的锚点下一帧就对不上了。
    if (readOnly) { hideBar(); return; }
    // 在批注框里打字也会产生选区 —— 那不是"要标一段"，别弹工具条
    if (document.activeElement && document.activeElement.tagName === 'TEXTAREA') {
      hideBar();
      return;
    }
    // 用 rAF 等一下，让选区在 mouseup 之后稳定下来
    requestAnimationFrame(() => {
      const loc = locateSelection(root);
      if (loc) showBar(loc);
      else hideBar();
    });
  });

  root.addEventListener('click', (e) => {
    closeMenu();
    onPaperClick(e);
  });

  // 右键：改标记 / 问 AI / 删除
  root.addEventListener('contextmenu', (e) => {
    const m = e.target.closest && e.target.closest('mark.hl');
    if (!m) return;                       // 没点在标记上，交给浏览器自己的右键菜单
    let a = anns.find((x) => x.ann_id === m.dataset.ann);
    if (!a) return;
    // 同一处既有高亮又有对话时，右键优先操作**你的标注** ——
    // 否则弹出来的菜单没有四档（线程没有颜色），看着像坏了。
    if (a.kind === 'thread') {
      const owner = anns.find((x) => x.kind !== 'thread'
        && x.anchor === a.anchor && x.offset === a.offset);
      if (owner) a = owner;
    }
    e.preventDefault();
    showMarkMenu(e.clientX, e.clientY, a);
  });

  document.addEventListener('mousedown', (e) => {
    if (menu && !menu.contains(e.target)) closeMenu();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') { hideBar(); hidePop(); }
  });
}
