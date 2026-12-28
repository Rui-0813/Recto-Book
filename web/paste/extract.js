/* 书签脚本的正文 —— 在豆包/Kimi/ChatGPT 的页面里跑，把对话抓成结构化的消息。
 *
 * ChatGPT 页面的结构和豆包不同：消息节点带 data-message-author-role，
 * 公式是 KaTeX（LaTeX 在 annotation 里），地址 /c/<uuid> 里的 UUID
 * 和导出文件里的对话 id 相同 —— 都发给后端，才能认出「这本已经导入过」。
 *
 * 为什么是「书签」而不是抓链接
 * ----------------------------
 * 豆包的分享链接背后是登录态接口（实测 `/thread/share/info` 返回
 * login invalid），从应用里去抓等于让用户交出账号 cookie。而在页面里
 * 跑一段脚本，什么都不用交：DOM 就摊在眼前。
 *
 * 为什么粘贴纯文本不够（2026-10-24 的真实样本）
 * ---------------------------------------------
 *   1. 分成两栏的对话，复制成纯文本后**没有说话人标记**，切不开；
 *   2. 公式是 KaTeX 渲染出来的，复制后变成 ``f(x)= \n⎩\n⎨\n⎧``；
 *   3. 长对话是虚拟滚动，没渲染的消息根本复制不到。
 * 而 DOM 里三样都在：节点分开、``copy-text`` 属性存着原始 LaTeX、
 * 滚动就能把没渲染的加载出来。
 *
 * 这段脚本由应用注入（见 web/js/bookmark.js），不是 ES 模块：
 * 它要在**别人的页面**里当普通 <script> 跑。
 */

