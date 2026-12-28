/* 「AI 归置」的复核面板。
 *
 * AI 只给出建议；**真正动手之前必须让用户逐本确认**：
 *   · 可以换成任何现有分组；
 *   · 可以接受 AI 建议的新分组；
 *   · 可以自己新建一个分组；
 *   · 或者干脆「暂不移动」。
 *
 * 新分组在**面板里**创建，而不是等「应用」时才建：
 * 建完之后所有书的下拉框都会立刻出现它，别的书可以直接选。
 * 用已有分组名新建会被拒绝并给出警告 —— 不允许出现两个同名分组。
 *
 * 面板本身不发请求、也不改数据 —— 它只把用户的选择整理成
 * `assignments`，交给 main.js 调 /api/ai/organize/apply。
 *
 * 另外提供「归置设置」弹窗：分类维度 + 能不能新建分组。维度只在
 * 第一次归置时问；之后在确认框里点「修改」才再打开。
 */

import { t } from './i18n.js?v=5';

const norm = (s) => String(s || '').trim().replace(/\s+/g, ' ').toLowerCase();

/** 把分组选项写进 select，并尽量保留当前选中的值。 */
function fillSelect(sel, groups, created, prefer = null) {
  const want = prefer || sel.value;
  sel.replaceChildren();

  // 本次面板里新建的分组排在现有分组前面 —— 它们是刚刚做的决定。
  for (const title of created) {
    const o = document.createElement('option');
    o.value = 'new:' + title;
    o.textContent = t('main.organizeNewGroup', { name: title });
    sel.append(o);
  }
  for (const g of groups) {
    const o = document.createElement('option');
    o.value = 'g:' + g.id;
    o.textContent = g.title;
    sel.append(o);
  }
  const custom = document.createElement('option');
  custom.value = '__custom__';
  custom.textContent = t('main.organizeCustomGroup');
  sel.append(custom);

  const skip = document.createElement('option');
  skip.value = 'skip';
  skip.textContent = t('main.organizeSkip');
  sel.append(skip);

  const exists = [...sel.options].some((o) => o.value === want);
  sel.value = exists ? want : 'skip';
}

