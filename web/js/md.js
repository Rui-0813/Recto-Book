/* 极简 Markdown 渲染器 —— 零依赖手写。
 *
 * 为什么要自己写：这台机器没有 Node / npm，前端必须零构建、不能装包。
 * 而 AI 的回答**本身就是 Markdown**，不渲染的话满屏都是 `**` `##` `|` 这些符号。
 *
 * 安全：**先转义，再做替换**。所以回答里就算写了 <script> 也只会显示成文字。
 *
 * 输出的每个顶层块带两个 data：
 *   data-sub  第几个块（将来标注锚点细化成 block_id + "." + sub 用）
 *   data-off  这个块在原文里的**字符偏移**
 *
 * data-off 是进度条能变准的关键：一个块几万字没关系，只要把它拆成
 * 几十个小块，进度就能一段一段往前走，而不是「一整条消息一步」。
 */

import { isWidgetStart, parseWidget, renderWidget } from './genui.js?v=3';
import { t } from './i18n.js?v=5';
import { openZoom } from './zoom.js?v=3';

const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
const esc = (s) => s.replace(/[&<>"]/g, (c) => ESC[c]);

/* ── 富输出：Mermaid ───────────────────────────────────────────────
 *
 * Mermaid 是**按需加载**的：只有回答里真的出现 ```mermaid 才去拉
 * vendor/mermaid/mermaid.min.js（5.3MB）。没有图的页面不为它付解析成本。
 *
 * 渲染结果按源码缓存：流式回答每 60ms 重绘一次整段 Markdown，如果没有
 * 缓存，同一张图会被重新渲染几十遍 —— 那是明显的卡顿来源。
 * 缓存是模块级的，刷新页面即释放。
 */
const MERMAID_SRC = '/vendor/mermaid/mermaid.min.js';
const MERMAID_CACHE_MAX = 40;
const mermaidCache = new Map();     // 源码 → SVG；null = 已确认渲染失败
const mermaidPending = new Map();   // 源码 → Promise（防同一帧重复渲染）
let mermaidPromise = null;
let mermaidSeq = 0;

/* Mermaid 的 flowchart 词法分析器会把标签里**未加引号**的 `(` 当成圆角
 * 节点的开界符：`B{能写成 y' = f(x)g(y)?}` 会让整张图解析失败。模型
 * 生成图时经常把公式直接塞进标签，所以渲染前做一次保守修补：只处理
 * `graph` / `flowchart`，只给「含括号、又没加引号」的 `[...]` / `{...}`
 * 标签整体加引号。别的图形（如 classDiagram 的 `{ +f() }`）一个字节不动。 */
const _NODE_LABEL = /([A-Za-z0-9_一-龥][\w一-龥.-]*)(\[|\{)([^\[\]{}"\n]*[()][^\[\]{}"\n]*)(\]|\})/g;

/** 给流程图里带括号的节点标签补引号；不是流程图则原样返回。 */
export function sanitizeMermaid(src) {
  const text = String(src || '');
  const lines = text.split('\n');
  let i = 0;
  // 跳过 YAML frontmatter（`---` 包起来的标题块）。
  if ((lines[0] || '').trim() === '---') {
    i = 1;
    while (i < lines.length && lines[i].trim() !== '---') i += 1;
    i += 1;
  }
  // 跳过空行和 `%%` 注释，图类型是第一条真正的语句。
  let first = '';
  for (; i < lines.length; i += 1) {
    const line = lines[i].trim();
    if (!line || line.startsWith('%%')) continue;
    first = line;
    break;
  }
  if (!/^(?:flowchart|graph)\b/i.test(first)) return text;
  return text.replace(_NODE_LABEL, (whole, id, open, label, close) => {
    // 开合符号必须配对，否则不是我们认识的节点形状。
    if ((open === '[' && close !== ']')
        || (open === '{' && close !== '}')) return whole;
    // `[(db)]`、`[[sub]]`、`{{hex}}`、`[/parallel/]` 是别的形状：
    // 它们的「标签」以形状字符开头，不能当普通文本加引号。
    if (/^[([{/\\]/.test(label)) return whole;
    return `${id}${open}"${label}"${close}`;
  });
}

function ensureMermaid() {
  if (typeof window !== 'undefined' && window.mermaid) {
    return Promise.resolve(window.mermaid);
  }
  if (mermaidPromise) return mermaidPromise;
  mermaidPromise = new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = MERMAID_SRC;
    s.async = true;
    s.onload = () => {
      const m = window.mermaid;
      if (!m) {
        mermaidPromise = null;
        reject(new Error('mermaid missing'));
        return;
      }
      // strict：禁止图里写 HTML / 点击脚本。图来自模型，属于不可信输入。
      // htmlLabels:false：标签走 SVG 文本，打印和缩放到 PDF 更稳。
      m.initialize({
        startOnLoad: false,
        securityLevel: 'strict',
        // 解析失败时 Mermaid 默认会往 document.body 末尾插一张「Syntax
        // error」大图 —— 它脱离回答内容流，盖住页面底部并且刷新前不消失。
        // 关掉它，失败由这里的 .md-rich--failed 兜底。
        suppressErrorRendering: true,
        theme: 'neutral',
        // useMaxWidth:false —— 不要让 Mermaid 把图缩到容器宽度：一条
        // 7 个节点的 LR 链自然宽 1800px，塞进 700px 的版心后字只有 6px。
        // 保持原始尺寸，宽了就横向滚动；看细节点一下进全屏（可缩放）。
        flowchart: { htmlLabels: false, useMaxWidth: false },
        sequence: { useMaxWidth: false },
        // neutral 主题的默认折线色几乎是白色，印在纸上几乎看不见。
        // 换成和书页强调色（暖棕）同一族，柱状/折线才读得出来。
        themeVariables: {
          xyChart: {
            plotColorPalette: '#8a6d3b,#6f8f5e,#b06a4a,#7a7f8a,#c2a24a',
          },
        },
      });
      resolve(m);
    };
    s.onerror = () => {
      mermaidPromise = null;
      reject(new Error('mermaid load failed'));
    };
    document.head.append(s);
  });
  return mermaidPromise;
}

function cacheMermaid(src, svg) {
  mermaidCache.set(src, svg);   // null 也是有效值：这张图已知渲染失败
  while (mermaidCache.size > MERMAID_CACHE_MAX) {
    mermaidCache.delete(mermaidCache.keys().next().value);
  }
}

/** 失败态：保留原始代码，只补一行说明 —— 不遮住内容。 */
function markMermaidFailed(box) {
  box.classList.add('md-rich--failed');
  if (box.querySelector('.md-rich__err')) return;
  const hint = document.createElement('div');
  hint.className = 'md-rich__err';
  hint.textContent = t('rich.mermaidFailed');
  box.append(hint);
}

/** 图保持自然尺寸：把 width="100%" + max-width 换成 viewBox 的真实宽高。
 *  Mermaid 各图形默认都按容器缩放（useMaxWidth），只有流程图/时序图
 *  这里关了；其余类型靠这一步统一兜底。 */
function naturalizeMermaid(box) {
  const svg = box.querySelector('svg');
  if (!svg) return;
  const vb = (svg.getAttribute('viewBox') || '').trim().split(/[\s,]+/).map(Number);
  if (vb.length === 4 && vb[2] > 0 && vb[3] > 0) {
    svg.setAttribute('width', String(Math.ceil(vb[2])));
    svg.setAttribute('height', String(Math.ceil(vb[3])));
  }
  svg.style.maxWidth = 'none';
}

/** Mermaid 图 → 可交给全屏看图层的 data URL。 */
function mermaidSvgUrl(box) {
  const svg = box.querySelector('svg');
  if (!svg) return '';
  const clone = svg.cloneNode(true);
  clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
  clone.removeAttribute('style');
  const xml = new XMLSerializer().serializeToString(clone);
  return 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(xml);
}

/** 点图表（或键盘回车/空格）→ 和图片一样进全屏缩放查看。 */
function wireMermaidZoom(box) {
  if (box.dataset.zoomWired === '1') return;
  if (!box.querySelector('svg')) return;
  box.dataset.zoomWired = '1';
  box.classList.add('md-mermaid--zoomable');
  box.tabIndex = 0;
  box.setAttribute('role', 'button');
  box.title = t('rich.mermaidZoomHint');
  const open = () => {
    const url = mermaidSvgUrl(box);
    if (url) openZoom(url, t('rich.mermaidAlt'), box);
  };
  box.addEventListener('click', open);
  box.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      open();
    }
  });
}