(function () {
  const me = document.currentScript;
  if (!me) return;
  const src = new URL(me.src, location.href);
  const TOKEN = src.searchParams.get('t') || '';
  const PORT = src.port || '80';
  const API = `http://127.0.0.1:${PORT}/api/import/paste`;

  /* 站点适配：ChatGPT 的消息节点 / 角色在别的属性上，其余站点沿用
   * 豆包那套 data-testid="send_message"/"receive_message"。
   * ChatGPT 还会把对话 UUID 放在 /c/<uuid>，和导出文件里的会话 id 是
   * 同一个值 —— 发给后端，就能认出「这本已经用导出文件导入过了」。 */
  const HOST = location.hostname.toLowerCase();
  const SITE = (/(^|\.)chatgpt\.com$/.test(HOST) || HOST === 'chat.openai.com')
    ? 'chatgpt' : 'doubao';

  if (window.__rectoGrabbing) {
    toast('正在抓取中，请稍等…');
    return;
  }
  window.__rectoGrabbing = true;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  /* ── 页面上的小提示条 ─────────────────────────────────────── */

  let pill = null;
  function toast(text, pin) {
    if (!pill) {
      pill = document.createElement('div');
      pill.style.cssText = [
        'position:fixed', 'right:16px', 'bottom:16px', 'z-index:2147483647',
        'background:#1f2937', 'color:#fff', 'font:14px/1.5 system-ui',
        'padding:10px 14px', 'border-radius:10px', 'max-width:360px',
        'box-shadow:0 6px 24px rgba(0,0,0,.25)', 'white-space:pre-wrap',
      ].join(';');
      document.body.appendChild(pill);
    }
    pill.textContent = text;
    pill.style.opacity = '1';
    if (!pin) {
      setTimeout(() => { if (pill) pill.style.opacity = '.35'; }, 2500);
    }
  }

  /* ── 找滚动容器并把它滚完 ─────────────────────────────────── */

  function scrollParent(el) {
    let node = el && el.parentElement;
    while (node && node !== document.body) {
      const s = getComputedStyle(node);
      if (/(auto|scroll)/.test(s.overflowY) && node.scrollHeight > node.clientHeight + 20) {
        return node;
      }
      node = node.parentElement;
    }
    return document.scrollingElement || document.documentElement;
  }

  const messageNodes = () => {
    if (SITE === 'chatgpt') {
      return Array.from(document.querySelectorAll('[data-message-author-role]'))
        .filter((n) => !n.parentElement.closest('[data-message-author-role]'));
    }
    return Array.from(document.querySelectorAll('[data-message-id]'))
      .filter((n) => !n.parentElement.closest('[data-message-id]'));
  };

  async function loadAll() {
    const first = messageNodes()[0];
    if (!first) return;
    const box = scrollParent(first);
    const root = box === document.scrollingElement ? document.documentElement : box;

    // 先往上滚，把历史加载出来
    for (let i = 0; i < 200; i++) {
      const before = messageNodes().length;
      root.scrollTop = Math.max(0, root.scrollTop - root.clientHeight * 0.85);
      toast(`向上加载历史… ${messageNodes().length} 条`, true);
      await sleep(280);
      if (root.scrollTop <= 0 && messageNodes().length === before) break;
    }

    // 再往下滚到底，把之后的消息也加载出来
    for (let i = 0; i < 400; i++) {
      const before = messageNodes().length;
      root.scrollTop += root.clientHeight * 0.8;
      toast(`向下加载… ${messageNodes().length} 条`, true);
      await sleep(320);
      const atBottom = root.scrollTop + root.clientHeight >= root.scrollHeight - 4;
      if (atBottom && messageNodes().length === before) break;
    }
  }

  /* ── 一条消息 → Markdown 文本 ─────────────────────────────── */

  const BLOCK = new Set(['p', 'div', 'li', 'ul', 'ol', 'h1', 'h2', 'h3', 'h4',
    'h5', 'h6', 'pre', 'blockquote', 'table', 'tr', 'td', 'th',
    'section', 'article', 'figure', 'figcaption']);

  function serialize(node, out) {
    if (node.nodeType === 3) {          // 文本节点
      out.push(node.nodeValue);
      return;
    }
    if (node.nodeType !== 1) return;
    const tag = node.tagName.toLowerCase();

    if (tag === 'img') {
      const s = node.getAttribute('src') || '';
      // 用**链接**而不是 ![]() 图片语法：Recto 的 Markdown 渲染器不处理
      // 图片（只认文字和链接），写成 ![]() 会在正文里留下一个孤零零的 "!"。
      // 本地图片、blob:、data: 都拿不到可用的地址，只留一个占位。
      if (/^https?:/i.test(s)) {
        out.push(`\n\n[图片](${s})\n\n`);
      } else {
        out.push('\n\n[图片]\n\n');
      }
      return;
    }
    if (tag === 'br') { out.push('\n'); return; }

    // 豆包把每段公式的**原始 LaTeX** 放在 copy-text 里 —— 这是整件事的关键。
    const copy = node.getAttribute && node.getAttribute('copy-text');
    if (copy) { out.push(copy); return; }

    if (SITE === 'chatgpt') {
      // KaTeX：原始 LaTeX 在 annotation 里，直接取它；不拦的话会把
      // MathML 和渲染出来的 HTML 各抄一遍。
      if (node.classList && node.classList.contains('katex')) {
        const tex = node.querySelector('annotation[encoding="application/x-tex"]');
        if (tex) {
          const latex = (tex.textContent || '').trim();
          const display = !!(node.closest && node.closest('.katex-display'));
          out.push(display ? `\n\n$$\n${latex}\n$$\n\n` : `$${latex}$`);
          return;
        }
      }
      // 代码块整段取走，包成围栏代码块（语法高亮的 span 不往里抄）。
      if (tag === 'pre') {
        const code = node.querySelector('code') || node;
        const m = /language-([\w+#.-]+)/.exec(code.getAttribute('class') || '');
        const src = ((code.innerText != null ? code.innerText : code.textContent) || '')
          .replace(/\n+$/, '');
        out.push('\n\n```' + (m ? m[1] : '') + '\n' + src + '\n```\n\n');
        return;
      }
      if (tag === 'a') {
        const href = node.getAttribute('href') || '';
        if (/^https?:\/\//i.test(href)) {
          out.push('[');
          for (const child of node.childNodes) serialize(child, out);
          out.push(`](${href})`);
          return;
        }
      }
    }

    const block = BLOCK.has(tag);
    if (block) out.push('\n');
    for (const child of node.childNodes) serialize(child, out);
    if (block) out.push('\n');
  }

  function textOf(node) {
    const out = [];
    serialize(node, out);
    return out.join('')
      .replace(/[ \t]+\n/g, '\n')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  function roleOf(node) {
    let a = node;
    for (let i = 0; i < 12 && a; i++) {
      const tid = a.getAttribute && a.getAttribute('data-testid');
      if (tid === 'send_message') return 'human';
      if (tid === 'receive_message') return 'assistant';
      a = a.parentElement;
    }
    return '';
  }

  function chatgptText(node, role) {
    // 助手回答：正文在 .markdown 里；操作按钮栏的文字不能进书。
    // 正文外面的图片（生成图等）另外补上，不能因为没包在 .markdown 里丢掉。
    if (role === 'human') return textOf(node);
    const md = node.querySelector('.markdown');
    if (!md) return textOf(node);
    const out = [textOf(md)];
    for (const img of node.querySelectorAll('img')) {
      if (md.contains(img)) continue;
      const s = img.getAttribute('src') || '';
      out.push(/^https?:/i.test(s) ? `[图片](${s})` : '[图片]');
    }
    return out.filter(Boolean).join('\n\n');
  }

  function collect() {
    const items = [];
    if (SITE === 'chatgpt') {
      for (const node of messageNodes()) {
        const author = (node.getAttribute('data-message-author-role') || '').toLowerCase();
        const role = author === 'user' ? 'human'
          : (author === 'assistant' ? 'assistant' : '');
        if (!role) continue;
        const text = chatgptText(node, role);
        if (!text) continue;
        items.push({ role, text, node });
      }
    } else {
      const seen = new Set();
      for (const node of messageNodes()) {
        const id = node.getAttribute('data-message-id');
        if (!id || seen.has(id)) continue;
        seen.add(id);
        const role = roleOf(node);
        if (!role) continue;
        const body = node.querySelector('[data-testid="message_text_content"]') || node;
        const text = textOf(body);
        if (!text) continue;
        items.push({ id, role, text, node });
      }
    }
    // 滚动过程中 DOM 顺序可能被重排，最后按文档位置排一次
    items.sort((a, b) =>
      a.node.compareDocumentPosition(b.node) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
    return items.map(({ role, text }) => ({ role, text }));
  }

  /* ── 发回去 ───────────────────────────────────────────────── */

  async function main() {
    await loadAll();
    const messages = collect();
    if (!messages.length) {
      toast('没找到对话内容。确认这是对话页面，并且已经登录。');
      return;
    }
    toast(`抓到 ${messages.length} 条，正在写入…`);
    const payload = { messages, source: SITE, filename: location.href };
    if (SITE === 'chatgpt') {
      // /c/<uuid> 里的 UUID 和导出文件里这段对话的 id 是同一个值。
      const m = location.pathname.match(
        /\/c\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i);
      if (m) payload.source_id = m[1];
      const title = (document.title || '').replace(/\s*[-–—|]\s*ChatGPT\s*$/i, '').trim();
      if (title && title.toLowerCase() !== 'chatgpt') payload.title = title;
    }
    try {
      const res = await fetch(API, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Recto-Token': TOKEN,
        },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        toast('写入失败：' + (data.error || res.status));
        return;
      }
      if (data.updated) {
        toast(`已更新《${data.title}》——图片等资源重新导入了，你的划线还在`);
      } else if (data.duplicate) {
        toast(`这本书已经在书架上了（${data.messages} 条消息），内容没有变化`);
      } else {
        toast(`已存入书架：《${data.title}》，${data.messages} 条消息`);
      }
    } catch (e) {
      toast('连不上 Recto。确认应用开着，地址是 ' + API);
    }
  }

  main().finally(() => { window.__rectoGrabbing = false; });
}());
