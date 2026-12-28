/* 左栏的「书架态」。
 *
 * 三级结构：**分组 → 书 → 章节**。
 *
 *   mode = "manual"  用户手动调整过的布局（overrides.layout，永远优先）
 *   mode = "ai"      AI 归置 / 从旧书架迁移来的布局（shelf.json）
 *   mode = "dir"     没归置过，按工作目录临时分组
 *
 * 前端不需要知道一本书是由「一整场会话」还是「跨会话拼出来的区间」组成 ——
 * 后端已经把两种都算成同一种书，这里只按 id 打开。
 *
 * 三层单位的关系（容易混）：
 *   会话（采集单位）← 存储的产物，不是内容边界
 *   书  （语义单位）← 一本讲一件事，可以跨会话拼章
 *   章  （结构单位）← 在一场会话内部切
 */

import { t, fmtChars } from './i18n.js?v=5';

//: 筛选里的特殊项：不是 AI 来源，而是回收站。
export const TRASH_FILTER = '__trash__';

const shortDate = (iso) => {
  const m = (iso || '').match(/^\d{4}-(\d{2})-(\d{2})/);
  return m ? `${m[1]}/${m[2]}` : '—';
};

/* 分组的折叠状态。
 *
 * 这是**界面偏好**，不属于书库：不写 overrides，只存 localStorage。
 *
 * 身份用标题而不是 `group.id` —— `layout._group_id_for()` 算的是
 * 「标题 + 成员会话」的哈希，往分组里挪一本书 id 就变了，按 id 记的
 * 折叠状态会莫名其妙被重置。代价是改名后要重新折一次，可以接受。
 * 合成组（教程 / 我的对话 / 导入）的 id 是固定的，用 id 更准 ——
 * 它们的标题会随界面语言变。
 */
const COLLAPSE_KEY = 'acb.collapsedGroups';

function loadCollapsed() {
  try {
    const raw = JSON.parse(localStorage.getItem(COLLAPSE_KEY) || '[]');
    return new Set(Array.isArray(raw) ? raw.filter((x) => typeof x === 'string') : []);
  } catch (_) {
    return new Set();          // 坏数据 / 隐私模式：当作全展开
  }
}

function saveCollapsed(set) {
  try {
    localStorage.setItem(COLLAPSE_KEY, JSON.stringify([...set]));
  } catch (_) { /* 写不进去也不影响本次会话里的折叠 */ }
}

function groupKey(group) {
  if (group.synthetic && group.id) return `id:${group.id}`;
  return `title:${group.title}`;
}

/**
 * 「这本书里有待办」的小书签角标。
 *
 * 做成书签形状（下缘一个 V 形缺口），不是普通小圆点 —— 它表示的是
 * 「夹了一枚书签到这一本」，和项目里「书签降级为呈现层」的原则一致：
 * 这个标记不新增数据模型，只是把已有的 todo 标注**提到书架上可见**。
 */
function todoRibbon(n) {
  const s = document.createElement('span');
  s.className = 'shelf__todo';
  s.textContent = n > 99 ? '99+' : String(n);
  s.title = t('shelf.todoTitle', { n });
  return s;
}

//: 书架按 AI 来源筛选。空集合 = 「全部」。
//: 放在模块级而不是每次渲染的参数里 —— 右键改名/移书等动作会重渲染，
//: 筛选状态必须活过这些重渲染。
let aiFilter = new Set();

/** 当前选中的 AI 来源（空集合表示全部）。 */
export function activeAiFilter() {
  return new Set(aiFilter);
}

/** 设置筛选。传空数组/空集合就是「全部」。 */
export function setAiFilter(labels) {
  aiFilter = new Set(labels || []);
}

/**
 * 筛选行要不要显示。
 *
 * 没有来源标签时整行本来是隐藏的；但「已删除」入口也在这行里。
 * 只导入过书、或只有「我的对话」的用户删掉一本书后，回收站不能没有入口。
 * 所以：有来源标签、回收站里有书、或当前正停在「已删除」视图时，都显示。
 */