/** 把盒子里的原始代码换成 SVG。失败就保留代码 —— 内容不能丢。 */
function paintMermaid(box) {
  const src = box.dataset.src || '';
  if (mermaidCache.has(src)) {
    const hit = mermaidCache.get(src);
    if (hit) {
      box.innerHTML = hit;
      box.classList.add('md-rich--done');
      naturalizeMermaid(box);
      wireMermaidZoom(box);
    } else {
      // 失败也缓存：流式回答每帧重绘，不缓存就会把同一张坏图
      // 反复喂给 Mermaid（既慢，又会往页面上叠报错）。
      markMermaidFailed(box);
    }
    return;
  }

  let p = mermaidPending.get(src);
  if (!p) {
    p = ensureMermaid()
      .then((m) => m.render('mmd-' + (++mermaidSeq),
                            sanitizeMermaid(src)))
      .then(({ svg }) => {
        cacheMermaid(src, svg);
        return svg;
      })
      .catch((e) => {
        cacheMermaid(src, null);
        throw e;
      })
      .finally(() => mermaidPending.delete(src));
    mermaidPending.set(src, p);
  }
  p.then((svg) => {
    if (!box.isConnected) return;
    box.innerHTML = svg;
    box.classList.add('md-rich--done');
    naturalizeMermaid(box);
    wireMermaidZoom(box);
    // 图是异步长出来的：翻页模式要重新量高度，否则页边界会切错。
    box.dispatchEvent(new CustomEvent('acb:rich', { bubbles: true }));
  }).catch(() => {
    markMermaidFailed(box);
  });
}

