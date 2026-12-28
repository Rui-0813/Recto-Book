/* 「检查更新」的共用逻辑 —— 左栏底部和设置面板各有一个入口按钮。
 *
 * 只在用户点按钮时联网（GET /api/app/check-update）。发现新版本后把结果
 * 记在这里，两处按钮共享：一边查出来了，另一边打开时也直接显示「更新到」。
 * 页面不刷新就不会丢；刷新后重新检查即可，不落盘。
 */

import { t } from './i18n.js?v=5';
import { apiError } from './errors.js?v=1';
import { confirmAction } from './editmenu.js?v=48';

let found = null;   // {latest, current, url}

/** 已经发现的新版本（还没查过 / 已是最新 → null）。 */
export function foundUpdate() {
  return found;
}

/** 联网检查一次。失败抛 Error（message 已是当前语言的句子）。 */
export async function checkForUpdate() {
  let data;
  try {
    const res = await fetch('/api/app/check-update', { cache: 'no-store' });
    try {
      data = await res.json();
    } catch (_) {
      throw new Error('HTTP ' + res.status);
    }
  } catch (e) {
    if (e && e.message) throw e;
    throw new Error(String(e));
  }
  if (!data || !data.ok) {
    const err = new Error(apiError(data, 'err.http'));
    // 有错误码说明 message 已经是一句完整的中/英文案（如「检查更新失败：…」），
    // 调用方别再套一层「检查更新失败：」。
    err.code = (data && data.code) || '';
    throw err;
  }
  found = data.has_update
    ? { latest: data.latest, current: data.current, url: data.url || '' }
    : null;
  return data;
}

/** 先确认、再在浏览器里打开更新页面。
 *
 * 「更新」按钮不会自己下载或替换程序 —— 只是打开微软商店页（或
 * version.json 里指定的地址），由用户在商店里安装。所以打开前先让
 * 用户确认一次，说清楚接下来会发生什么、数据不受影响。
 */
export async function promptAndOpenUpdate(u) {
  if (!u || !u.url) return false;
  const ok = await confirmAction({
    title: t('settings.updatePromptTitle', { v: u.latest }),
    message: t('settings.updatePromptBody', { v: u.latest, cur: u.current }),
    confirmLabel: t('settings.updateOpenConfirm'),
  });
  if (!ok) return false;
  window.open(u.url, '_blank', 'noopener,noreferrer');
  return true;
}
