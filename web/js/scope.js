/* 右栏搜索的「范围筛选」—— 分组 → 书 → 章节 的三级勾选树。
 *
 * 规则（用户 2026-12-27 定）：
 *   · 真正被勾选的**最小单位是章节**（叶子）；
 *   · 分组 / 书：下面所有章节都勾了它才显示勾选；只勾了一部分（按任意
 *     深度）时整行高亮 + 勾选框半选；勾它 = 勾上全部子章节；
 *   · 顶部横向三项「全书架 / 本书 / 本章」不是独立开关，而是**精确匹配**
 *     的汇总：当前勾选的章节**恰好等于**它代表的集合时才显示勾选
 *     （多了、少了都不勾）；点它 = 把范围设成这个集合，再点 = 取消（清空）。
 *
 * 树来自 GET /api/search/scope（和书架同一份缓存）；勾选变化通过 onChange
 * 通知 main.js 重跑当前搜索。
 */

import { t } from './i18n.js?v=5';

const keyOf = (bid, idx) => `${bid}|${idx}`;

/** 集合严格相等。 */
function eqSet(a, b) {
  if (!a || !b || a.size !== b.size) return false;
  for (const x of a) if (!b.has(x)) return false;
  return true;
}

/** [0,1,2,5,7,8] → "0-2,5,7-8"（和 api.parse_search_scope 对应）。 */
function rangesOf(idxs) {
  const out = [];
  let start = idxs[0];
  let prev = idxs[0];
  for (let i = 1; i < idxs.length; i++) {
    if (idxs[i] === prev + 1) { prev = idxs[i]; continue; }
    out.push(start === prev ? `${start}` : `${start}-${prev}`);
    start = prev = idxs[i];
  }
  out.push(start === prev ? `${start}` : `${start}-${prev}`);
  return out.join(',');
}

