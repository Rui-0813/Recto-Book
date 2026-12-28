/* 页边栏 —— 装那些「正文里放不下、但你应该能看到」的东西。
 *
 * 为什么放右边：桌面右侧本来就有大量余白，而**纸宽是固定的**。
 * 页边栏可以叠很多层卡片，完全不影响正文排版。而且它可以**钉住常开**。
 *
 * 卡片的内容优先用 `result_data`（Claude Code 的 toolUseResult 结构化版本），
 * 而不是压平后的文本：
 *   Edit  → structuredPatch 是**现成的行级 diff**，不必自己写 LCS
 *   Bash  → stdout / stderr 是分开的
 *   Read  → 带行号
 * 三个开源同类工具都只用了压平文本，所以它们只能红绿并排两坨 —— 这里是个空档。
 */

import { renderMarkdown, inlineHtml } from './md.js?v=54';
import { openZoom } from './zoom.js?v=3';
import { t } from './i18n.js?v=5';

const esc = (s) => s.replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

const MD_FILE = /\.(md|markdown)$/i;

//: 页边栏里最多展示多少字抽取文本。整份可能几十万字，卡片不是阅读器 ——
//: 想读全文就打开原文件。
const TEXT_PREVIEW = 4000;

function fmtNum(n) {
  try {
    return Number(n || 0).toLocaleString();
  } catch (_) {
    return String(n || 0);
  }
}

function fmtSize(bytes) {
  const b = Number(bytes) || 0;
  if (b >= 1024 * 1024) return (b / 1024 / 1024).toFixed(1) + ' MB';
  return Math.max(1, Math.round(b / 1024)) + ' KB';
}

/** 抽取文字的 URL：和原件同一个目录，只换文件名。 */
function fileTextUrl(unit) {
  if (!unit.file_text_id || !unit.file_url) return '';
  const base = String(unit.file_url).replace(/[^/]*$/, '');
  return base + encodeURIComponent(unit.file_text_id);
}

/* ── 页边栏卡片列表 ────────────────────────────────────────────────
 * 页边栏不是「一次只看一张」：读者可能先点一张图，翻两页再点一张。
 * 所以这里维护一份**有序列表**，每张卡右上角带删除键。
 *
 * 用 block_id 当 key 去重：同一处内容再点一次只滚回已有卡片，
 * 不重复加 —— 否则点两下就能把栏塞满一模一样的图。
 *
 * 搜索结果会直接替换容器的子节点（main.js 的 runSearch）。所以每次
 * 动手前都先确认「列表还在不在」：首子节点对不上就当作换场，清空重来。
 */

/** 卡片条目：{ key, node, chip, onRemove }。 */
let entries = [];

/** 这份列表挂在哪个容器上。 */
let listHost = null;

/** 批注卡在列表里的固定 key（block_id 的格式不会撞上它）。 */
const ANN_KEY = 'annotation';

/** 没有 block_id 的单元也要各自独立，别互相去重。 */
let freshKey = 0;

function emptyNote() {
  return Object.assign(document.createElement('p'), {
    className: 'rail__empty',
    textContent: t('rail.empty'),
  });
}

/** 列表还完整地显示在 host 里吗？ */
function listIntact(host) {
  return Boolean(entries.length)
    && listHost === host
    && host.firstElementChild === entries[0].node;
}

/** 卡片没了一起消失时，正文里对应的「已收进页边栏」高亮也要去掉。 */
function clearHighlights() {
  for (const e of entries) {
    if (e.chip && e.chip.isConnected) e.chip.classList.remove('is-open');
  }
}

/** 把容器接管给列表。被搜索换过内容就清空重来。 */
function takeOver(host) {
  if (listIntact(host)) return;
  clearHighlights();
  entries = [];
  listHost = host;
  host.replaceChildren();
}

function removeEntry(entry) {
  const i = entries.indexOf(entry);
  if (i < 0) return;
  entries.splice(i, 1);

  const host = entry.node.parentNode;
  entry.node.remove();
  if (entry.chip && entry.chip.isConnected) entry.chip.classList.remove('is-open');
  if (entry.onRemove) entry.onRemove();

  if (!entries.length && host) {
    listHost = null;
    host.replaceChildren(emptyNote());
  }
}