export function filterRowVisible(lib, active = aiFilter) {
  if (aiFilterOptions(lib).length) return true;
  if (lib && Array.isArray(lib.trash) && lib.trash.length) return true;
  return active instanceof Set && active.has(TRASH_FILTER);
}

/** 书架里出现过的 AI 来源，按首次出现顺序去重。 */
export function aiFilterOptions(lib) {
  const out = [];
  for (const group of (lib && lib.groups) || []) {
    for (const b of group.books || []) {
      for (const label of (b.ai || [])) {
        if (label && !out.includes(label)) out.push(label);
      }
    }
  }
  return out;
}

function bookMatchesFilter(b) {
  if (!aiFilter.size) return true;
  return Array.isArray(b.ai) && b.ai.some((label) => aiFilter.has(label));
}

/** 「已删除」分组：只列快照，点书不打开，只有恢复 / 永久删除两个按钮。 */
function trashSection(lib, { onRestoreTrash, onPurgeTrash }) {
  const sec = document.createElement('div');
  sec.className = 'shelf__group shelf__group--trash';

  const head = document.createElement('div');
  head.className = 'shelf__grouphead';
  const left = document.createElement('span');
  left.className = 'shelf__groupleft';
  const nm = document.createElement('span');
  nm.className = 'shelf__groupname';
  nm.textContent = t('shelf.trashGroup');
  left.append(nm);
  const ct = document.createElement('span');
  ct.className = 'shelf__count';
  ct.textContent = t('shelf.booksCount', { n: (lib.trash || []).length });
  head.append(left, ct);
  sec.append(head);

  const entries = lib.trash || [];
  if (!entries.length) {
    const empty = document.createElement('div');
    empty.className = 'shelf__trash-empty';
    empty.textContent = t('shelf.trashEmpty');
    sec.append(empty);
    return sec;
  }

  const books = document.createElement('div');
  books.className = 'shelf__books';
  for (const it of entries) {
    // 这里用 div 而不是 button：卡片里还要放两个按钮，button 不能嵌套。
    const card = document.createElement('div');
    card.className = 'shelf__book shelf__book--deleted';
    card.dataset.trashId = it.id || '';

    const title = document.createElement('div');
    title.className = 'shelf__title';
    title.textContent = it.title || '—';
    if (Array.isArray(it.ai) && it.ai.length) {
      const tag = document.createElement('span');
      tag.className = 'shelf__tag shelf__tag--ai';
      tag.textContent = it.ai.join(' · ');
      title.append(tag);
    }

    const meta = document.createElement('div');
    meta.className = 'shelf__meta';
    meta.textContent = t('shelf.trashMeta', {
      group: it.group || '—', date: shortDate(it.deleted_at),
    });

    const actions = document.createElement('div');
    actions.className = 'shelf__trash-actions';
    const restore = document.createElement('button');
    restore.type = 'button';
    restore.className = 'shelf__trash-btn';
    restore.textContent = t('shelf.restoreBook');
    restore.addEventListener('click', () => onRestoreTrash(it));
    const purge = document.createElement('button');
    purge.type = 'button';
    purge.className = 'shelf__trash-btn shelf__trash-btn--danger';
    purge.textContent = t('shelf.purgeBook');
    purge.addEventListener('click', () => onPurgeTrash(it));
    actions.append(restore, purge);

    card.append(title, meta, actions);
    books.append(card);
  }
  sec.append(books);
  return sec;
}