function richBox(kind, src, lang) {
  const box = document.createElement('div');
  box.className = 'md-rich md-' + kind;
  const pre = document.createElement('pre');
  pre.className = 'md-pre md-rich__raw';
  const code = document.createElement('code');
  code.textContent = src;
  if (lang) code.dataset.lang = lang;
  pre.append(code);
  box.append(pre);
  if (kind === 'mermaid') {
    box.dataset.src = src;
    paintMermaid(box);
  }
  return box;
}

/**
 * ```markdown 围栏：源码 / 预览两个视图，默认预览。
 *
 * 这是「文档里的文档」：AI 经常用外层围栏演示一份 Markdown 文档。
 * 直接当代码块显示时，用户看到的是原始 `##` 和反引号；Kimi 等客户端
 * 会给一个可切换的预览卡片（2026-12-03 用户实拍对比）。
 */
function markdownBox(src) {
  const box = document.createElement('div');
  box.className = 'md-rich md-markdown';

  const head = document.createElement('div');
  head.className = 'md-markdown__head';
  const label = document.createElement('span');
  label.className = 'md-markdown__label';
  label.textContent = 'Markdown';

  const tabs = document.createElement('div');
  tabs.className = 'md-markdown__tabs';

  const previewBtn = document.createElement('button');
  previewBtn.type = 'button';
  previewBtn.className = 'md-markdown__tab is-active';
  previewBtn.textContent = t('md.preview');
  previewBtn.setAttribute('aria-pressed', 'true');

  const codeBtn = document.createElement('button');
  codeBtn.type = 'button';
  codeBtn.className = 'md-markdown__tab';
  codeBtn.textContent = t('md.code');
  codeBtn.setAttribute('aria-pressed', 'false');

  const body = document.createElement('div');
  body.className = 'md-markdown__body';

  const view = document.createElement('div');
  view.className = 'md md-markdown__preview';
  const inner = renderMarkdown(src);
  // 预览是「块中块」：内层的 data-sub 会和外层编号撞车；data-off 也
  // 不再代表整条消息里的偏移。两者都剥掉，锚点只认外层块。
  inner.querySelectorAll('[data-sub], [data-off]').forEach((node) => {
    node.removeAttribute('data-sub');
    node.removeAttribute('data-off');
  });
  view.append(inner);

  const raw = document.createElement('pre');
  raw.className = 'md-pre md-markdown__raw';
  raw.hidden = true;
  const code = document.createElement('code');
  code.textContent = src;
  code.dataset.lang = 'markdown';
  raw.append(code);

  const show = (preview) => {
    view.hidden = !preview;
    raw.hidden = preview;
    previewBtn.classList.toggle('is-active', preview);
    codeBtn.classList.toggle('is-active', !preview);
    previewBtn.setAttribute('aria-pressed', preview ? 'true' : 'false');
    codeBtn.setAttribute('aria-pressed', preview ? 'false' : 'true');
  };
  previewBtn.addEventListener('click', () => show(true));
  codeBtn.addEventListener('click', () => show(false));

  tabs.append(previewBtn, codeBtn);
  head.append(label, tabs);
  body.append(view, raw);
  box.append(head, body);
  return box;
}

/**
 * LaTeX → KaTeX HTML。KaTeX 没加载、或公式本身有语法错误时返回 null，
 * 调用方退回显示原文 —— **宁可看到 $...$ 原文，也不能丢内容**。
 *
 * `trust: false` 是 KaTeX 的默认值：禁止 \href、\htmlClass 这类能注入
 * 任意 URL / 属性的命令。公式来自 AI 回答（不可信输入），这一条不能改。
 */
function mathHtml(src, display) {
  const katex = typeof window !== 'undefined' ? window.katex : null;
  if (!katex || typeof katex.renderToString !== 'function') return null;
  try {
    // KaTeX 输出的 HTML 里带换行 —— 主要在高根号的 SVG path 数据里。
    // 段落/引用块稍后会做 `.replace(/\n/g, '<br>')` 保留原文换行，若这些
    // 换行还在，路径里就会被塞进 `<br>`，整条根号画不出来（2026-11-05：
    // 用户反馈「根号经常显示不出来」）。这里先换成空格；SVG 路径里的
    // 换行本来只是分隔符，空格完全等价。
    return katex.renderToString(String(src), {
      displayMode: Boolean(display),
      throwOnError: true,
      strict: 'ignore',
      trust: false,
    }).replace(/\n/g, ' ');
  } catch (e) {
    return null;
  }
}

/**
 * 行内格式：`代码`、**粗**、*斜*、[链接](url)、$数学$。
 * 返回**已转义**的 HTML 片段，可直接塞进 innerHTML。
 *
 * `math` 默认关闭：这个函数也用来渲染 diff 的每一行，而 diff 是一张
 * 「行网格」，公式块会改变行高把网格弄歪。正文渲染时显式传 true。
 *
 * 处理顺序很关键：
 *   行内代码占位 → 数学占位（用 KaTeX 渲染）→ 转义 → 粗斜体/链接 → 还原。
 * 数学必须在**转义之前**抽出来，否则 `\frac` 里的反斜杠、`<` 会被先转义，
 * KaTeX 拿到的就是坏公式。
 */
