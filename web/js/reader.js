/* 把「阅读单元」渲染成正文。
 *
 * 四个去处（和 book/pipeline/segment.py 里的规则一一对应）：
 *   prose   正文段落
 *   card    正文里一个小圆片，点开去右栏看全文
 *   folded  一根细线 —— 是噪音，但不删，因为它还占着一个锚点位置
 *   event   AI 反过来问用户的时刻，画成「分岔点」
 *
 * 每个元素都带 data-block-id —— **那就是标注的锚**。
 * 不用页码、不用内容 hash，所以改字号、重排版都不会错位。
 */

// ⚠ query 必须和 main.js 里的 md.js 完全一致，否则浏览器会当成
// 两个模块分别加载（页面上同时存在两份渲染器，改了一份另一份还是旧的）。
import { renderMarkdown, linksOnlyHtml } from './md.js?v=54';
import { t, fmtNumber } from './i18n.js?v=5';

// 字典是启动后异步加载的，所以这里**不能**在模块顶层调用 t() 建常量表 ——
// 那时字典还是空的。存键名，用到时再查。
const TOOL_KEYS = {
  Bash: 'reader.tool.bash', PowerShell: 'reader.tool.command',
  Edit: 'reader.tool.edit', Write: 'reader.tool.write',
  NotebookEdit: 'reader.tool.notebookEdit',
  WebSearch: 'reader.tool.search', WebFetch: 'reader.tool.fetch',
  Read: 'reader.tool.read', Glob: 'reader.tool.glob', Grep: 'reader.tool.grep',
  Agent: 'reader.tool.agent', Skill: 'reader.tool.skill',
  TaskStop: 'reader.tool.taskStop',
  EnterPlanMode: 'reader.tool.enterPlan', ExitPlanMode: 'reader.tool.exitPlan',
};

const toolLabel = (name) => (TOOL_KEYS[name] ? t(TOOL_KEYS[name]) : name);

/** 卡片头上显示的一句话摘要 */
export function chipLabel(u) {
  const inp = u.input || {};
  switch (u.card) {
    case 'command':
      return (inp.command || '').split('\n')[0].slice(0, 60) || t('reader.command');
    case 'file':
      return (inp.file_path || '').split(/[\\/]/).pop() || t('reader.file');
    case 'web':
      return (inp.query || inp.url || '').slice(0, 50) || t('reader.web');
    case 'image':
      return t('reader.image');
    case 'read': {
      // 折叠的「读文件」写成「哪个文件 · 第几行」比只写「读文件」有用得多。
      // 行号来自结构化结果 result_data.file（camelCase 那套）。
      const f = (u.result_data && u.result_data.file) || {};
      const name = String(f.filePath || inp.file_path || '').split(/[\\/]/).pop()
        || t('reader.file');
      const start = f.startLine;
      const n = f.numLines;
      if (start != null && n != null) {
        return n <= 1
          ? t('reader.line', { name, n: start })
          : t('reader.range', { name, start, end: start + n - 1 });
      }
      return name;
    }
    case 'search':
      return (inp.pattern || inp.query || '').slice(0, 40) || t('reader.search');
    default:
      return u.tool || t('reader.call');
  }
}

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

/** 一章的「章首标记」。增量追加和整本渲染共用同一段 DOM。 */
export function renderChapterStart(chapter) {
  const head = el('div', 'chapter-start');
  head.dataset.chapter = chapter.index;
  head.append(el('div', 'chapter-start__num',
    t('reader.chapter', { n: chapter.index + 1 })));
  head.append(el('div', 'chapter-start__title', chapter.title));
  // 章前导语：AI 写的一句话。没有就不占位（临时分章的方案里没有）。
  if (chapter.intro) head.append(el('div', 'chapter-start__intro', chapter.intro));
  return head;
}

/** 一个单元贡献的测量点。
 *
 * 进度条靠它判断「读到几个字了」。**必须细到段落**：一条 AI 消息可能有
 * 几千字，若只按消息算，一章里往往只有一两步，进度条会从 6% 一下跳到 86%。
 *
 * 流式回答每变长一次就要重算 —— 所以单独抽出来，整本渲染和增量渲染
 * 用的是同一份算法。
 */
export function pointsForUnit(u, node) {
  const points = [];
  const textLen = (u.text || '').length;
  points.push({ el: node, unit: u, off: 0, len: u.placement === 'prose' ? textLen : 0 });

  // ⚠ 只在**贡献字数的单元**里建子块测量点。
  //
  // 「思考」块也渲染 Markdown，但它的字**不计入**本章/全书字数。
  // 如果给它的子块也建测量点，就会出现口径不一致 —— 一个上万字的思考块
  // 会被算成"已读"，进度条瞬间冲到 100%。**两边必须同一口径。**
  if (u.placement === 'prose') {
    const subs = [...node.querySelectorAll('[data-off]')];
    subs.forEach((subEl, k) => {
      const off = Number(subEl.dataset.off) || 0;
      const nextOff = k + 1 < subs.length ? (Number(subs[k + 1].dataset.off) || 0) : textLen;
      points.push({ el: subEl, unit: u, off, len: Math.max(0, nextOff - off) });
    });
  }
  return points;
}

