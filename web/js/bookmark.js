/* 「把网页对话存进 Recto」的引导对话框。
 *
 * 用户要做的只有一件事：把一个链接拖到书签栏。之后在任何豆包 / Kimi
 * 的对话页点一下书签，页面里的脚本就会把这场对话抓成结构化消息写进书库。
 *
 * 为什么书签能拿到粘贴拿不到的东西
 * --------------------------------
 * 剪贴板里只有渲染后的文字（没有角色、公式是碎的、虚拟滚动之外的内容
 * 根本不存在）。而在页面里跑脚本，读的是 DOM：消息节点分开、角色在
 * ``data-testid`` 上、原始 LaTeX 在 ``copy-text`` 属性里。
 */

import { t } from './i18n.js?v=5';
import { info } from './editmenu.js?v=48';

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}

/** 生成书签代码。token / 端口来自 /api/app/status。 */
export function bookmarkletCode({ port, token }) {
  const base = `http://127.0.0.1:${port}/paste/extract.js?t=${encodeURIComponent(token)}`;
  return "javascript:(function(){var s=document.createElement('script');"
    + `s.src='${base}';document.documentElement.appendChild(s);})()`;
}

export async function openBookmarkDialog() {
  let status = null;
  try {
    const res = await fetch('/api/app/status', { cache: 'no-store' });
    status = await res.json();
  } catch (e) {
    await info({ title: t('bm.title'), message: t('bm.failed') });
    return;
  }

  const code = bookmarkletCode({
    port: status.port, token: status.paste_token,
  });

  const overlay = el('div', 'dlg__overlay');
  const box = el('div', 'dlg dlg--import');
  box.setAttribute('role', 'dialog');
  box.setAttribute('aria-modal', 'true');

  const h = el('div', 'dlg__title', t('bm.title'));
  box.append(h);

  const intro = el('div', 'dlg__msg', t('bm.intro'));
  box.append(intro);

  // 拖拽目标：只能拖，不能在本页点（点了会让当前页去执行脚本）
  const link = document.createElement('a');
  link.className = 'dlg__btn dlg__btn--primary bm__drag';
  link.href = code;
  link.textContent = t('bm.drag');
  link.addEventListener('click', (e) => {
    e.preventDefault();
    copy(code);
  });
  const wrap = el('div', 'bm__dragwrap');
  wrap.append(link);

  const steps = el('ol', 'bm__steps');
  for (const key of ['bm.step1', 'bm.step2', 'bm.step3']) {
    steps.append(el('li', '', t(key)));
  }

  const hint = el('div', 'dlg__msg bm__hint', t('bm.hint'));

  const actions = el('div', 'dlg__actions');
  const copyBtn = el('button', 'dlg__btn', t('bm.copy'));
  copyBtn.type = 'button';
  copyBtn.addEventListener('click', async () => {
    const ok = await copy(code);
    copyBtn.textContent = ok ? t('bm.copied') : t('bm.copyFailed');
    setTimeout(() => { copyBtn.textContent = t('bm.copy'); }, 1600);
  });
  const close = el('button', 'dlg__btn dlg__btn--primary', t('common.gotIt'));
  close.type = 'button';
  const shut = () => {
    document.removeEventListener('keydown', onKey, true);
    overlay.remove();
  };
  close.addEventListener('click', shut);
  const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); shut(); } };
  document.addEventListener('keydown', onKey, true);
  overlay.addEventListener('pointerdown', (e) => { if (e.target === overlay) shut(); });

  actions.append(copyBtn, close);
  box.append(wrap, steps, hint, actions);
  overlay.append(box);
  document.body.append(overlay);
  close.focus();
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (e) {
    // 权限被拒时退回 textarea + execCommand —— 旧浏览器 / 非安全上下文
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.append(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      return ok;
    } catch (e2) {
      return false;
    }
  }
}