export function installSearchScope({ button, panel, getContext, onChange }) {
  let tree = null;             // {groups:[{id,title,books:[{id,title,chapters}]}]}
  let checked = null;          // Set<leafKey>；null = 还没拿到树（视为全选）
  let universe = new Set();    // 树里所有章节叶子的 key
  let bookLeaves = new Map();  // 书 id → Set<leafKey>
  let groupLeaves = new Map(); // 分组 id → Set<leafKey>
  let expanded = new Set();    // 展开的节点：'g:<gid>' / 'b:<bid>'
  let open = false;
  let loading = false;
  let loadError = '';
  let fetchSeq = 0;
  let lastCtxSig = '';

  /** 把后端返回的树换进来，顺便建好「父 → 叶子集合」索引。 */
  function setTree(next) {
    tree = next && Array.isArray(next.groups) ? next : { groups: [] };
    universe = new Set();
    bookLeaves = new Map();
    groupLeaves = new Map();
    for (const g of tree.groups) {
      const gset = new Set();
      for (const b of (g.books || [])) {
        const bset = new Set();
        for (const c of (b.chapters || [])) {
          const k = keyOf(b.id, c.index);
          bset.add(k);
          universe.add(k);
          gset.add(k);
        }
        bookLeaves.set(b.id, bset);
      }
      groupLeaves.set(g.id, gset);
    }
  }

  /** 换树时保留用户的勾选：原来全选 → 新书/新章也默认勾上；
   *  原来只勾了一部分 → 保留还存在的那些，新出现的默认不勾。 */
  function reconcile(next) {
    const oldUniverse = universe;
    const oldChecked = checked;
    setTree(next);
    if (oldChecked === null) {
      checked = new Set(universe);
      return;
    }
    const wasAll = oldUniverse.size === 0 || eqSet(oldChecked, oldUniverse);
    const nextSet = new Set();
    for (const k of oldChecked) if (universe.has(k)) nextSet.add(k);
    if (wasAll) for (const k of universe) nextSet.add(k);
    checked = nextSet;
  }

  function context(known) {
    let c = known || null;
    if (!c) {
      try { c = getContext ? getContext() : null; } catch (_) { c = null; }
    }
    const bookId = String((c && c.bookId) || '');
    const chapter = (c && Number.isInteger(c.chapter)) ? c.chapter : -1;
    return { bookId, chapter };
  }

  function bookSetOf(bid) {
    const set = bid ? bookLeaves.get(bid) : null;
    return set && set.size ? set : null;
  }

  function currentLeafKey() {
    const { bookId, chapter } = context();
    if (!bookId || chapter < 0) return '';
    const set = bookLeaves.get(bookId);
    if (!set) return '';
    const k = keyOf(bookId, chapter);
    return set.has(k) ? k : '';
  }

  function isAll() {
    return checked === null || universe.size === 0
      || checked.size === universe.size;
  }

  function isEmpty() {
    return checked !== null && universe.size > 0 && checked.size === 0;
  }

  /** 顶部三项的勾选状态（精确匹配）。 */
  function quickStates() {
    const cur = checked || new Set();
    const allOn = universe.size > 0 && eqSet(cur, universe);
    const bs = bookSetOf(context().bookId);
    const bookOn = !!bs && eqSet(cur, bs);
    const ck = currentLeafKey();
    const chapterOn = !!ck && cur.size === 1 && cur.has(ck);
    return {
      allOn, bookOn, chapterOn,
      bookAvailable: !!bs, chapterAvailable: !!ck,
    };
  }

  /** 给搜索接口用的 scope 参数：''=全选，'none'=一个都没勾，否则压缩编码。 */
  function param() {
    if (isAll()) return '';
    if (checked.size === 0) return 'none';
    const parts = [];
    for (const g of (tree && tree.groups) || []) {
      for (const b of (g.books || [])) {
        const idxs = [];
        for (const c of (b.chapters || [])) {
          if (checked.has(keyOf(b.id, c.index))) idxs.push(Number(c.index));
        }
        if (!idxs.length) continue;
        idxs.sort((a, b2) => a - b2);
        parts.push(`${b.id}:${rangesOf(idxs)}`);
      }
    }
    return parts.join(';');
  }

  function reflectButton() {
    const active = !isAll();
    button.classList.toggle('is-on', active);
    const title = t(active ? 'search.filterTitleActive' : 'search.filterTitle');
    button.title = title;
    button.setAttribute('aria-label', title);
  }

  function setLeaves(set, on) {
    if (!checked || !set) return;
    for (const k of set) {
      if (on) checked.add(k); else checked.delete(k);
    }
  }

  function commit() {
    render();
    reflectButton();
    if (onChange) onChange();
  }

  function applyQuick(which) {
    if (!checked) return;
    const st = quickStates();
    if (which === 'all') {
      checked = st.allOn ? new Set() : new Set(universe);
    } else if (which === 'book') {
      const bs = bookSetOf(context().bookId);
      if (!bs) return;
      checked = st.bookOn ? new Set() : new Set(bs);
    } else if (which === 'chapter') {
      const ck = currentLeafKey();
      if (!ck) return;
      checked = st.chapterOn ? new Set() : new Set([ck]);
    } else {
      return;
    }
    commit();
  }

  function mkCheck(on, onToggle) {
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.className = 'scope__box';
    cb.checked = !!on;
    cb.addEventListener('change', () => onToggle(cb.checked));
    return cb;
  }

  function mkTwisty(nodeKey, isOpen) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'scope__twisty';
    b.textContent = isOpen ? '▾' : '▸';
    b.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    b.title = t(isOpen ? 'search.collapse' : 'search.expand');
    b.addEventListener('click', (e) => {
      e.stopPropagation();
      if (expanded.has(nodeKey)) expanded.delete(nodeKey);
      else expanded.add(nodeKey);
      render();
    });
    return b;
  }

  /** 父节点（分组/书）的三种状态：一个没选 / 选了一部分 / 全选。
   *  「选了一部分」给整行高亮 + 勾选框半选（indeterminate）——
   *  勾选框的 checked 仍为 false，所以点一下就是「全选」。 */
  function parentState(leafSet) {
    let on = 0;
    for (const k of leafSet) if (checked.has(k)) on++;
    return {
      checked: leafSet.size > 0 && on === leafSet.size,
      partial: on > 0 && on < leafSet.size,
    };
  }

  function mkRow(cls, label, isChecked, onToggle, twisty, partial = false) {
    const row = document.createElement('div');
    row.className = 'scope__row ' + cls + (partial ? ' is-partial' : '');
    const pick = document.createElement('label');
    pick.className = 'scope__pick';
    const name = document.createElement('span');
    name.className = 'scope__name';
    name.textContent = label;
    name.title = label;
    const cb = mkCheck(isChecked, onToggle);
    if (partial) cb.indeterminate = true;
    pick.append(cb, name);
    row.append(pick);
    if (twisty) row.append(twisty);
    return row;
  }

  function mkEmpty(text) {
    const p = document.createElement('p');
    p.className = 'scope__empty';
    p.textContent = text;
    return p;
  }

  function render() {
    if (!open) return;
    const keepScroll = panel.scrollTop;
    panel.replaceChildren();

    if (!tree) {
      panel.append(mkEmpty(loading ? t('search.scopeLoading')
        : t('search.scopeLoadFailed', { msg: loadError || '' })));
      return;
    }

    // ── 顶部：一条横向容器，三个勾选框 ──
    const st = quickStates();
    const top = document.createElement('div');
    top.className = 'scope__top';
    const quicks = [
      ['all', 'search.scopeAll', st.allOn, true],
      ['book', 'search.scopeBook', st.bookOn, st.bookAvailable],
      ['chapter', 'search.scopeChapter', st.chapterOn, st.chapterAvailable],
    ];
    for (const [which, labelKey, on, available] of quicks) {
      const lab = document.createElement('label');
      lab.className = 'scope__quick' + (available ? '' : ' is-disabled');
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.className = 'scope__box';
      cb.checked = !!on;
      cb.disabled = !available;
      cb.addEventListener('change', () => applyQuick(which));
      const span = document.createElement('span');
      span.textContent = t(labelKey);
      lab.append(cb, span);
      if (!available) lab.title = t('search.scopeNeedBook');
      top.append(lab);
    }
    panel.append(top);

    if (loadError) {
      panel.append(mkEmpty(t('search.scopeLoadFailed', { msg: loadError })));
    }
    if (!tree.groups.length) {
      panel.append(mkEmpty(t('search.scopeNoBooks')));
      panel.scrollTop = keepScroll;
      return;
    }

    // ── 分组 → 书 → 章节 ──
    for (const g of tree.groups) {
      const gset = groupLeaves.get(g.id) || new Set();
      const gst = parentState(gset);
      const gKey = 'g:' + g.id;
      const gOpen = expanded.has(gKey);
      const hasBooks = (g.books || []).length > 0;
      panel.append(mkRow(
        'scope__row--group',
        g.title || t('search.untitledGroup'),
        gst.checked,
        (on) => { setLeaves(gset, on); commit(); },
        hasBooks ? mkTwisty(gKey, gOpen) : null,
        gst.partial,
      ));
      if (!gOpen) continue;

      for (const b of (g.books || [])) {
        const bset = bookLeaves.get(b.id) || new Set();
        const bst = parentState(bset);
        const bKey = 'b:' + b.id;
        const bOpen = expanded.has(bKey);
        panel.append(mkRow(
          'scope__row--book',
          b.title || t('main.untitled'),
          bst.checked,
          (on) => { setLeaves(bset, on); commit(); },
          mkTwisty(bKey, bOpen),
          bst.partial,
        ));
        if (!bOpen) continue;

        for (const c of (b.chapters || [])) {
          const k = keyOf(b.id, c.index);
          panel.append(mkRow(
            'scope__row--chapter',
            c.title || t('search.untitledChapter', { n: Number(c.index) + 1 }),
            checked.has(k),
            (on) => {
              if (on) checked.add(k); else checked.delete(k);
              commit();
            },
            null,
          ));
        }
      }
    }
    panel.scrollTop = keepScroll;
  }

  async function loadTree() {
    const seq = ++fetchSeq;
    loading = true;
    loadError = '';
    if (!tree) render();
    try {
      const res = await fetch('/api/search/scope', { cache: 'no-store' });
      const data = await res.json();
      if (seq !== fetchSeq) return;
      if (!res.ok || data.error) throw new Error(data.error || ('HTTP ' + res.status));
      reconcile(data);
      loading = false;
      render();
      reflectButton();
    } catch (e) {
      if (seq !== fetchSeq) return;
      loading = false;
      loadError = (e && e.message) || String(e);
      render();
    }
  }

  function setOpen(v) {
    open = !!v;
    panel.hidden = !open;
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
    button.classList.toggle('is-open', open);
    if (!open) return;
    const c = context();
    lastCtxSig = c.bookId + '|' + c.chapter;
    render();
    void loadTree();
  }

  /** 当前书 / 当前章变了（切书、滚动换章）—— 面板开着就重画顶部勾选。
   *  调用方已知新位置时可以直接传 `{bookId, chapter}`，省一次重复测位。 */
  function syncContext(known) {
    const c = context(known);
    const sig = c.bookId + '|' + c.chapter;
    if (sig === lastCtxSig) return;
    lastCtxSig = sig;
    if (open) render();
  }

  button.addEventListener('click', (e) => {
    e.stopPropagation();
    setOpen(!open);
  });
  document.addEventListener('pointerdown', (e) => {
    if (!open) return;
    if (panel.contains(e.target) || button.contains(e.target)) return;
    setOpen(false);
  }, true);
  document.addEventListener('keydown', (e) => {
    if (open && e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      setOpen(false);
    }
  }, true);

  reflectButton();

  return {
    param,
    isAll,
    isEmpty,
    syncContext,
    open: () => setOpen(true),
    close: () => setOpen(false),
    isOpen: () => open,
  };
}