/** 打开复核面板。返回 assignments（取消为 null）。 */
export function reviewAssignments({
  title,
  message = '',
  items = [],
  groups = [],
  costLabel = '',
  applyLabel = null,
  cancelLabel = null,
}) {
  return new Promise((resolve) => {
    const overlay = document.createElement('div');
    overlay.className = 'dlg__overlay';

    const box = document.createElement('div');
    box.className = 'dlg dlg--wide';
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');

    const h = document.createElement('div');
    h.className = 'dlg__title';
    h.textContent = title;
    box.append(h);

    if (message) {
      const p = document.createElement('div');
      p.className = 'dlg__msg';
      p.textContent = message;
      box.append(p);
    }

    // 现有分组：用来判断「这个名字是不是已经存在」，也用来填下拉框。
    const existingNorms = new Map();
    for (const g of groups) {
      const k = norm(g.title);
      if (k && !existingNorms.has(k)) existingNorms.set(k, g);
    }

    // 本次面板里的新分组。AI 建议的新名字先放进来，用户新建的再追加。
    const created = [];
    const createdNorms = new Map();
    const addCreated = (name) => {
      const k = norm(name);
      if (!k || existingNorms.has(k) || createdNorms.has(k)) return;
      created.push(name);
      createdNorms.set(k, name);
    };
    for (const item of items) {
      const s = item.suggested || {};
      if (s.type === 'new' && s.title) addCreated(s.title);
    }

    const list = document.createElement('div');
    list.className = 'org-list';

    const rows = [];

    /** 让某一行的下拉框反映最新的分组列表。 */
    const refreshRow = (row, prefer = null) => {
      fillSelect(row.sel, groups, created, prefer);
    };

    for (const item of items) {
      const row = document.createElement('div');
      row.className = 'org-row';

      const name = document.createElement('div');
      name.className = 'org-book';
      name.textContent = item.title;
      name.title = item.title;

      const sel = document.createElement('select');
      sel.className = 'org-select';

      // 默认选中 AI 的建议；建议指向已有分组时直接选它。
      const sg = item.suggested || { type: 'skip' };
      let initial = 'skip';
      if (sg.type === 'existing') {
        initial = 'g:' + sg.group_id;
      } else if (sg.type === 'new') {
        const k = norm(sg.title);
        initial = existingNorms.has(k)
          ? 'g:' + existingNorms.get(k).id
          : 'new:' + (createdNorms.get(k) || sg.title);
      }
      fillSelect(sel, groups, created, initial);

      const newline = document.createElement('div');
      newline.className = 'org-newline';
      newline.hidden = true;

      const custom = document.createElement('input');
      custom.type = 'text';
      custom.className = 'org-custom';
      custom.placeholder = t('main.organizeCustomPlaceholder');

      const createBtn = document.createElement('button');
      createBtn.type = 'button';
      createBtn.className = 'org-create';
      createBtn.textContent = t('main.organizeCreate');

      newline.append(custom, createBtn);

      const warn = document.createElement('div');
      warn.className = 'org-warn';
      warn.hidden = true;

      const showWarn = (msg) => {
        warn.textContent = msg;
        warn.hidden = false;
        custom.classList.add('is-invalid');
        custom.focus();
      };
      const clearWarn = () => {
        warn.hidden = true;
        warn.textContent = '';
        custom.classList.remove('is-invalid');
      };

      sel.addEventListener('change', () => {
        newline.hidden = sel.value !== '__custom__';
        clearWarn();
        if (!newline.hidden) custom.focus();
      });

      custom.addEventListener('input', clearWarn);

      const create = () => {
        const raw = custom.value.trim().replace(/\s+/g, ' ');
        const k = norm(raw);
        if (!k) {
          custom.classList.add('is-invalid');
          custom.focus();
          return;
        }
        // 不允许用已有分组名「新建」：提示用户直接去下拉框里选。
        if (existingNorms.has(k)) {
          showWarn(t('main.organizeDuplicateName', {
            name: existingNorms.get(k).title,
          }));
          return;
        }
        if (createdNorms.has(k)) {
          showWarn(t('main.organizeDuplicateName', {
            name: createdNorms.get(k),
          }));
          return;
        }
        // 这里只是加进本次面板的分组列表；真正落盘仍在「应用」时。
        addCreated(raw);
        for (const r of rows) refreshRow(r);
        sel.value = 'new:' + raw;
        newline.hidden = true;
        custom.value = '';
        clearWarn();
      };

      createBtn.addEventListener('click', create);
      custom.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          create();
        }
      });

      row.append(name, sel, newline, warn);
      list.append(row);
      rows.push({ item, sel, custom, newline, warn, showWarn, clearWarn });
    }

    box.append(list);

    if (costLabel) {
      const cost = document.createElement('div');
      cost.className = 'org-cost';
      cost.textContent = costLabel;
      box.append(cost);
    }

    const actions = document.createElement('div');
    actions.className = 'dlg__actions';

    let settled = false;
    const done = (value) => {
      if (settled) return;
      settled = true;
      document.removeEventListener('keydown', onKey, true);
      overlay.remove();
      resolve(value);
    };

    const cancel = () => done(null);
    const apply = () => {
      const out = [];
      for (const row of rows) {
        const { item, sel, custom, showWarn } = row;
        const value = sel.value;
        if (value === 'skip') continue;

        if (value === '__custom__') {
          // 用户选了「新建分组…」但可能还没点「创建」。这里按同一套
          // 规则兜底：有同名就拦截，没有就把它当作本次新分组。
          const raw = custom.value.trim().replace(/\s+/g, ' ');
          const k = norm(raw);
          if (!k) {
            custom.classList.add('is-invalid');
            custom.focus();
            return;
          }
          if (existingNorms.has(k)) {
            showWarn(t('main.organizeDuplicateName', {
              name: existingNorms.get(k).title,
            }));
            return;
          }
          const title = createdNorms.get(k) || raw;
          addCreated(title);
          out.push({ id: item.id, kind: item.kind, new_group: title });
          continue;
        }

        if (value.startsWith('g:')) {
          out.push({
            id: item.id, kind: item.kind, group_id: value.slice(2),
          });
        } else if (value.startsWith('new:')) {
          out.push({
            id: item.id, kind: item.kind, new_group: value.slice(4),
          });
        }
      }
      done(out);
    };

    const bCancel = document.createElement('button');
    bCancel.type = 'button';
    bCancel.className = 'dlg__btn';
    bCancel.textContent = cancelLabel || t('common.cancel');
    bCancel.addEventListener('click', cancel);

    const bApply = document.createElement('button');
    bApply.type = 'button';
    bApply.className = 'dlg__btn dlg__btn--primary';
    bApply.textContent = applyLabel || t('main.organizeApply');
    bApply.addEventListener('click', apply);

    actions.append(bCancel, bApply);
    box.append(actions);

    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        cancel();
      }
    };
    document.addEventListener('keydown', onKey, true);

    // 点遮罩 = 取消
    overlay.addEventListener('pointerdown', (e) => {
      if (e.target === overlay) cancel();
    });

    overlay.append(box);
    document.body.append(overlay);
    if (rows.length) rows[0].sel.focus();
    else bApply.focus();
  });
}