export function inlineHtml(s, { math = false } = {}) {
  // 先把行内代码抽出来占位，免得里面的内容被别的规则误伤
  const codes = [];
  let out = String(s).replace(/`([^`]+)`/g, (_, a) => `\u0000${codes.push(a) - 1}\u0000`);

  const maths = [];
  if (math && typeof window !== 'undefined' && window.katex) {
    // 段内出现的 $$…$$ 先吃掉（用户/AI 有时会把它写在一句话中间）。
    // 这里用行内模式渲染：display 模式会把这一行撑成独立块，
    // 而它本来就夹在句子中间，应该跟着行高走。
    out = out.replace(/\$\$([^$\n]+?)\$\$/g, (whole, body) => {
      const html = mathHtml(body.trim(), false);
      if (!html) return whole;
      return `\u0001${maths.push(html) - 1}\u0001`;
    });
    // 再认「$…$」，且内容不能以空白开头/结尾；闭括号后不能紧跟数字。
    // 这两条是为了不把 "$5 and $10" 这种金额误当公式。
    out = out.replace(/\$(?!\$)([^$\n]+?)\$(?!\d)/g, (whole, body) => {
      if (!body.trim() || /^\s|\s$/.test(body) || body.includes('\u0000')) {
        return whole;
      }
      const html = mathHtml(body, false);
      if (!html) return whole;
      return `\u0001${maths.push(html) - 1}\u0001`;
    });

    // LaTeX 原生定界符 \(…\)，和 $…$ 等价。
    //
    // 为什么必须认它：豆包书签导入拿到的**原始** LaTeX 就是这个形式
    // （网页上 `<span copy-text="\(f(x)=...\)">`）。只认 $ 的话，
    // 用户看到的是满屏反斜杠和大括号 —— 2026-10-24 的真实反馈。
    // 很多 Markdown 工具（Typora、Obsidian 的默认设置）也用它。
    out = out.replace(/\\\(([\s\S]+?)\\\)/g, (whole, body) => {
      if (!body.trim()) return whole;
      const html = mathHtml(body.trim(), false);
      if (!html) return whole;
      return `\u0001${maths.push(html) - 1}\u0001`;
    });

    // `\[…\]` 是行间公式的写法，但搜索片段 / 摘录里它常被压成一行，
    // 这时也按行内渲染 —— 否则用户看到的是半个 `\begin{cases}`。
    out = out.replace(/\\\[([\s\S]+?)\\\]/g, (whole, body) => {
      if (!body.trim()) return whole;
      const html = mathHtml(body.trim(), false);
      if (!html) return whole;
      return `\u0001${maths.push(html) - 1}\u0001`;
    });
  }

  // 已经下载到本地的图片（书签导入会把远程图存进 media/）。
  // 只有 /media/ 开头的才渲染成 <img>：远程 URL 仍然只给链接，
  // 阅读页不该去连别人的 CDN（隐私 + 图片随时会失效）。
  const imgs = [];
  out = out.replace(/!\[([^\]]*)\]\((\/media\/[^)\s]+)\)/g, (whole, alt, url) => {
    imgs.push(`<img class="md-img" src="${esc(url)}" alt="${esc(alt)}" loading="lazy">`);
    return `\u0002${imgs.length - 1}\u0002`;
  });

  // 行内组件：<Link …/> / <Entity …/> / <Cite …/> / <FileCite …/>。
  // 它们常常夹在一句话中间（不在行首），所以不进 genui 的整块解析；
  // 这里只做**静态**转换：链接、实体名、来源上标。
  const rich = [];
  out = out.replace(/<(Link|Entity|Cite|FileCite)\b([^>]*)\/>/g,
    (whole, tag, tail) => {
      const html = inlineTagHtml(tag, tail);
      if (html == null) return whole;
      return `\u0003${rich.push(html) - 1}\u0003`;
    });

  out = esc(out);
  out = out.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/(^|[^*\w])\*([^*\n]+)\*/g, '$1<em>$2</em>');
  // 图片语法 `![alt](url)` → 普通链接。
  // Recto 的正文不加载远程图片（本地优先，也不想让阅读页去连别人的 CDN），
  // 但直接把 `!` 留在原地会变成一行乱码 —— 2026-10-24 用户反馈的
  // 「图片乱码」就是这个。留成可点的链接，至少能打开原图。
  out = out.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, '[$1]($2)');
  out = out.replace(/\[([^\]]*)\]\(([^)\s]+)\)/g, (m, label, url) =>
    /^(https?:|mailto:)/i.test(url)
      ? `<a href="${esc(url)}" target="_blank" rel="noopener">${label}</a>`
      : label);
  out = out.replace(/~~([^~]+)~~/g, '<del>$1</del>');

  out = out.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${esc(codes[+i])}</code>`);
  out = out.replace(/\u0001(\d+)\u0001/g, (_, i) => maths[+i]);
  out = out.replace(/\u0002(\d+)\u0002/g, (_, i) => imgs[+i]);
  return out.replace(/\u0003(\d+)\u0003/g, (_, i) => rich[+i]);
}

