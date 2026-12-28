/* 左栏顶部的「学习计划」面板（辅导模式）。
 *
 * 这里只做三件事：
 *   1. 从 /api/live/<sid>/plan 取计划；
 *   2. 勾选时立刻 POST，失败就回滚，不假装保存成功；
 *   3. 点某一步 → 把「我们开始第 N 步：……」填进输入框（**不自动发送**）。
 *
 * 面板永远不写书的内容层：计划是 `<sid>.plan.json`，勾选只改这个文件。
 * 因此勾选不会新增章节、也不会动正文里的任何一段。
 */

import { t } from './i18n.js?v=5';

/* 面板收起的偏好存在 localStorage：计划一长就会把目录挤没，收起后
 * 下次打开同一栏仍然是收起的。存不进去（隐私模式）就当展开。 */
const COLLAPSE_KEY = 'acb.planCollapsed';

function readCollapsed() {
  try { return localStorage.getItem(COLLAPSE_KEY) === '1'; }
  catch (_) { return false; }
}

function saveCollapsed(on) {
  try { localStorage.setItem(COLLAPSE_KEY, on ? '1' : '0'); }
  catch (_) { /* 记不住偏好不影响使用 */ }
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

/**
 * @param {object} opts
 * @param {HTMLElement} opts.host   `#tutor-plan`
 * @param {HTMLTextAreaElement} opts.input  底部输入框（点步骤时填词）
 * @param {(text: string) => Promise<boolean>} [opts.onReplan]
 *        把「重新规划」那句话发出去；返回 false 表示没发成
 */
export function createTutorPlan({ host, input, onReplan }) {
  let sid = '';
  let plan = null;
  let seq = 0;          // 切书时递增：晚到的旧响应不能画到新书上
  let warn = '';        // 面板顶部的一行错误
  let saving = false;   // 一次只允许一个勾选在飞
  let busy = false;     // 正在生成回答（由 live.js 的 onBusyChange 同步）
  let replanning = false;
  let collapsed = readCollapsed();   // 计划太长时收起，把高度让给目录

  /** live.js 开始/结束生成时调用；生成期间按钮和复选框都要锁住。 */
  function setBusy(on) {
    const next = Boolean(on);
    if (busy === next) return;
    busy = next;
    render();
  }

  function clear() {
    seq += 1;
    sid = '';
    plan = null;
    warn = '';
    saving = false;
    replanning = false;
    if (host) {
      host.hidden = true;
      host.replaceChildren();
    }
  }

  /** 取计划。会话 id 为空时直接收起面板。
   *
   * ``opts.warn`` 在成功取到计划之后显示 —— 用来报「重新规划没解析出
   * 任务列表」。不能提前设：``load`` 开头会把旧警告清掉。
   */
  async function load(sessionId, { warn: warnAfter = '' } = {}) {
    const mine = ++seq;
    sid = String(sessionId || '');
    plan = null;
    warn = '';
    saving = false;
    replanning = false;

    if (!sid) {
      clear();
      return;
    }
    // 先亮出面板再取数据：用户打开辅导书时应该看到「学习计划」这个位置，
    // 而不是等网络回来才突然冒出一块。
    render();

    try {
      const res = await fetch(
        `/api/live/${encodeURIComponent(sid)}/plan`, { cache: 'no-store' });
      let data = {};
      try { data = await res.json(); } catch (_) { /* 非 JSON */ }
      if (mine !== seq) return;
      if (!res.ok || data.error) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      plan = data.plan || null;
      warn = warnAfter;
      render();
    } catch (e) {
      if (mine !== seq) return;
      plan = null;
      warn = t('tutor.loadFailed');
      render();
    }
  }

  /** 同一场会话重新取一次。回答刚结束时调用 —— 第一份计划可能刚被解析出来。 */
  function reload(opts = {}) {
    if (!sid) return Promise.resolve();
    return load(sid, opts);
  }

  function render() {
    // 没有会话 id 就不画：普通对话也会走 live.setBusy → setBusy → render，
    // 这里若无条件 hidden=false，每本普通书都会冒出一个空计划面板。
    if (!host || !sid) return;
    host.hidden = false;
    host.replaceChildren();
    host.classList.toggle('is-collapsed', collapsed);

    const items = (plan && Array.isArray(plan.items)) ? plan.items : [];
    const doneCount = items.filter((it) => it.done).length;

    // 标题本身就是折叠开关；收起后仍能看到「学习计划 2/6」。
    const head = el('div', 'tutor-plan__head');
    const toggleBtn = el('button', 'tutor-plan__toggle');
    toggleBtn.type = 'button';
    toggleBtn.title = t(collapsed ? 'pane.expand' : 'pane.collapse');
    toggleBtn.setAttribute('aria-expanded', String(!collapsed));
    toggleBtn.append(
      el('span', 'pane__caret', collapsed ? '▸' : '▾'),
      el('span', 'tutor-plan__title', t('tutor.planTitle')));
    if (items.length) {
      toggleBtn.append(el('span', 'tutor-plan__count',
        `${doneCount}/${items.length}`));
    }
    toggleBtn.addEventListener('click', () => {
      collapsed = !collapsed;
      saveCollapsed(collapsed);
      render();
    });
    head.append(toggleBtn);

    if (items.length) {
      // 重新规划是一条普通消息：它进书、计费、也走同一套流式回复。
      // 生成期间和勾选写入期间都锁住，避免连点。
      const btn = el('button', 'tutor-plan__replan', t('tutor.replan'));
      btn.type = 'button';
      btn.title = t('tutor.replanHint');
      btn.disabled = saving || busy || replanning;
      btn.addEventListener('click', () => { void doReplan(); });
      head.append(btn);
    }
    host.append(head);

    // 折叠时只隐藏 body，head 里的进度计数仍然可见。
    const body = el('div', 'tutor-plan__body');
    host.append(body);

    const goal = plan && Array.isArray(plan.intake) && plan.intake[0];
    if (goal) {
      const g = el('div', 'tutor-plan__goal', goal);
      g.title = goal;
      body.append(g);
    }

    if (warn) body.append(el('div', 'tutor-plan__warn', warn));

    if (!items.length) {
      // 加载失败只显示错误行 —— 再补一句「还没有计划」会误导用户去聊天。
      if (!warn) {
        body.append(el('div', 'tutor-plan__empty', t('tutor.emptyPlan')));
      }
      return;
    }

    items.forEach((item, idx) => {
      const row = el('div',
        'tutor-plan__item' + (item.done ? ' is-done' : ''));

      const box = document.createElement('input');
      box.type = 'checkbox';
      box.checked = Boolean(item.done);
      box.disabled = saving || busy || replanning;
      box.setAttribute('aria-label', item.title || '');
      box.addEventListener('change', () => {
        void toggle(item, box);
      });

      const text = el('button', 'tutor-plan__text', item.title || '');
      text.type = 'button';
      text.title = t('tutor.startStepHint');
      text.addEventListener('click', () => {
        if (!input) return;
        input.value = t('tutor.startStep',
          { n: idx + 1, title: item.title || '' });
        input.focus();
        // 让 live.js 的自动高度重算一次；不触发 submit。
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });

      row.append(box, text);
      body.append(row);
    });
  }

  /** 点「重新规划」：把固定那句话交给 live.js 发出去。
   *
   * 真正的成功/失败以后端 done 事件里的 ``plan_replan`` 为准 ——
   * 解析失败时 onReplan 仍然是 true（消息发出去了），面板由
   * main.js 在回答结束后 reload({warn})。这里只处理「根本没发成」。
   */
  async function doReplan() {
    if (!sid || !plan || !Array.isArray(plan.items) || !plan.items.length) {
      return;
    }
    if (saving || busy || replanning || typeof onReplan !== 'function') return;
    replanning = true;
    warn = '';
    render();

    let sent = false;
    try {
      sent = await onReplan(t('tutor.replanMessage'));
    } catch (_) {
      sent = false;
    } finally {
      replanning = false;
    }
    if (sent === false) warn = t('tutor.replanFailed');
    render();
  }

  async function toggle(item, box) {
    if (saving || !sid) return;
    const next = box.checked;
    const mine = seq;
    saving = true;
    warn = '';
    // 先动 UI：勾选要立刻有反馈。请求失败会原样退回去。
    item.done = next;
    // 一次只放一个写入在飞：两行同时改会各自带一份旧快照回来，
    // 后到的响应会把先到的结果盖掉。
    host.querySelectorAll('input[type=checkbox]').forEach((b) => {
      b.disabled = true;
    });

    try {
      const res = await fetch(
        `/api/live/${encodeURIComponent(sid)}/plan`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ item_id: item.id, done: next }),
        });
      let data = {};
      try { data = await res.json(); } catch (_) { /* 非 JSON */ }
      if (mine !== seq) return;
      if (!res.ok || data.error) {
        throw new Error(data.error || `HTTP ${res.status}`);
      }
      plan = data.plan || plan;
    } catch (e) {
      if (mine !== seq) return;
      item.done = !next;      // 回滚：不能让界面显示一个没保存的状态
      warn = t('tutor.saveFailed');
    } finally {
      if (mine === seq) {
        saving = false;
        render();
      }
    }
  }

  clear();
  return { load, reload, clear, setBusy,
           get sessionId() { return sid; } };
}
