/* 右键菜单 + 两个小弹窗。
 *
 * 为什么自己写而不是用 prompt()/confirm()
 * --------------------------------------
 * 原生弹窗长得跟整本书完全不搭，而且不能改按钮文字（"确定"放在删除上
 * 太含糊）。这里只用 DOM + CSS，保持项目「零依赖、零构建」的做法。
 *
 * 三条交互规矩：
 *   · 点菜单外面 / 按 Esc → 关菜单，不执行任何操作
 *   · 删除必须经过确认弹窗
 *   · 所有文字用 textContent 写入，不拼 HTML
 */

import { t } from './i18n.js?v=5';

let menuEl = null;
let menuCleanup = null;

function closeMenu() {
  if (menuCleanup) {
    menuCleanup();
    menuCleanup = null;
  }
  if (menuEl) {
    menuEl.remove();
    menuEl = null;
  }
}

function onMenuDown(e) {
  if (menuEl && !menuEl.contains(e.target)) closeMenu();
}

function onMenuKey(e) {
  if (e.key === 'Escape') closeMenu();
}

/**
 * 在鼠标位置弹出一个菜单。
 * items: [{ label, onClick, danger?, disabled? }]
 */
export function showMenu(x, y, items) {
  closeMenu();

  const menu = document.createElement('div');
  menu.className = 'ctxmenu';
  menu.setAttribute('role', 'menu');

  for (const it of items) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'ctxmenu__item'
      + (it.danger ? ' is-danger' : '')
      + (it.disabled ? ' is-disabled' : '');
    b.textContent = it.label;
    b.disabled = Boolean(it.disabled);
    b.setAttribute('role', 'menuitem');
    b.addEventListener('click', () => {
      if (it.disabled) return;
      closeMenu();
      it.onClick();
    });
    menu.append(b);
  }

  // 先放到屏幕外量尺寸，再夹进视口 —— 右键点得靠边时菜单不会跑出去
  menu.style.left = '-9999px';
  menu.style.top = '0px';
  document.body.append(menu);
  const r = menu.getBoundingClientRect();
  const left = Math.max(6, Math.min(x, window.innerWidth - r.width - 6));
  const top = Math.max(6, Math.min(y, window.innerHeight - r.height - 6));
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';

  menuEl = menu;
  menuCleanup = () => {
    document.removeEventListener('pointerdown', onMenuDown, true);
    document.removeEventListener('keydown', onMenuKey, true);
  };
  document.addEventListener('pointerdown', onMenuDown, true);
  document.addEventListener('keydown', onMenuKey, true);
}

/**
 * 通用弹窗。`value` 不为 null 时带一个输入框。
 * 输入框模式返回字符串 / null；确认模式返回 true / false。
 * 带 `extraLabel` 时多一个第三按钮，点了返回 `extraValue`。
 */
/** 复制一段文本。返回是否成功。
 *
 * 先走 Clipboard API；不行再退回隐藏 textarea + execCommand —— 老 WebView
 * 和「窗口没有焦点」的情况下前者会静默失败，而用户只会觉得按钮坏了。
 */