/** 渲染一个阅读单元。
 *
 * 返回 `{ el, mdEl, points }`：
 *   · `el`     放进正文的节点
 *   · `mdEl`   Markdown 容器（只有 AI 正文有；流式重绘就替换它的孩子）
 *   · `points` 这个单元对应的测量点
 */
export function renderUnit(u, index, { onCard } = {}) {
  const node = unitNode(u, onCard);
  let mdEl = null;
  if (u.placement === 'prose' && u.role !== 'human') mdEl = node;

  node.dataset.blockId = u.block_id;
  node.dataset.unit = index;
  u._index = index;
  u._el = node;
  u._mdEl = mdEl;

  return { el: node, mdEl, points: pointsForUnit(u, node) };
}

/** 渲染并追加一个单元，返回测量点（调用方塞进 measurePoints）。
 *
 * PDF 页面渲染图（``image_page > 0``）比较特殊：一份 PDF 可能一下子
 * 冒出 12 张，全排进正文会把阅读流冲垮。所以**连续的页面图收进一个
 * 折叠组**（``<details class="page-figs">``），默认收起，点开才看图。
 * 判断「连续」用消息 id：同一条消息的页面图属于同一组。
 */
export function appendUnit(host, u, index, opts = {}) {
  const r = renderUnit(u, index, opts);
  if (u.image_page && u.image_url) {
    const last = host.lastElementChild;
    if (last && last.tagName === 'DETAILS'
        && last.classList.contains('page-figs')
        && last.dataset.msg === messageKey(u)) {
      last.querySelector('.page-figs__body').append(r.el);
      refreshPageGroup(last);
      return r.points;
    }
    const group = makePageGroup(u);
    group.querySelector('.page-figs__body').append(r.el);
    refreshPageGroup(group);
    host.append(group);
    return r.points;
  }
  host.append(r.el);
  return r.points;
}

/** 块 id 去掉最后一段（块序号）就是消息 id。 */
function messageKey(u) {
  return String(u.block_id || '').split(':').slice(0, -1).join(':');
}

function makePageGroup(u) {
  const details = document.createElement('details');
  details.className = 'page-figs';
  details.dataset.msg = messageKey(u);
  const summary = document.createElement('summary');
  summary.className = 'page-figs__summary';
  const body = el('div', 'page-figs__body');
  details.append(summary, body);
  return details;
}

function refreshPageGroup(details) {
  const body = details.querySelector('.page-figs__body');
  const n = body ? body.children.length : 0;
  details.querySelector('summary').textContent =
    n === 1 ? t('reader.pageFigOne')
      : t('reader.pageFigs', { n });
}

/** 单张页面图：图 + 页码图注，点一下去页边栏看原尺寸。 */
function pageFigure(u, onCard) {
  const node = el('figure', 'page-fig');
  const img = document.createElement('img');
  img.className = 'page-fig__img';
  img.src = u.image_url;
  img.alt = t('reader.pageCaption', { n: u.image_page });
  img.loading = 'lazy';
  const cap = el('figcaption', 'page-fig__cap',
    t('reader.pageCaption', { n: u.image_page }));
  node.append(img, cap);
  node.addEventListener('click', () => onCard(u, node));
  return node;
}