function addEntry(host, { key, node, chip = null, onRemove = null }) {
  takeOver(host);
  const entry = { key, node, chip, onRemove };
  host.append(node);
  entries.push(entry);
  if (chip) chip.classList.add('is-open');
  node.scrollIntoView({ block: 'nearest' });
  return entry;
}

/** 卡片头上的删除键。 */
function removeButton(onClick) {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'card__del';
  b.textContent = '×';
  b.title = t('rail.remove');
  b.setAttribute('aria-label', t('rail.remove'));
  b.addEventListener('click', onClick);
  return b;
}

export function resetRail(body) {
  clearHighlights();
  entries = [];
  listHost = null;
  body.replaceChildren(emptyNote());
}

function label(text) {
  const l = document.createElement('div');
  l.className = 'card__label';
  l.textContent = text;
  return l;
}

function note(text) {
  const n = document.createElement('div');
  n.className = 'card__note';
  n.textContent = text;
  return n;
}

/** 页边栏里的图片：给**原尺寸**（宽度不超栏宽），和正文里的缩略图分工。
 *  页边栏宽度仍然有限，所以点一下再进全屏 —— 看截图里的字得靠那一层。 */
function imageEl(url, alt = null) {
  if (!alt) alt = t('rail.image');
  const img = document.createElement('img');
  img.className = 'card__img';
  img.src = url;
  img.alt = alt;
  img.loading = 'lazy';
  img.tabIndex = 0;
  img.setAttribute('role', 'button');
  img.title = t('rail.zoomHint');
  img.setAttribute('aria-label', t('rail.zoomAria', { alt }));

  const open = () => openZoom(url, alt, img);
  img.addEventListener('click', open);
  img.addEventListener('keydown', (e) => {
    // 和原生 button 对齐：Enter / 空格都能触发
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      open();
    }
  });
  return img;
}

/** 一小块内容。asMd=true 时按 Markdown 排，否则按代码原样显示。 */
function block(body, { dim = false, labelText = '', asMd = false, wrap = false } = {}) {
  const frag = document.createDocumentFragment();
  if (labelText) frag.append(label(labelText));

  if (asMd) {
    const box = document.createElement('div');
    box.className = 'card__md' + (dim ? ' card__md--dim' : '');
    box.append(renderMarkdown(body));
    frag.append(box);
  } else {
    const pre = document.createElement('pre');
    // 代码/输出用横向滚动（换行会破坏缩进）；路径这种一句话的用换行
    pre.className = 'code' + (dim ? ' code--dim' : '') + (wrap ? ' code--wrap' : '');
    pre.textContent = body;
    frag.append(pre);
  }
  return frag;
}

/**
 * 把 structuredPatch 画成真正的行级 diff。
 *
 * 减号开头的行是删掉的，加号是新增的，空格是上下文 —— 这是标准统一 diff 的
 * 前缀约定，Claude Code 已经算好了，我们只负责画。
 */
function diffBlock(hunks) {
  let add = 0;
  let del = 0;
  for (const h of hunks) {
    for (const line of (h.lines || [])) {
      if (line[0] === '+') add++;
      else if (line[0] === '-') del++;
    }
  }

  const box = document.createElement('div');
  box.className = 'diff';

  const stat = document.createElement('div');
  stat.className = 'diff__stat';
  stat.innerHTML = `<span class="diff__add">+${add}</span> <span class="diff__del">−${del}</span>`;
  box.append(stat);

  for (const h of hunks) {
    const hunk = document.createElement('div');
    hunk.className = 'diff__hunk';

    const head = document.createElement('div');
    head.className = 'diff__head';
    head.textContent = `@@ -${h.oldStart},${h.oldLines} +${h.newStart},${h.newLines} @@`;
    hunk.append(head);

    for (const line of (h.lines || [])) {
      const mark = line ? line[0] : ' ';
      const rest = line ? line.slice(1) : '';
      const d = document.createElement('div');
      d.className = 'diff__line '
        + (mark === '+' ? 'is-add' : mark === '-' ? 'is-del' : 'is-ctx');

      // 只做**行内**格式：`**粗**`、`` `代码` `` 会渲染出来，
      // 但绝不产生块级结构 —— 标题/列表/表格会改变行高，
      // 而 diff 是一张「一行对一行」的网格，网格一歪就没法对照了。
      d.innerHTML = '<span class="diff__mark">' + esc(mark) + '</span>' + inlineHtml(rest);
      hunk.append(d);
    }

    if (h._clipped) {
      const c = document.createElement('div');
      c.className = 'diff__head';
      c.textContent = t('rail.clipped', { n: h._clipped });
      hunk.append(c);
    }

    box.append(hunk);
  }
  return box;
}