export function renderShelf(host, lib, {
  onOpen, onOrganize, onRestoreTrash, onPurgeTrash,
} = {}) {
  host.replaceChildren();
  if (aiFilter.has(TRASH_FILTER)) {
    host.append(trashSection(lib, { onRestoreTrash, onPurgeTrash }));
    return;
  }
  const collapsed = loadCollapsed();
  const filtering = aiFilter.size > 0;

  for (const group of lib.groups || []) {
    // 筛选只影响「显示哪些书」，不动分组结构；一个分组里连一本匹配的书
    // 都没有时整组不显示 —— 留个空分组会让筛选结果看起来像坏了。
    const shownBooks = (group.books || []).filter(bookMatchesFilter);
    if (filtering && !shownBooks.length) continue;

    const sec = document.createElement('div');
    sec.className = 'shelf__group';

    const head = document.createElement('div');
    head.className = 'shelf__grouphead';
    // 分组头既是「折叠开关」又是右键菜单的目标：用 role/tabindex 让它
    // 能 Tab 到、能回车打开，但不改成 <button>（会让右键菜单的样式
    // 和默认行为都变一遍）。
    const key = groupKey(group);
    const isCollapsed = collapsed.has(key);
    sec.classList.toggle('is-collapsed', isCollapsed);
    head.setAttribute('role', 'button');
    head.setAttribute('tabindex', '0');
    head.setAttribute('aria-expanded', isCollapsed ? 'false' : 'true');
    head.title = t('shelf.collapseHint');

    // 右键菜单要知道这是哪个分组。`key` / `sessions` 是给旧的
    // `rename_book` 动作用的；新布局的稳定身份是 `id`。
    head.dataset.group = group.id || '';
    head.dataset.key = group.key || '';
    head.dataset.sessions = JSON.stringify(group.sessions || []);
    head.dataset.title = group.title;
    head.dataset.unplaced = group.unplaced ? '1' : '';
    // 合成组（「我的对话」）是只读视图：没有稳定组 id，也不该出现组菜单。
    head.dataset.synthetic = group.synthetic ? '1' : '';

    const nm = document.createElement('span');
    nm.className = 'shelf__groupname';
    // 合成组（教程 / 我的对话 / 导入）的名由后端按界面语言给出 ——
    // 语言随 `acb.lang` cookie 一起送到服务端，这里不再重复翻译。
    nm.textContent = group.title;
    nm.title = group.summary || '';

    const ct = document.createElement('span');
    ct.className = 'shelf__count';
    ct.textContent = t('shelf.booksCount', { n: shownBooks.length });

    // ⚠ 分组头**不显示待办书签**，只显示每本书自己的。
    // 分组是好几本书的合集，挂一个聚合书签会造成误导：
    // "这里明明有待办，点开却没有" —— 待办可能在同组另一本里。
    const right = document.createElement('span');
    right.className = 'shelf__groupmeta';

    // 「AI 归置」只出现在后端标了 organizable 的分组（未归置 / 导入的对话）。
    // 按钮是分组头（role=button，点击折叠）的子元素，必须拦住冒泡，
    // 否则点一下按钮会顺手把整组折起来。
    if (group.organizable && (group.books || []).length
        && typeof onOrganize === 'function') {
      const ai = document.createElement('button');
      ai.type = 'button';
      ai.className = 'shelf__ai';
      ai.textContent = t('shelf.aiOrganize');
      ai.title = t('shelf.aiOrganizeHint');
      const run = (ev) => {
        ev.stopPropagation();
        ev.preventDefault();
        onOrganize(group);
      };
      ai.addEventListener('click', run);
      ai.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' || ev.key === ' ') run(ev);
      });
      right.append(ai);
    }

    right.append(ct);

    const chev = document.createElement('span');
    chev.className = 'shelf__chevron';
    chev.setAttribute('aria-hidden', 'true');

    const left = document.createElement('span');
    left.className = 'shelf__groupleft';
    left.append(chev, nm);

    head.append(left, right);

    // 左键折叠 / 展开；右键菜单由 main.js 的 contextmenu 处理，互不干扰。
    const toggle = () => {
      const nowCollapsed = !sec.classList.contains('is-collapsed');
      sec.classList.toggle('is-collapsed', nowCollapsed);
      head.setAttribute('aria-expanded', nowCollapsed ? 'false' : 'true');
      const state = loadCollapsed();
      if (nowCollapsed) state.add(key);
      else state.delete(key);
      saveCollapsed(state);
    };
    head.addEventListener('click', toggle);
    head.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' || ev.key === ' ') {
        ev.preventDefault();       // 空格不要顺手滚动左栏
        toggle();
      }
    });

    sec.append(head);

    if (group.summary) {
      const sum = document.createElement('div');
      sum.className = 'shelf__summary';
      sum.textContent = group.summary;
      sec.append(sum);
    }

    // 这个分组里的书装进同一个容器，左边画一条竖线 ——
    // 竖线的语义是「归属」：它们都属于上面那个分组。
    const books = document.createElement('div');
    books.className = 'shelf__books';

    for (const b of shownBooks) {
      const btn = document.createElement('button');
      btn.className = 'shelf__book';
      btn.type = 'button';
      btn.dataset.book = b.id;
      btn.dataset.title = b.title;
      // 阶段 4 起，书的身份是 `id`（显式区间书），不再靠"整场会话"。
      // `group` 是右键「移到分组…」判断当前分组用的。
      btn.dataset.session = b.whole_session || '';
      btn.dataset.sources = JSON.stringify(b.sources || []);
      btn.dataset.group = group.id || '';
      btn.dataset.unplaced = group.unplaced ? '1' : '';
      btn.dataset.empty = b.chars ? '' : '1';
      // 书内对话的书：右键只剩「重命名」，没有移动/合并/删除。
      btn.dataset.live = b.live ? '1' : '';
      // 内置教程：完全只读，右键不弹菜单。
      btn.dataset.builtin = b.builtin ? '1' : '';
      // 导入的书：右键只有「重命名 / 删除导入的数据」。
      btn.dataset.imported = b.imported ? '1' : '';

      const titleEl = document.createElement('div');
      titleEl.className = 'shelf__title';
      titleEl.textContent = b.title;
      // 辅导会话加一枚「课程」标签：一眼能把它和普通对话分开，
      // 又不用给书架多做一个分组。
      if (b.tutor) {
        const tag = document.createElement('span');
        tag.className = 'shelf__tag';
        tag.textContent = t('shelf.courseTag');
        titleEl.append(tag);
      }
      // 来源标签：这本书是从哪个 CLI 抓来的。合成书跨多个来源时用 · 连接。
      if (Array.isArray(b.ai) && b.ai.length) {
        const tag = document.createElement('span');
        tag.className = 'shelf__tag shelf__tag--ai';
        tag.textContent = b.ai.join(' · ');
        titleEl.append(tag);
      }

      const m = document.createElement('div');
      m.className = 'shelf__meta';
      m.textContent = t('shelf.meta', {
        n: b.turns,
        date: shortDate(b.started_at), chars: fmtChars(b.chars), turns: b.turns,
      });

      btn.append(titleEl, m);

      // 用户新建的空书：告诉他下一步该做什么，而不是只显示 0 字
      if (b.empty_ok && !b.chars) {
        const e = document.createElement('div');
        e.className = 'shelf__note';
        e.textContent = t('shelf.emptyNote');
        btn.append(e);
      }

      // AI 写的一句"这本书讲什么"
      if (b.note) {
        const n = document.createElement('div');
        n.className = 'shelf__note';
        n.textContent = b.note;
        btn.append(n);
      }

      // 这本书里有待办 → 右上角夹一枚书签
      if (b.todos) {
        const bm = todoRibbon(b.todos);
        bm.classList.add('shelf__todo--corner');
        btn.append(bm);
      }

      btn.addEventListener('click', () => onOpen(b.id));
      books.append(btn);
    }

    sec.append(books);
    host.append(sec);
  }
}

export function markCurrentBook(host, bookId) {
  host.querySelectorAll('.shelf__book').forEach((n) => {
    n.classList.toggle('is-current', n.dataset.book === bookId);
  });
}