/** 行内组件标签 → 静态 HTML。只认引号属性；不合法就返回 null，
 *  让调用方按原文转义（不静默吞掉内容）。 */
function inlineTagHtml(tag, tail) {
  const attrs = {};
  const re = /([A-Za-z_][\w-]*)\s*=\s*"([^"]*)"/g;
  let m;
  while ((m = re.exec(tail))) attrs[m[1]] = m[2];
  if (tag === 'Link') {
    const url = attrs.url || '';
    if (!/^https?:\/\//i.test(url)) return null;
    const label = attrs.title || url;
    return `<a class="md-inline-link" href="${esc(url)}" ` +
      `target="_blank" rel="noopener noreferrer">${esc(label)}</a>`;
  }
  if (tag === 'Entity') {
    const value = attrs.value || attrs.name || attrs.title || '';
    if (!value) return null;
    return `<span class="md-inline-entity">${esc(value)}</span>`;
  }
  // Cite / FileCite：内部 refs 对读者没有意义，给一个小号「来源」上标。
  return `<sup class="md-inline-cite" title="${esc(t('genui.citeTitle'))}">` +
    `${esc(t('genui.cite'))}</sup>`;
}

/**
 * 只把链接变成 `<a>`，其余一个字都不解释。
 *
 * 用户的发言在前端是**不做 Markdown 解析**的（见 reader.js 的
 * ``p--human``）—— 不该把用户自己写的字重新诠释一遍。但书签导入
 * 会把图片写成 ``[图片](https://…)``，如果纯文本显示，那一串方括号和
 * URL 就成了"乱码"（2026-10-24 用户反馈）。
 *
 * 折中：只处理链接，`**` `#` 这些照旧原样。链接文字和 URL 都来自
 * 已转义的文本，长度不变，所以不会影响锚点。
 */
export function linksOnlyHtml(s) {
  const imgs = [];
  let out = String(s).replace(/!\[([^\]]*)\]\((\/media\/[^)\s]+)\)/g,
    (m, alt, url) => {
      imgs.push(`<img class="md-img" src="${esc(url)}" alt="${esc(alt)}" loading="lazy">`);
      return `\u0002${imgs.length - 1}\u0002`;
    });
  out = esc(out);
  out = out.replace(/\[([^\]]*)\]\((https?:[^)\s]+)\)/g,
    (m, label, url) =>
      `<a href="${url}" target="_blank" rel="noopener">${label || url}</a>`);
  out = out.replace(/(^|[\s(（])(https?:\/\/[^\s<）)]+)/g,
    (m, pre, url) =>
      `${pre}<a href="${url}" target="_blank" rel="noopener">${url}</a>`);
  return out.replace(/\u0002(\d+)\u0002/g, (_, i) => imgs[+i]);
}


function table(rows) {
  const cells = (r) => r.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
  const tableEl = document.createElement('table');
  tableEl.className = 'md-table';

  const thead = document.createElement('thead');
  const htr = document.createElement('tr');
  for (const c of cells(rows[0])) {
    const th = document.createElement('th');
    th.innerHTML = inlineHtml(c, { math: true });
    htr.append(th);
  }
  thead.append(htr);
  tableEl.append(thead);

  const tb = document.createElement('tbody');
  for (const r of rows.slice(2)) {
    const tr = document.createElement('tr');
    for (const c of cells(r)) {
      const td = document.createElement('td');
      td.innerHTML = inlineHtml(c, { math: true });
      tr.append(td);
    }
    tb.append(tr);
  }
  tableEl.append(tb);
  return tableEl;
}