export function openCard(unit, chipEl) {
  const body = document.getElementById('rail-body');
  if (!body) return;

  const key = (unit && unit.block_id)
    ? String(unit.block_id)
    : `unit-${++freshKey}`;

  // 这一处已经在列表里：滚回去，不重复加。
  if (listIntact(body)) {
    const hit = entries.find((e) => e.key === key);
    if (hit) {
      if (chipEl) {
        hit.chip = chipEl;
        chipEl.classList.add('is-open');
      }
      hit.node.scrollIntoView({ block: 'nearest' });
      return;
    }
  }

  const inp = unit.input || {};
  const rd = unit.result_data || {};
  const filePath = inp.file_path || rd.filePath || '';
  const asMd = MD_FILE.test(filePath);

  const card = document.createElement('div');
  card.className = 'card';

  // 删除键要引用 entry，所以先声明 —— 卡片建好之后才拿得到它。
  let entry = null;
  const del = removeButton(() => {
    if (entry) removeEntry(entry);
  });

  const head = document.createElement('div');
  head.className = 'card__head';
  const title = document.createElement('span');
  title.className = 'card__title';
  title.textContent = unit.card === 'attachment'
    ? (unit.file_name || t('rail.attachment'))
    : ((unit.tool || t('rail.card'))
       + (filePath ? ' · ' + String(filePath).split(/[\\/]/).pop() : ''));
  const anchor = document.createElement('span');
  anchor.textContent = String(unit.block_id || '').split(':')[0].slice(0, 8);

  // 右端：锚点 + 删除键。包一层，否则 space-between 会把它们
  // 和标题撑成三段，标题一长就散架。
  const right = document.createElement('div');
  right.className = 'card__head-right';
  right.append(anchor, del);
  head.append(title, right);

  const inner = document.createElement('div');
  inner.className = 'card__body';

  if (unit.card === 'command') {
    inner.append(block(inp.command || '', { labelText: t('rail.command') }));

    const out = rd.stdout != null ? rd.stdout : (unit.result || '');
    inner.append(block(out || t('rail.noOutput'), { labelText: t('rail.stdout'), dim: true }));

    if (rd.stderr) inner.append(block(rd.stderr, { labelText: t('rail.stderr'), dim: true }));
    if (rd.interrupted) inner.append(note(t('rail.interrupted')));

  } else if (unit.card === 'file') {
    inner.append(block(filePath || t('rail.unknownPath'),
      { labelText: t('rail.file'), dim: true, wrap: true }));

    const patch = rd.structuredPatch;
    const isCreate = rd.type === 'create';

    if (!isCreate && Array.isArray(patch) && patch.length) {
      // ← 现成的行级 diff
      inner.append(label(t('rail.hunks', { n: patch.length })));
      inner.append(diffBlock(patch));
    } else if (inp.content != null) {
      inner.append(block(inp.content, { labelText: t('rail.written'), asMd }));
    } else if (inp.old_string != null) {
      inner.append(block(inp.old_string, { labelText: t('rail.oldContent'), dim: true, asMd }));
      inner.append(block(inp.new_string || '', { labelText: t('rail.newContent'), asMd }));
    }

    if (rd.userModified) inner.append(note(t('rail.userModified')));
    if (rd.replaceAll) inner.append(note(t('rail.replaceAll')));
    if (unit.result && !Array.isArray(patch)) {
      inner.append(block(unit.result, { labelText: t('rail.result'), dim: true, wrap: true }));
    }

  } else if (unit.card === 'web') {
    inner.append(block(inp.query || inp.url || '', { labelText: t('rail.query') }));
    if (Array.isArray(rd.results) && rd.results.length) {
      inner.append(block(rd.results.map((r) => `· ${r.title || ''}\n  ${r.url || ''}`).join('\n'),
        { labelText: t('rail.resultsCount', { n: rd.results.length }), dim: true }));
    } else {
      inner.append(block(unit.result || t('rail.none'), { labelText: t('rail.result'), dim: true }));
    }

  } else if (unit.card === 'read') {
    const f = rd.file || {};
    inner.append(block(
      t('rail.readRange', {
        path: f.filePath || inp.file_path || '',
        start: f.startLine ?? '?',
        count: f.numLines ?? '?',
        total: f.totalLines ?? '?',
      }),
      { labelText: t('rail.readRangeLabel'), dim: true, wrap: true }));

  } else if (unit.card === 'attachment') {
    // 文件附件：元信息 + 打开原件 + 抽取文字预览。
    const meta = [];
    if (unit.file_pages) meta.push(t('rail.filePages', { n: fmtNum(unit.file_pages) }));
    if (unit.file_chars) meta.push(t('rail.fileChars', { n: fmtNum(unit.file_chars) }));
    if (unit.file_size) meta.push(t('rail.fileSize', { size: fmtSize(unit.file_size) }));
    inner.append(block(meta.join(' · ') || t('rail.attachment'),
      { labelText: t('rail.fileInfo'), dim: true, wrap: true }));

    if (unit.file_note === 'scanned') inner.append(note(t('rail.fileScanned')));
    if (unit.file_note === 'math') inner.append(note(t('rail.fileMath')));
    if (unit.file_truncated) inner.append(note(t('rail.fileTruncated')));

    if (unit.file_url) {
      // 服务端对非图片一律发 Content-Disposition: attachment，
      // 所以点这个链接是「下载/用默认程序打开」，不会在浏览器里执行。
      const link = document.createElement('a');
      link.className = 'card__link';
      link.href = unit.file_url;
      link.textContent = t('rail.openOriginal');
      inner.append(link);
    }

    const textBox = document.createElement('div');
    inner.append(textBox);
    loadFileText(unit, textBox);

  } else if (unit.card === 'image') {
    if (unit.image_url) {
      inner.append(imageEl(unit.image_url, t('rail.imageInConversation')));
      inner.append(note(t('rail.imageAnchorNote')));
    } else {
      // 旧缓存 / 原始记录里没有图片数据时仍然保留位置，不假装有图
      inner.append(block(t('rail.noImageData'),
        { labelText: t('rail.image'), dim: true }));
    }

  } else {
    inner.append(block(JSON.stringify(inp, null, 2), { labelText: t('rail.inputs') }));
    if (unit.result) inner.append(block(unit.result, { labelText: t('rail.result'), dim: true }));
  }

  // 工具返回里内嵌的图片（例如 Read 一个图片文件）—— 所有卡片类型都显示。
  const imgs = Array.isArray(unit.images) ? unit.images : [];
  for (const im of imgs) {
    if (im && im.url) inner.append(imageEl(im.url, t('rail.imageInToolResult')));
  }

  card.append(head, inner);
  entry = addEntry(body, { key, node: card, chip: chipEl });
}