function unitNode(u, onCard) {
  if (u.placement === 'prose') {
    if (u.role === 'human') {
      // 你说的话**不做 Markdown 解释** —— 原话原样排，换行也保留。
      // 不该把用户自己写的字重新诠释一遍。
      //
      // 唯一的例外是链接：书签导入会把图片写成 `[图片](https://…)`，
      // 纯文本显示就是一串方括号加长 URL。linksOnlyHtml 只认链接，
      // `**` `#` 这些照旧不解释。
      const p = el('p', 'p p--human');
      p.innerHTML = linksOnlyHtml(u.text);
      return p;
    }
    // AI 的回答本身就是 Markdown。不渲染的话满屏都是 ** ## | ` 这些符号。
    const node = el('div', 'md');
    node.append(renderMarkdown(u.text));
    return node;
  }

  if (u.placement === 'event') {
    const node = el('div', 'event');
    const qs = (u.input && u.input.questions) || [];
    node.append(el('div', 'event__label', t('reader.fork')));
    for (const q of qs) {
      node.append(el('div', 'event__q', q.question || ''));
      for (const o of (q.options || [])) {
        node.append(el('div', 'event__opt', `· ${o.label}`));
      }
    }
    return node;
  }

  if (u.kind === 'thinking') {
    const node = document.createElement('details');
    node.className = 'thinking';
    const sum = document.createElement('summary');
    sum.textContent = t('reader.thinking', { n: fmtNumber(u.text.length) });
    const inner = el('div', 'md');
    inner.append(renderMarkdown(u.text));   // 思考里也是 Markdown，同样要渲染
    node.append(sum, inner);
    return node;
  }

  if (u.kind === 'image' && u.image_url && u.image_page) {
    // PDF 页面图：不直接摊在正文里，交给 appendUnit 收进折叠组。
    return pageFigure(u, onCard);
  }

  if (u.kind === 'image' && u.image_url) {
    // 图片**排进正文**，不做成小圆片。
    //
    // 截图是内容本身（往往是「你看这个 bug」的那张图），折叠成「图片」
    // 两个字等于把内容藏起来。正文里给一张按版心宽度缩放的图，
    // 点一下再去页边栏看原尺寸 —— 和代码卡片同样的分工：
    // 正文给阅读流，页边栏给完整内容。
    const node = el('figure', 'fig');
    const img = document.createElement('img');
    img.className = 'fig__img';
    img.src = u.image_url;
    img.alt = t('reader.imageAlt');
    img.loading = 'lazy';
    // 内置教程的图带自己的图注；普通对话里的图片没有，就保留下面的提示。
    const cap = el('figcaption', 'fig__cap',
      (u.caption || '').trim()
      || (u.image_page ? t('reader.pageCaption', { n: u.image_page }) : '')
      || t('reader.imageCaption'));
    node.append(img, cap);
    node.addEventListener('click', () => onCard(u, node));
    return node;
  }

  if (u.kind === 'file' && u.file_url) {
    // 文件附件也排成正文里的一张小卡：文件名 + 字数，点开去页边栏看
    // 完整信息（原件下载 + 抽取出的文字）。和图片同一分工。
    const node = el('button', 'chip chip--file');
    node.type = 'button';
    node.append(el('span', 'chip__kind', t('reader.fileKind')));
    const name = el('span', 'chip__file-name', u.file_name || u.caption || '');
    name.title = u.file_name || '';
    node.append(name);
    if (u.file_chars) {
      node.append(el('span', 'chip__file-meta',
        t('reader.fileChars', { n: fmtNumber(u.file_chars) })));
    } else if (u.file_note === 'scanned') {
      node.append(el('span', 'chip__file-meta', t('reader.fileNoText')));
    }
    node.addEventListener('click', () => onCard(u, node));
    return node;
  }

  if (u.placement === 'card') {
    const node = el('button', 'chip');
    node.type = 'button';
    node.append(el('span', 'chip__kind', toolLabel(u.tool) || t('reader.card')));
    node.append(el('span', null, chipLabel(u)));
    node.addEventListener('click', () => onCard(u, node));
    return node;
  }

  // folded：一根细线。不删，是因为它仍然占着一个**锚点位置**，
  // 而且它是「这段时间发生了什么」的唯一线索。
  const name = toolLabel(u.tool) || t('reader.process');
  const detail = chipLabel(u);
  const hasImg = Array.isArray(u.images) && u.images.some((im) => im && im.url);

  if (hasImg) {
    // 工具结果里带图片（典型：Read 一张截图）—— 这时候它**不是噪音**，
    // 折叠线必须能点开，否则图片就永远看不见了。
    const node = el('button', 'folded folded--img',
      t('reader.foldedImage', { name, detail: detail || '' }));
    node.type = 'button';
    node.addEventListener('click', () => onCard(u, node));
    return node;
  }
  return el('div', 'folded',
    detail && detail !== u.tool
      ? t('reader.folded', { name, detail })
      : t('reader.foldedOnly', { name }));
}

export function renderReader(host, payload, { onCard }) {
  host.replaceChildren();

  // 章起始位置 -> 章信息
  const starts = new Map(payload.chapters.map(c => [c.start_index, c]));
  const total = payload.total_chars;
  let cumulative = 0;

  const points = [];

  payload.units.forEach((u, i) => {
    // 记录每个单元起始处的累计字数 —— 进度百分比靠它算（与排版无关）
    u._charStart = cumulative;
    if (u.placement === 'prose') cumulative += u.text.length;

    if (starts.has(i)) host.append(renderChapterStart(starts.get(i)));

    points.push(...appendUnit(host, u, i, { onCard }));
  });

  host.dataset.totalChars = total;
  return points;
}