const RE_FENCE = /^\s*(```|~~~)/;
//: 折叠块。只认无属性的 <details>（可带 open）和 <summary>；
//: summary 可以写在同一行，也可以另起一行。
const RE_DETAILS = /^\s*<details(?:\s+open)?\s*>(?:\s*<summary>([\s\S]*?)<\/summary>\s*)?$/i;
const RE_DETAILS_END = /^\s*<\/details>\s*$/i;
// CommonMark 允许标题前有 0–3 个空格。AI 的回答经常以 " # 标题" 开头
// （用户导入的样本就是这样），不允许前导空格时整行会退化成普通段落。
const RE_HEAD = /^ {0,3}(#{1,6})\s+(.*)$/;
const RE_QUOTE = /^\s*>/;
const RE_LIST = /^\s*([-*+]|\d+\.)\s+/;
const RE_HR = /^\s*([-*_])\s*\1\s*\1[\s\1]*$/;
//: 独占一行的 `$$…$$`（可能跨多行）—— AI 的推导过程几乎都是这种写法。
const RE_MATH = /^\s*\$\$/;
//: 独占一行的 `\[…\]` —— LaTeX 原生的行间公式定界符。
const RE_MATH_BRACKET = /^\s*\\\[/;

//: 组件 DSL 的解析结果缓存。流式回答每 60ms 重绘一次，同一段源码
//: 不重复解析；上限很小，因为一段回答里的组件块本来就不多。
const widgetCache = new Map();
function cachedWidget(src) {
  const hit = widgetCache.get(src);
  if (hit) return hit;
  const parsed = parseWidget(src);
  if (widgetCache.size > 40) widgetCache.clear();
  widgetCache.set(src, parsed);
  return parsed;
}

/** 把一段 Markdown 文本渲染成 DocumentFragment。 */
export function renderMarkdown(text) {
  const frag = document.createDocumentFragment();
  const lines = String(text).replace(/\r\n?/g, '\n').split('\n');

  // 每行在原文里的字符偏移 —— 用来把「读到哪个块」换算成「读了几个字」
  const offs = [];
  let acc = 0;
  for (const L of lines) {
    offs.push(acc);
    acc += L.length + 1;
  }

  let i = 0;
  let sub = 0;

  const put = (node, at) => {
    node.dataset.sub = String(sub++);
    node.dataset.off = String(offs[at] ?? 0);
    frag.append(node);
    return node;
  };

  while (i < lines.length) {
    const start = i;          // 这个块的起始行
    const line = lines[i];

    // ── 围栏代码块
    if (RE_FENCE.test(line)) {
      const open = line.match(/^\s*(`{3,}|~{3,})(.*)$/);
      const mark = open[1];
      const lang = open[2].trim();
      // 结束围栏必须**同一种字符、至少同样长、后面只有空白**。
      // 旧写法只判断 startsWith，于是外层 ```markdown 会被内层
      // ```json 提前关掉 —— 演示 Markdown 的消息后半段全散了
      // （2026-12-03 用户实拍）。CommonMark 的规则正好就是要防这个。
      const closeRe = new RegExp(
        '^\\s*' + mark[0] + '{' + mark.length + ',}\\s*$');
      // ```markdown 里常再套一层 ```json 来演示文档。按 CommonMark，
      // 内层的收尾 ``` 会被当成外层结束符，文档后半段就散了。所以
      // 只有外层是 markdown/md 时做一层嵌套计数：带 info 的围栏算「进」，
      // 裸围栏先算「出」，最外层才真正结束。
      const nestedAware = /^(markdown|md)\b/i.test(lang);
      i++;
      const buf = [];
      let closed = false;
      let depth = 0;
      while (i < lines.length) {
        const row = lines[i];
        if (nestedAware) {
          const fenceRow = row.match(/^\s*(`{3,}|~{3,})(.*)$/);
          if (fenceRow) {
            const bare = !fenceRow[2].trim();
            if (bare) {
              if (depth > 0) {
                depth -= 1;         // 关掉内层，继续留在外层
              } else if (fenceRow[1][0] === mark[0]
                         && fenceRow[1].length >= mark.length) {
                closed = true;
                break;              // 真正的结束围栏
              }
            } else {
              depth += 1;           // 内层带语言的围栏，算内容
            }
          }
        } else if (closeRe.test(row)) {
          closed = true;
          break;
        }
        buf.push(row);
        i++;
      }
      if (closed) i++; // 吃掉收尾那行

      const body = buf.join('\n');
      // 流式回答里围栏还没闭合时不渲染：半张图必然语法错误，
      // 而且下一帧就会变。先当普通代码显示，闭合后再换。
      if (closed && /^mermaid\b/i.test(lang)) {
        put(richBox('mermaid', body, lang), start);
        continue;
      }
      // ```markdown 是「文档里的文档」：源码和预览都留着，默认预览，
      // 和 Kimi 等客户端的 Markdown 卡片一致。
      if (closed && /^(markdown|md)\b/i.test(lang)) {
        put(markdownBox(body), start);
        continue;
      }

      const pre = document.createElement('pre');
      pre.className = 'md-pre';
      const code = document.createElement('code');
      code.textContent = body;
      if (lang) code.dataset.lang = lang;
      pre.append(code);
      put(pre, start);
      continue;
    }

    if (!line.trim()) { i++; continue; }

    // ── 折叠块 <details><summary>…</summary>…</details>
    //
    // 模型（ChatGPT 也是）常用这个写法放练习答案。这里只认这两个标签，
    // 其它 HTML 仍然按原文转义 —— 这是安全底线，不是格式偏好。
    // 没有闭合标签时**不消费**：流式回答可能只是还没写完，先按普通段落
    // 显示，避免把后半段全吞进折叠区。
    const detailsMatch = line.match(RE_DETAILS);
    if (detailsMatch) {
      let end = i + 1;
      while (end < lines.length && !RE_DETAILS_END.test(lines[end])) end++;
      if (end < lines.length) {
        const open = /\bopen\b/i.test(line);
        const inlineSummary = (detailsMatch[1] || '').trim();
        const inner = lines.slice(i + 1, end).join('\n');
        const sm = inlineSummary
          ? null : inner.match(/^\s*<summary>([\s\S]*?)<\/summary>\s*/i);
        const summaryText = inlineSummary || (sm ? sm[1].trim() : '');
        const bodyText = sm ? inner.slice(sm[0].length) : inner;
        const innerStart = i + 1 < lines.length
          ? offs[i + 1] : offs[i] + line.length + 1;
        const shift = innerStart + (sm ? sm[0].length : 0);

        const det = document.createElement('details');
        det.className = 'md-details';
        det.open = open;
        const sum = document.createElement('summary');
        sum.className = 'md-details__summary';
        sum.innerHTML = inlineHtml(summaryText || '…', { math: true });
        det.append(sum);

        const body = document.createElement('div');
        body.className = 'md-details__body';
        const innerFrag = renderMarkdown(bodyText);
        // 递归渲染出来的 data-off 是相对 bodyText 的，换回整条消息的
        // 偏移，否则进度条和标注锚点会停在这个块的开头。
        //
        // data-sub 必须**剥掉**：内层又从 0 开始编号，会和外面真正的块级
        // 段落重名（`uuid:0.1` 被内层第 1 段覆盖）。折叠块整体由外层
        // <details data-sub> 代表，内层不需要自己的锚点编号。
        innerFrag.querySelectorAll('[data-off]').forEach((el) => {
          el.dataset.off = String((Number(el.dataset.off) || 0) + shift);
        });
        innerFrag.querySelectorAll('[data-sub]').forEach((el) => {
          el.removeAttribute('data-sub');
        });
        body.append(innerFrag);
        det.append(body);
        put(det, start);
        i = end + 1;
        continue;
      }
    }

    // ── ChatGPT 组件 DSL（GenUI / DIL）────────────────────────────
    //
    // 只在**行首**是已知组件/控制块时进来。解析失败就**不消费**，继续
    // 走原来的段落逻辑 —— 整段按原文转义显示，内容永远不丢。
    // 解析成功的块整体交给 genui.js：它负责状态、表达式与组件 DOM。
    if (isWidgetStart(line)) {
      const rest = lines.slice(i).join('\n');
      const hit = cachedWidget(rest);
      if (hit.ok) {
        const node = renderWidget(hit, {
          source: rest.slice(0, hit.consumed).trim(),
          renderMarkdown,
          renderInline: (s) => inlineHtml(s, { math: true }),
          richBox,
        });
        if (node) {
          node.dataset.widget = '1';
          put(node, start);
          // consumed 是按字符算的；换算成行数。
          // 组件后面有空白行时，parse() 会把这些换行一起 consume 掉；
          // 但消息**最后**一个组件后面没有换行，consumed 就停在 </box>
          // 的末尾 —— 此时必须把最后一行也算进去，否则 </box> 会被
          // 当成下一行正文再渲染一次。
          let nl = 0;
          for (let k = 0; k < hit.consumed; k++) {
            if (rest[k] === '\n') nl++;
          }
          const endsWithNewline = hit.consumed > 0
            && rest[hit.consumed - 1] === '\n';
          i = start + nl + (endsWithNewline ? 0 : 1);
          continue;
        }
      }
    }

    // ── 数学块 $$…$$（可以跨行）
    //
    // 整块的公式单独成段，而不是塞进段落里：display 模式的积分号、
    // 分式比正文高得多，混在 <p> 里会把行距撑坏。
    if (RE_MATH.test(line)) {
      let body = line.replace(/^\s*\$\$/, '');
      let rest = '';               // 同一行 `$$…$$` 后面跟着的文字
      i++;
      if (body.includes('$$')) {
        const end = body.indexOf('$$');
        rest = body.slice(end + 2).trim();
        body = body.slice(0, end);
      } else {
        while (i < lines.length) {
          const next = lines[i++];
          const end = next.indexOf('$$');
          if (end >= 0) {
            body += '\n' + next.slice(0, end);
            break;
          }
          body += '\n' + next;
        }
      }
      const div = document.createElement('div');
      div.className = 'md-math md-math--display';
      const html = mathHtml(body.trim(), true);
      if (html) {
        div.innerHTML = html;
      } else {
        // KaTeX 没加载或公式有错：原文照样显示，不吞内容。
        div.textContent = body.trim();
        div.classList.add('md-math--raw');
      }
      put(div, start);
      // `$$…$$ 后面的半句话` —— 不能丢。单独渲染成一个段落，
      // 紧跟在公式后面。
      if (rest) {
        const p = document.createElement('p');
        p.className = 'md-p';
        p.innerHTML = inlineHtml(rest, { math: true });
        put(p, start);
      }
      continue;
    }

    // ── 数学块 \[…\]（LaTeX 原生的行间公式写法，豆包/很多编辑器都用）
    //
    // 和上面的 $$…$$ 是同一件事，只是定界符不同。做成两个分支而不是
    // 先做字符串替换：替换会把代码块里的 \[ 也改掉。
    if (RE_MATH_BRACKET.test(line)) {
      let body = line.replace(/^\s*\\\[/, '');
      let rest = '';
      i++;
      if (body.includes('\\]')) {
        const end = body.indexOf('\\]');
        rest = body.slice(end + 2).trim();
        body = body.slice(0, end);
      } else {
        while (i < lines.length) {
          const next = lines[i++];
          const end = next.indexOf('\\]');
          if (end >= 0) {
            body += '\n' + next.slice(0, end);
            break;
          }
          body += '\n' + next;
        }
      }
      const div = document.createElement('div');
      div.className = 'md-math md-math--display';
      const html = mathHtml(body.trim(), true);
      if (html) {
        div.innerHTML = html;
      } else {
        div.textContent = body.trim();
        div.classList.add('md-math--raw');
      }
      put(div, start);
      if (rest) {
        const p = document.createElement('p');
        p.className = 'md-p';
        p.innerHTML = inlineHtml(rest, { math: true });
        put(p, start);
      }
      continue;
    }

    // ── 分隔线
    if (RE_HR.test(line)) {
      i++;
      put(document.createElement('hr'), start).className = 'md-hr';
      continue;
    }

    // ── 标题（降两级：书的 h1/h2 归章节，正文里的 # 从 h3 起）
    const h = line.match(RE_HEAD);
    if (h) {
      const lvl = Math.min(6, h[1].length + 2);
      const node = document.createElement('h' + lvl);
      node.className = 'md-h';
      node.innerHTML = inlineHtml(h[2], { math: true });
      put(node, start);
      i++;
      continue;
    }

    // ── 引用
    if (RE_QUOTE.test(line)) {
      const buf = [];
      while (i < lines.length && RE_QUOTE.test(lines[i])) {
        buf.push(lines[i++].replace(/^\s*>\s?/, ''));
      }
      // `> [!paid]` / `> [!note]`：引用块的开头是提示类型。
      // 去掉标记行，换成带底色的提示框；标记本身不会显示在正文里。
      let kind = '';
      const marker = buf[0] && buf[0].match(/^\[!(paid|note)\]\s*/);
      if (marker) {
        kind = marker[1];
        buf[0] = buf[0].slice(marker[0].length);
        if (!buf[0]) buf.shift();
      }
      const q = document.createElement('blockquote');
      q.className = 'md-quote' + (kind ? ' md-callout md-callout--' + kind : '');
      q.innerHTML = inlineHtml(buf.join('\n'), { math: true }).replace(/\n/g, '<br>');
      put(q, start);
      continue;
    }

    // ── 表格（当前行是 |...|，且下一行是 |---|---| 分隔行）
    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) rows.push(lines[i++]);
      put(table(rows), start);
      continue;
    }

    // ── 列表（含任务清单 - [ ] / - [x]）
    //
    // 任务清单在正文里是**只读快照**：复选框 disabled。真正可勾选的
    // 状态在辅导模式的计划面板里，两处不能打架。
    if (RE_LIST.test(line)) {
      const ordered = /^\s*\d+\./.test(line);
      const list = document.createElement(ordered ? 'ol' : 'ul');
      list.className = 'md-list';
      let hasTask = false;
      while (i < lines.length && RE_LIST.test(lines[i])) {
        const raw = lines[i++];
        const tm = raw.match(/^\s*[-*+]\s+\[([ xX])\]\s+([\s\S]*)$/);
        const li = document.createElement('li');
        if (tm) {
          hasTask = true;
          const done = tm[1].toLowerCase() === 'x';
          li.className = 'md-task' + (done ? ' is-done' : '');
          const cb = document.createElement('input');
          cb.type = 'checkbox';
          cb.checked = done;
          cb.disabled = true;
          cb.tabIndex = -1;
          cb.setAttribute('aria-label', done ? 'done' : 'todo');
          const txt = document.createElement('span');
          txt.innerHTML = inlineHtml(tm[2], { math: true });
          li.append(cb, txt);
        } else {
          li.innerHTML = inlineHtml(raw.replace(RE_LIST, ''), { math: true });
        }
        list.append(li);
      }
      if (hasTask) list.classList.add('md-tasklist');
      put(list, start);
      continue;
    }

    // ── 普通段落（吃到空行或下一个结构标记为止）
    const buf = [line];
    i++;
    while (
      i < lines.length && lines[i].trim() &&
      !RE_FENCE.test(lines[i]) && !RE_HEAD.test(lines[i]) &&
      !RE_QUOTE.test(lines[i]) && !RE_LIST.test(lines[i]) &&
      !RE_HR.test(lines[i]) && !RE_MATH.test(lines[i]) &&
      !RE_MATH_BRACKET.test(lines[i]) && !isWidgetStart(lines[i]) &&
      !/^\s*\|/.test(lines[i])
    ) {
      buf.push(lines[i++]);
    }
    const p = document.createElement('p');
    p.className = 'md-p';
    p.innerHTML = inlineHtml(buf.join('\n'), { math: true }).replace(/\n/g, '<br>');
    put(p, start);
  }

  return frag;
}