/** 按需取附件抽取出来的文字。整份可能很大，所以只取前 TEXT_PREVIEW 字。 */
async function loadFileText(unit, box) {
  const url = fileTextUrl(unit);
  if (!url) return;
  box.append(note(t('rail.fileTextLoading')));
  try {
    const res = await fetch(url, { cache: 'no-store' });
    if (!res.ok) throw new Error('http');
    const text = await res.text();
    box.replaceChildren();
    if (!text.trim()) {
      box.append(note(t('rail.fileNoText')));
      return;
    }
    const cut = text.length > TEXT_PREVIEW;
    box.append(block(cut ? text.slice(0, TEXT_PREVIEW) : text,
      { labelText: t('rail.fileText'), dim: true, wrap: true }));
    if (cut) {
      box.append(note(t('rail.fileTextCut',
        { n: fmtNum(TEXT_PREVIEW), total: fmtNum(text.length) })));
    }
  } catch (_) {
    box.replaceChildren();
    box.append(note(t('rail.fileTextFailed')));
  }
}

/* ── 批注卡片 ──────────────────────────────────────────────────────
 * 用户批注在正文里只是一个弹层（小卡片）。批注写长了，弹层会很矮地贴在
 * 高亮下方，读起来难受 —— 所以给一条「展开」的路：完整内容进页边栏。
 *
 * 为什么页边栏要放**原文摘录**：这时候视线已经离开正文，摘录负责回答
 * 「我在给哪一段写字」。小卡片里反倒不需要它 —— 原文就在高亮旁边。
 */