/**
 * 「AI 归置」的设置弹窗：分类维度 + 是否允许 AI 新建分组。
 *
 * 维度**允许留空** —— 留空时 AI 会先从现有分组的名字推断轴，并把
 * 推断结果带回来（`dimension_source: "inferred"`），所以这里不能像
 * askText 那样强制非空。
 *
 * 返回 `{ dimension, allowNew }`；取消返回 null。
 */
export function organizeSettings({
  dimension = '', allowNew = true, groups = [],
} = {}) {
  return new Promise((resolve) => {
    const overlay = document.createElement('div');
    overlay.className = 'dlg__overlay';

    const box = document.createElement('div');
    box.className = 'dlg dlg--wide';
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');

    const h = document.createElement('div');
    h.className = 'dlg__title';
    h.textContent = t('main.organizeDimTitle');
    box.append(h);

    const p = document.createElement('div');
    p.className = 'dlg__msg';
    p.textContent = t('main.organizeDimMsg');
    box.append(p);

    const label = document.createElement('div');
    label.className = 'org-label';
    label.textContent = t('main.organizeDimLabel');
    box.append(label);

    const input = document.createElement('input');
    input.className = 'dlg__input';
    input.type = 'text';
    input.value = dimension;
    input.placeholder = t('main.organizeDimPlaceholder');
    input.autocomplete = 'off';
    input.spellcheck = false;
    input.maxLength = 60;
    box.append(input);

    // 有现成分组时列出来 —— 用户常常一看就知道自己原来按什么分的。
    const hint = document.createElement('div');
    hint.className = 'org-hint';
    const names = groups.map((g) => String(g.title || '')).filter(Boolean);
    hint.textContent = names.length
      ? t('main.organizeDimExisting', { groups: names.join(' · ') })
      : t('main.organizeDimEmptyHint');
    box.append(hint);

    const checkRow = document.createElement('label');
    checkRow.className = 'org-check';
    const check = document.createElement('input');
    check.type = 'checkbox';
    check.checked = Boolean(allowNew);
    const checkText = document.createElement('span');
    checkText.textContent = t('main.organizeAllowNew');
    checkRow.append(check, checkText);
    box.append(checkRow);

    const checkHint = document.createElement('div');
    checkHint.className = 'org-hint';
    checkHint.textContent = t('main.organizeAllowNewHint');
    box.append(checkHint);

    const actions = document.createElement('div');
    actions.className = 'dlg__actions';

    let settled = false;
    const done = (v) => {
      if (settled) return;
      settled = true;
      document.removeEventListener('keydown', onKey, true);
      overlay.remove();
      resolve(v);
    };
    const cancel = () => done(null);
    const ok = () => done({
      dimension: input.value.trim().replace(/\s+/g, ' ').slice(0, 60),
      allowNew: check.checked,
    });

    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        cancel();
      } else if (e.key === 'Enter') {
        e.preventDefault();
        ok();
      }
    };
    document.addEventListener('keydown', onKey, true);

    const bCancel = document.createElement('button');
    bCancel.type = 'button';
    bCancel.className = 'dlg__btn';
    bCancel.textContent = t('common.cancel');
    bCancel.addEventListener('click', cancel);

    const bStart = document.createElement('button');
    bStart.type = 'button';
    bStart.className = 'dlg__btn dlg__btn--primary';
    bStart.textContent = t('main.organizeStart');
    bStart.addEventListener('click', ok);

    actions.append(bCancel, bStart);
    box.append(actions);

    overlay.addEventListener('pointerdown', (e) => {
      if (e.target === overlay) cancel();
    });

    overlay.append(box);
    document.body.append(overlay);
    input.focus();
    input.select();
  });
}