async function writeClipboard(text) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) {
    // 落到下面的兜底
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '-1000px';
    document.body.append(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch (e) {
    return false;
  }
}

function dialog({
  title,
  message = '',
  value = null,
  placeholder = '',
  confirmLabel = t('common.ok'),
  cancelLabel = t('common.cancel'),
  extraLabel = null,
  extraValue = 'extra',
  danger = false,
  showCancel = true,
  copyLabel = null,
  copyText = '',
  copyDoneLabel = '',
  copyFailedLabel = '',
  extraClass = '',
  checkboxLabel = null,
  checkboxChecked = true,
}) {
  return new Promise((resolve) => {
    const overlay = document.createElement('div');
    overlay.className = 'dlg__overlay';

    const box = document.createElement('div');
    box.className = extraClass ? `dlg ${extraClass}` : 'dlg';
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

    let checkbox = null;
    if (checkboxLabel) {
      const row = document.createElement('label');
      row.className = 'dlg__check';
      checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.checked = Boolean(checkboxChecked);
      const span = document.createElement('span');
      span.textContent = checkboxLabel;
      row.append(checkbox, span);
      box.append(row);
    }

    let input = null;
    if (value !== null) {
      input = document.createElement('input');
      input.className = 'dlg__input';
      input.type = 'text';
      input.value = value;
      input.placeholder = placeholder;
      input.autocomplete = 'off';
      input.spellcheck = false;
      box.append(input);
    }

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

    const ok = () => {
      if (input) {
        const v = input.value.trim();
        if (!v) {
          input.classList.add('is-invalid');
          input.focus();
          return;
        }
        done(v);
      } else if (checkbox) {
        // 带勾选框时返回 {ok: true, checked}（取消仍然是 false）。
        done({ ok: true, checked: checkbox.checked });
      } else {
        done(true);
      }
    };
    const cancel = () => done(input ? null : false);

    if (showCancel) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'dlg__btn';
      b.textContent = cancelLabel;
      b.addEventListener('click', cancel);
      actions.append(b);
    }

    // 第三按钮（例如「修改维度…」）：不是确认也不是取消，
    // 单独返回一个值，让调用方接着开另一个弹窗。
    if (extraLabel) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'dlg__btn';
      b.textContent = extraLabel;
      b.addEventListener('click', () => done(extraValue));
      actions.append(b);
    }

    // 复制按钮故意**不关窗**：用户复制完通常还要对着这条提示再看一眼。
    // 复制完把按钮字换成「已复制」，两秒后换回来 —— 否则看不出有没有生效，
    // 用户会反复点。
    if (copyLabel && copyText) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'dlg__btn';
      b.textContent = copyLabel;
      b.addEventListener('click', async () => {
        const okCopy = await writeClipboard(copyText);
        b.textContent = okCopy ? copyDoneLabel : copyFailedLabel;
        setTimeout(() => { b.textContent = copyLabel; }, 2000);
      });
      actions.append(b);
    }

    const go = document.createElement('button');
    go.type = 'button';
    go.className = 'dlg__btn dlg__btn--primary' + (danger ? ' is-danger' : '');
    go.textContent = confirmLabel;
    go.addEventListener('click', ok);
    actions.append(go);
    box.append(actions);

    const onKey = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        cancel();
      } else if (e.key === 'Enter' && !input) {
        e.preventDefault();
        ok();
      }
    };
    document.addEventListener('keydown', onKey, true);

    if (input) {
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          ok();
        }
      });
      // 输入之后把"不能为空"的提示去掉
      input.addEventListener('input', () => input.classList.remove('is-invalid'));
    }

    // 点遮罩 = 取消（弹窗本身不消失）
    overlay.addEventListener('pointerdown', (e) => {
      if (e.target === overlay) cancel();
    });

    overlay.append(box);
    document.body.append(overlay);
    if (input) {
      input.focus();
      input.select();
    } else {
      go.focus();
    }
  });
}

/** 弹一个输入框。返回新名字；取消返回 null。 */
export function askText({ title, message = '', value = '', placeholder = '', confirmLabel = null }) {
  return dialog({
    title, message, value, placeholder,
    confirmLabel: confirmLabel || t('common.save'),
  });
}

/** 删除确认。返回 true / false。 */
export function confirmDelete({ title, message, confirmLabel = null }) {
  return dialog({
    title, message,
    confirmLabel: confirmLabel || t('common.delete'),
    danger: true,
  });
}

/**
 * 中性确认：不是删除，但会花钱 / 改结构，需要用户明确点头。
 * 与 confirmDelete 的区别只在视觉（不是红框），流程完全一样。
 * 返回 true / false；带 `extraLabel` 时也可能返回 `extraValue`。
 */
export function confirmAction({
  title, message = '', confirmLabel = null,
  cancelLabel = null,
  extraLabel = null, extraValue = 'extra',
  checkboxLabel = null, checkboxChecked = true,
}) {
  return dialog({
    title, message,
    confirmLabel: confirmLabel || t('common.ok'),
    ...(cancelLabel ? { cancelLabel } : {}),
    extraLabel, extraValue,
    checkboxLabel, checkboxChecked,
  });
}

/**
 * 只提示，不提供取消。
 *
 * 带 ``copyText`` 时多一个「复制」按钮 —— 报错弹窗用它把排障信息交给用户，
 * 用户贴回来，我们就不用去猜他手里是什么文件。
 */
export function info({ title, message, confirmLabel = null,
  copyLabel = null, copyText = '', extraClass = '' }) {
  return dialog({
    title, message,
    confirmLabel: confirmLabel || t('common.gotIt'),
    showCancel: false,
    copyLabel, copyText,
    copyDoneLabel: t('common.copied'),
    copyFailedLabel: t('common.copyFailed'),
    extraClass,
  });
}