/* 批注卡也是列表里的一员，同样带删除键。同一时间只留一张：
 * 点另一条批注是**原地换内容**，不会把上一张留在下面。
 *
 * 这里不再用「先克隆、返回时还原」的快照：cloneNode 不复制事件监听器，
 * 还原出来的卡片是死的（点图不会放大、删除键没反应）。列表化之后，
 * 「关掉这张卡」就是把它从列表里删掉，不需要快照。
 */

export function openAnnotationCard({ kindLabel, exact, body, annId }) {
  const host = document.getElementById('rail-body');
  if (!host) return;

  // 列表被搜索换掉时，takeOver 会清空并重新开始 —— 和 openCard 一致。
  const existing = listIntact(host)
    ? entries.find((e) => e.key === ANN_KEY && e.node.isConnected)
    : null;
  if (!existing) takeOver(host);

  let entry = existing;

  const card = document.createElement('div');
  card.className = 'card';

  const head = document.createElement('div');
  head.className = 'card__head';

  const title = document.createElement('span');
  title.className = 'card__title';
  title.textContent = kindLabel || t('rail.annTitle');

  const del = removeButton(() => {
    if (entry) removeEntry(entry);
    // 告诉 main.js：这张卡是用户主动关掉的，别再因为「批注被编辑」
    // 自动把它弹回来。
    document.dispatchEvent(new CustomEvent('acb:ann-card-closed'));
  });

  const right = document.createElement('div');
  right.className = 'card__head-right';
  right.append(del);
  head.append(title, right);

  const inner = document.createElement('div');
  inner.className = 'card__body';

  if (exact) {
    // 摘录按 Markdown 排：它可能带 \(...\) / $...$ 公式。
    inner.append(block(exact, {
      labelText: t('rail.excerpt'), dim: true, asMd: true,
    }));
  }

  const text = document.createElement('div');
  text.className = 'anncard__text';
  text.innerHTML = inlineHtml(body || '', { math: true });
  inner.append(text);

  const actions = document.createElement('div');
  actions.className = 'anncard__actions';

  const edit = document.createElement('button');
  edit.type = 'button';
  edit.className = 'annpop__edit';
  edit.textContent = t('marks.edit');
  edit.addEventListener('click', () => {
    document.dispatchEvent(new CustomEvent('acb:ann-edit', { detail: { id: annId } }));
  });

  const wipe = document.createElement('button');
  wipe.type = 'button';
  wipe.className = 'annpop__del';
  wipe.textContent = t('common.delete');
  wipe.addEventListener('click', () => {
    document.dispatchEvent(new CustomEvent('acb:ann-delete', { detail: { id: annId } }));
  });

  actions.append(edit, wipe);
  inner.append(actions);
  card.append(head, inner);

  if (entry) {
    // 原地换内容：位置不动，避免编辑一次就跳到列表底部。
    entry.node.replaceWith(card);
    entry.node = card;
    card.scrollIntoView({ block: 'nearest' });
  } else {
    entry = addEntry(host, { key: ANN_KEY, node: card });
  }
}

/** 批注被删除 / 不再是当前批注时，把这张卡从列表里拿掉。 */
export function closeAnnotationCard() {
  const e = entries.find((x) => x.key === ANN_KEY);
  if (e) removeEntry(e);
}
