/* 批注清单页（⑤）。
 *
 * 三个范围：全书架 / 单个分组 / 单本书。顶部范围切换，左侧是导航：
 *   · 按顺序 —— 分组 → 书 → 章（真正的文档位置序，不是创建时间）；
 *   · 按分类 —— 重要 / 待办 / 疑问 / 素材 / 问 AI。
 *
 * 数据由 /api/annotations/catalog 一次给出：每条标注已经换算好
 * 「哪本书、哪一章、文档里的第几个块」（order 键），前端只负责
 * 过滤、分组和渲染。点一条 → 关掉本页，打开那本书并跳到标注处。
 *
 * 入口在左栏底部的「☰ 批注清单」。
 */

import { t } from './i18n.js?v=5';
import { KINDS, displayFromBlock } from './marks.js?v=59';
import { renderMarkdown, inlineHtml, linksOnlyHtml } from './md.js?v=55';

const KIND_THREAD = 'thread';

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function kindOf(a) {
  return a.kind === 'thread' ? KIND_THREAD : a.color;
}

function kindMark(key) {
  if (key === KIND_THREAD) return '💬';
  const k = KINDS.find((x) => x.key === key);
  return k ? k.mark : '•';
}

function kindLabel(key) {
  if (key === KIND_THREAD) return t('main.tabThread');
  const k = KINDS.find((x) => x.key === key);
  return k ? k.label : key;
}

/** order: [组序, 书序, 单元序, 段序号, 偏移, 类型] */
function cmpOrder(a, b) {
  const x = a.order || [];
  const y = b.order || [];
  const n = Math.max(x.length, y.length);
  for (let i = 0; i < n; i += 1) {
    const d = (x[i] || 0) - (y[i] || 0);
    if (d) return d;
  }
  return 0;
}

//: 上次看的位置。存在 localStorage 里，刷新页面也能接着看。
const VIEW_KEY = 'acb.catalogView';
const VALID_KINDS = new Set([...KINDS.map((k) => k.key), KIND_THREAD]);

function readView() {
  try {
    const raw = localStorage.getItem(VIEW_KEY);
    if (!raw) return null;
    const view = JSON.parse(raw);
    return view && typeof view === 'object' ? view : null;
  } catch (_) {
    return null;                       // 隐私模式 / 手改坏了：当作没记录
  }
}

function writeView(view) {
  try {
    localStorage.setItem(VIEW_KEY, JSON.stringify(view));
  } catch (_) {
    /* 记住位置不是关键功能，存不进去也不影响使用 */
  }
}

/**
 * 把上次看的位置变成一个合法的初始状态。
 *
 * 分组被删了就退回「全书架」并从顶部开始 —— 恢复一个已经不存在的
 * 分组只会让人看到空列表。书被删了暂时保留（可能只是这本书没标注），
 * 用户看到空列表可以自己切范围。
 */
function restoreView(saved, currentBook, groups) {
  const fallback = {
    scope: currentBook ? 'book' : 'shelf',
    target: currentBook ? currentBook.id : '',
    book: currentBook,
    sort: 'order',
    kind: null,
    chapter: null,
    listScroll: 0,
    navScroll: 0,
  };
  if (!saved) return fallback;

  const view = {
    scope: ['shelf', 'group', 'book'].includes(saved.scope)
      ? saved.scope : 'shelf',
    target: typeof saved.target === 'string' ? saved.target : '',
    book: saved.book && saved.book.id
      ? { id: String(saved.book.id), title: String(saved.book.title || '') }
      : null,
    sort: saved.sort === 'kind' ? 'kind' : 'order',
    kind: VALID_KINDS.has(saved.kind) ? saved.kind : null,
    chapter: Number.isInteger(saved.chapter) ? saved.chapter : null,
    listScroll: Number(saved.listScroll) || 0,
    navScroll: Number(saved.navScroll) || 0,
  };
  if (view.sort !== 'kind') view.kind = null;
  if (view.scope === 'group'
      && !groups.some((g) => g.id === view.target)) {
    return fallback;
  }
  if (view.scope === 'book' && !view.book) return fallback;
  if (view.scope === 'book') view.target = view.book.id;
  return view;
}

/**
 * 给老标注补「给人看的摘录」。
 *
 * 2026-12-03 之前存的标注只有 `quote.exact` —— 那是 `textContent`，
 * 一段带公式的选区内含 KaTeX 的 MathML 副本 + 原始 TeX + 视觉版三份，
 * 直接渲染就是一屏反斜杠。阅读页打开书时会补 `quote.display`，但批注
 * 清单是跨书的，用户不会为了看清单逐本打开。
 *
 * 所以后端把缺 display 的那几段的**原始 Markdown** 一起送来；这里用和
 * 阅读页相同的渲染路径（AI 正文走 renderMarkdown，人话走 linksOnlyHtml）
 * 造一个离屏单元，再按锚点切出干净摘录。只在内存里补，不改用户数据 ——
 * 下次打开那本书时阅读页仍会按原逻辑落盘。
 */
function repairDisplays(data) {
  const texts = data.block_texts || {};
  const units = new Map();          // block_key → 渲染好的离屏单元
  for (const a of data.annotations || []) {
    if (!a.block_key || (a.quote && a.quote.display)) continue;
    if (!(a.block_key in texts)) continue;
    const src = texts[a.block_key];
    let unit = units.get(a.block_key);
    if (unit === undefined) {
      unit = null;
      // 只有正文单元在阅读页里是由 Markdown 生成的；事件卡 / 页面图等
      // 的 DOM 另有结构，偏移口径对不上，宁可直接保留 exact。
      if (a.block_placement === 'prose') {
        unit = document.createElement('div');
        if (a.block_role === 'human') {
          const p = document.createElement('p');
          p.className = 'p p--human';
          p.innerHTML = linksOnlyHtml(src);
          unit.append(p);
        } else {
          unit.append(renderMarkdown(src));
        }
      }
      units.set(a.block_key, unit);
    }
    if (!unit) continue;
    const disp = displayFromBlock(unit, a.anchor, a.offset, a.length);
    if (disp) {
      a.quote = a.quote || {};
      a.quote.display = disp;
    }
  }
}

/**
 * 打开清单页。
 *
 * options:
 *   currentBookId/currentBookTitle  当前打开的书（没有就传空）
 *   groups                          [{id,title}]，用来填「分组」下拉框
 *   onOpen(item)                    点一条标注时调用（通常是跳书）
 *
 * 再次打开时恢复上次的范围/排序/筛选和滚动位置 —— 从清单跳进书里，
 * 回头还能接着看原来那一屏。
 */
export function openAnnCatalog({
  currentBookId = '', currentBookTitle = '', groups = [], onOpen = null,
} = {}) {
  return new Promise((resolve) => {
    const currentBook = currentBookId
      ? { id: currentBookId, title: currentBookTitle }
      : null;
    const restored = restoreView(readView(), currentBook, groups);
    const state = {
      scope: restored.scope,
      target: restored.target,
      // 「单本书」记住上次选过的那本；没选过就用当前打开的书，
      // 这样从书里打开清单时下拉默认落在正在读的这本上。
      book: restored.book || currentBook,
      sort: restored.sort,
      kind: restored.kind,
      chapter: restored.chapter,
      data: null,
      busy: false,
    };
    // 第一次渲染完成后恢复滚动位置；之后的重渲染不再动它。
    let pendingScroll = {
      list: restored.listScroll,
      nav: restored.navScroll,
    };

    const overlay = el('div', 'cat');
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');

    const head = el('header', 'cat__head');
    const back = el('button', 'cat__back', t('catalog.back'));
    back.type = 'button';
    const title = el('h1', 'cat__title', t('catalog.title'));
    const scopeBox = el('div', 'cat__scopes');
    const sortBox = el('div', 'cat__sorts');
    head.append(back, title, scopeBox, sortBox);

    const body = el('div', 'cat__body');
    const nav = el('aside', 'cat__nav');
    const list = el('main', 'cat__list');
    body.append(nav, list);
    overlay.append(head, body);
    document.body.append(overlay);

    const previous = document.activeElement;
    let settled = false;

    /** 记住当前视图。`withScroll` 只在关闭时用 —— 换范围/排序时滚动要归零。 */
    const persistView = (withScroll) => {
      writeView({
        scope: state.scope,
        target: state.target,
        book: state.book,
        sort: state.sort,
        kind: state.kind,
        chapter: state.chapter,
        listScroll: withScroll ? (list.scrollTop || 0) : 0,
        navScroll: withScroll ? (nav.scrollTop || 0) : 0,
      });
    };

    const done = () => {
      if (settled) return;
      settled = true;
      // 在移除 DOM **之前**读滚动位置 —— 节点没了就读不到了。
      persistView(true);
      document.removeEventListener('keydown', onKey, true);
      overlay.remove();
      if (previous && typeof previous.focus === 'function') previous.focus();
      resolve();
    };
    const onKey = (ev) => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        done();
      }
    };
    document.addEventListener('keydown', onKey, true);

    back.addEventListener('click', done);

    const setScope = (scope, target = '') => {
      state.scope = scope;
      state.target = target;
      state.chapter = null;
      state.kind = null;
      // 先清掉旧数据：新范围还在请求时，列表里不能还留着上一个范围的卡片
      // —— 否则用户点到的是一条「界面已经换了、数据还没换」的旧标注。
      state.data = null;
      // 换了范围就从新列表的顶部开始，别把上一个范围的滚动位置带过来。
      pendingScroll = { list: 0, nav: 0 };
      persistView(false);
      void load();
    };

    const renderScopes = () => {
      scopeBox.replaceChildren();
      const shelf = el('button', 'cat__tab', t('catalog.scopeShelf'));
      shelf.type = 'button';
      shelf.classList.toggle('is-on', state.scope === 'shelf');
      shelf.addEventListener('click', () => setScope('shelf'));
      scopeBox.append(shelf);

      const sel = document.createElement('select');
      sel.className = 'cat__select';
      sel.setAttribute('aria-label', t('catalog.scopeGroup'));
      const ph = document.createElement('option');
      ph.value = '';
      ph.textContent = t('catalog.scopeGroup');
      sel.append(ph);
      for (const g of groups) {
        const o = document.createElement('option');
        o.value = g.id;
        o.textContent = g.title;
        sel.append(o);
      }
      sel.value = state.scope === 'group' ? state.target : '';
      sel.addEventListener('change', () => {
        if (!sel.value) return;
        setScope('group', sel.value);
      });
      scopeBox.append(sel);

      // 「单本书」范围：真正的下拉选择器，按分组列出所有书。
      // 以前这里是一个只指向「当前打开的那本」的按钮 —— 长得像下拉，
      // 点下去却不能挑别的书，用户根本选不了具体是哪本。
      const bookSel = document.createElement('select');
      bookSel.className = 'cat__select cat__select--book';
      bookSel.setAttribute('aria-label', t('catalog.scopeBook'));
      const bookPh = document.createElement('option');
      bookPh.value = '';
      bookPh.textContent = t('catalog.scopeBookPick');
      bookSel.append(bookPh);
      const bookById = new Map();
      for (const g of groups) {
        const books = Array.isArray(g.books) ? g.books : [];
        if (!books.length) continue;
        const og = document.createElement('optgroup');
        og.label = g.title || '';
        for (const b of books) {
          if (!b || !b.id) continue;
          const o = document.createElement('option');
          o.value = b.id;
          o.textContent = b.title || '';
          og.append(o);
          bookById.set(b.id, { book_id: b.id, title: b.title || '' });
        }
        if (og.children.length) bookSel.append(og);
      }
      bookSel.value = state.scope === 'book' && bookById.has(state.target)
        ? state.target : '';
      bookSel.addEventListener('change', () => {
        const hit = bookById.get(bookSel.value);
        if (hit) { selectBook(hit); return; }
        if (!bookSel.value) setScope('shelf');   // 选回占位项 = 全书架
      });
      scopeBox.append(bookSel);
    };

    const renderSorts = () => {
      sortBox.replaceChildren();
      for (const [key, label] of [['order', t('catalog.sortOrder')],
                                  ['kind', t('catalog.sortKind')]]) {
        const b = el('button', 'cat__tab', label);
        b.type = 'button';
        b.classList.toggle('is-on', state.sort === key);
        b.addEventListener('click', () => {
          state.sort = key;
          if (key === 'order') state.kind = null;
          state.chapter = null;
          render();
          list.scrollTop = 0;
          persistView(false);
        });
        sortBox.append(b);
      }
    };

    const counts = (rows) => {
      const out = new Map();
      for (const a of rows) {
        const k = kindOf(a);
        out.set(k, (out.get(k) || 0) + 1);
      }
      return out;
    };

    const navRow = (label, count, onClick, { mark = '', on = false } = {}) => {
      const b = el('button', 'cat__navrow' + (on ? ' is-on' : ''));
      b.type = 'button';
      if (mark) b.append(el('i', 'cat__navmark', mark));
      b.append(el('span', 'cat__navtext', label));
      b.append(el('span', 'cat__navcount', String(count)));
      if (onClick) b.addEventListener('click', onClick);
      else b.disabled = true;
      return b;
    };

    const renderNav = () => {
      nav.replaceChildren();
      const rows = state.data.annotations;
      if (state.sort === 'kind') {
        const c = counts(rows);
        const keys = [...KINDS.map((k) => k.key), KIND_THREAD];
        for (const key of keys) {
          const n = c.get(key) || 0;
          nav.append(navRow(kindLabel(key), n, n ? () => {
            state.kind = state.kind === key ? null : key;
            render();
            list.scrollTop = 0;
            persistView(false);
          } : null, {
            mark: kindMark(key),
            on: state.kind === key,
          }));
        }
        nav.append(el('div', 'cat__navhint', t('catalog.kindHint')));
        return;
      }

      if (state.scope === 'shelf') {
        // 全书架：分组 → 书。只列有标注的。
        const byGroup = new Map();
        for (const b of state.data.books) {
          if (!byGroup.has(b.group_id)) {
            byGroup.set(b.group_id, {
              id: b.group_id, title: b.group_title, books: [], count: 0,
            });
          }
          const g = byGroup.get(b.group_id);
          g.books.push(b);
          g.count += b.count;
        }
        for (const g of byGroup.values()) {
          nav.append(navRow(g.title, g.count, () => setScope('group', g.id)));
          for (const b of g.books) {
            nav.append(navRow(b.title, b.count,
              () => selectBook(b), { mark: '·' }));
          }
        }
      } else if (state.scope === 'group') {
        for (const b of state.data.books) {
          nav.append(navRow(b.title, b.count, () => selectBook(b)));
        }
      } else if (state.scope === 'book') {
        const b = state.data.books.find((x) => x.book_id === state.target);
        if (b) {
          for (const ch of b.chapters) {
            nav.append(navRow(ch.title, ch.count, () => {
              state.chapter = state.chapter === ch.index ? null : ch.index;
              render();
              list.scrollTop = 0;
              persistView(false);
            }, { on: state.chapter === ch.index }));
          }
        }
      }
    };

    const selectBook = (b) => {
      state.book = { id: b.book_id, title: b.title };
      setScope('book', b.book_id);
    };

    /** 卡片的上半部分：位置、原文、批注预览。高亮和问 AI 共用。 */
    const cardHead = (a, host) => {
      const top = el('div', 'cat__cardtop');
      top.append(el('i', 'cat__mark', kindMark(kindOf(a))));
      const where = [a.book_title, a.chapter_title]
        .filter(Boolean).join(' · ');
      top.append(el('span', 'cat__where', where));
      if (a.demo) top.append(el('span', 'cat__tag', t('main.demoTag')));
      const msgs = a.messages || [];
      const asks = msgs.filter((m) => m.role === 'user');
      if (a.kind === 'thread' && asks.length) {
        top.append(el('span', 'cat__tag',
          t('main.asksCount', { n: asks.length })));
      }
      host.append(top);

      // 原文用**它自己原来的标注样式**（四档底色/下划线、问 AI 的点线），
      // 和书里看到的是同一套视觉，扫一眼就知道这条是什么类型。
      const quote = el('div', 'cat__quote');
      // display 是给人看的文本（公式为 $TeX$）；老标注没有它时退回 exact。
      const exact = (a.quote && (a.quote.display || a.quote.exact)) || '';
      if (exact) {
        const mark = document.createElement('mark');
        mark.className = a.kind === 'thread'
          ? 'hl hl--thread'
          : `hl hl--${a.color || 'important'}`;
        // 摘录里可能有 \(...\) / $...$：用 inlineHtml 只解释行内语法，
        // 既渲染公式，也不会把用户写的字重新排版成整段 Markdown。
        mark.innerHTML = inlineHtml(exact, { math: true });
        quote.append(mark);
      } else {
        quote.textContent = t('main.quoteLost');
      }
      host.append(quote);

      const lastQ = asks[asks.length - 1];
      const note = a.kind === 'thread'
        ? (lastQ ? t('main.questionPreview', { text: lastQ.text })
                 : t('main.emptyThread'))
        : a.body;
      if (note) {
        const noteEl = el('div', 'cat__note');
        noteEl.innerHTML = inlineHtml(note, { math: true });
        host.append(noteEl);
      }
      return asks;
    };

    /** 问 AI 的条目：点一下在原位展开完整问答，不跳走。 */
    const threadCard = (a) => {
      const wrap = el('div', 'cat__card is-thread');
      const main = el('button', 'cat__cardmain');
      main.type = 'button';
      main.setAttribute('aria-expanded', 'false');
      cardHead(a, main);

      const hint = el('div', 'cat__expand', t('catalog.expandThread'));
      main.append(hint);

      const panel = el('div', 'cat__thread');
      panel.hidden = true;
      let built = false;

      const build = () => {
        if (built) return;
        built = true;
        const msgs = a.messages || [];
        if (!msgs.length) {
          panel.append(el('div', 'cat__threadempty', t('main.emptyThread')));
        }
        for (const m of msgs) {
          const row = el('div', 'cat__msg '
            + (m.role === 'user' ? 'cat__msg--me' : 'cat__msg--ai'));
          row.append(el('div', 'cat__who',
            m.role === 'user' ? t('catalog.you') : t('catalog.ai')));
          if (m.quote) {
            const reply = el('div', 'cat__replyto');
            reply.innerHTML = inlineHtml(m.quote, { math: true });
            row.append(reply);
          }
          const body = el('div', 'cat__msgbody');
          if (m.role === 'user') {
            // 读者自己的话仍按原样排，但允许公式和链接；inlineHtml
            // 先转义再解释，不会把 <script> 当 HTML。
            body.innerHTML = inlineHtml(m.text || '', { math: true });
          } else {
            body.classList.add('cat__msgbody--md');
            body.append(renderMarkdown(m.text || ''));
          }
          row.append(body);
          panel.append(row);
        }
        const open = el('button', 'cat__open', t('catalog.openSource'));
        open.type = 'button';
        open.addEventListener('click', (ev) => {
          ev.stopPropagation();
          done();
          if (typeof onOpen === 'function') onOpen(a);
        });
        panel.append(open);
      };

      main.addEventListener('click', () => {
        const willOpen = panel.hidden;
        if (willOpen) build();
        panel.hidden = !willOpen;
        main.setAttribute('aria-expanded', String(willOpen));
        hint.textContent = willOpen
          ? t('catalog.collapseThread')
          : t('catalog.expandThread');
      });

      wrap.append(main, panel);
      return wrap;
    };

    const card = (a) => {
      if (a.kind === 'thread') return threadCard(a);

      const btn = el('button', 'cat__card');
      btn.type = 'button';
      cardHead(a, btn);
      btn.title = t('catalog.openHint');
      btn.addEventListener('click', () => {
        done();
        if (typeof onOpen === 'function') onOpen(a);
      });
      return btn;
    };

    const renderList = () => {
      list.replaceChildren();
      const headLine = el('div', 'cat__listhead');
      const scopeName = state.scope === 'shelf'
        ? t('catalog.scopeShelf')
        : state.scope === 'group'
          ? (groups.find((g) => g.id === state.target)?.title
              || t('catalog.scopeGroup'))
          : (state.book ? state.book.title : t('catalog.scopeBook'));
      headLine.append(el('span', 'cat__listtitle', scopeName));
      list.append(headLine);

      let rows = state.data.annotations;
      if (state.kind) rows = rows.filter((a) => kindOf(a) === state.kind);
      if (state.chapter !== null) {
        rows = rows.filter((a) => a.chapter_index === state.chapter);
      }
      rows = [...rows].sort(cmpOrder);

      if (!rows.length) {
        list.append(el('div', 'cat__empty', t('catalog.empty')));
        return;
      }

      if (state.sort === 'kind' && !state.kind) {
        // 分类视图下没选具体一类：按类分段列出
        const keys = [...KINDS.map((k) => k.key), KIND_THREAD];
        for (const key of keys) {
          const part = rows.filter((a) => kindOf(a) === key);
          if (!part.length) continue;
          list.append(el('div', 'cat__section',
            `${kindMark(key)} ${kindLabel(key)} · ${part.length}`));
          for (const a of part) list.append(card(a));
        }
        return;
      }
      const frag = document.createDocumentFragment();
      for (const a of rows) frag.append(card(a));
      list.append(frag);
    };

    const render = () => {
      renderScopes();
      renderSorts();
      if (!state.data) {
        nav.replaceChildren();
        list.replaceChildren(
          el('div', 'cat__empty', state.busy ? t('catalog.loading')
                                              : t('catalog.empty')));
        return;
      }
      renderNav();
      renderList();
    };

    async function load() {
      state.busy = true;
      render();
      const q = new URLSearchParams({
        scope: state.scope,
        target: state.target || '',
      });
      try {
        const res = await fetch('/api/annotations/catalog?' + q.toString());
        const data = await res.json();
        if (!res.ok || data.error) {
          throw new Error(data.error || `HTTP ${res.status}`);
        }
        state.data = data;
        repairDisplays(data);
      } catch (e) {
        state.data = null;
        list.replaceChildren(
          el('div', 'cat__empty', t('catalog.loadFailed', {
            msg: e && e.message ? e.message : String(e),
          })));
        state.busy = false;
        return;
      }
      state.busy = false;
      render();
      if (pendingScroll) {
        // 内容已经进 DOM，这里设 scrollTop 才会被保留。
        if (pendingScroll.list) list.scrollTop = pendingScroll.list;
        if (pendingScroll.nav) nav.scrollTop = pendingScroll.nav;
        pendingScroll = null;
      }
    }

    render();
    void load();
  });
}
