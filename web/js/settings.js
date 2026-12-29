/* AI 服务设置面板。
 *
 * 为什么单独一个模块
 * ------------------
 * 后端已经有 `providers.py` 的预设表和 `/api/settings` 三个接口；
 * 这里只负责「把表单和接口接起来」。零依赖、零构建，和项目其余部分一致。
 *
 * 三条界面规矩
 * ------------
 *   · key 输入框永远是空的 —— 后端只回显掩码，绝不把 key 写回 DOM；
 *   · 留空保存 = 保持原 key，勾选「清除」才会删；
 *   · 所有文字用 textContent 写入，不拼 HTML（预设里的 hint 也不行）。
 */

import { t, lang, setLang } from './i18n.js?v=5';
import { apiError } from './errors.js?v=1';
import { confirmAction, info } from './editmenu.js?v=50';
import { foundUpdate, checkForUpdate, promptAndOpenUpdate } from './updatecheck.js?v=3';

let active = null;   // 当前打开的面板；重复点「设置」只聚焦，不重建
let seq = 0;         // 请求代际号：关闭/重开后，晚到的响应必须作废

/** 预设表里同时有中文和英文两套 label/hint，按当前界面语言挑一套。 */
function presetText(preset, field) {
  if (!preset) return '';
  if (lang() === 'en' && preset[field + '_en']) return preset[field + '_en'];
  return preset[field] || '';
}

const $el = (tag, className = '', text = null) => {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== null) node.textContent = text;
  return node;
};

async function readJson(res) {
  let data = null;
  try {
    data = await res.json();
  } catch (e) {
    throw new Error(t('settings.badJson', { status: res.status }));
  }
  if (!res.ok) throw new Error(apiError(data, 'err.settings.requestFailed'));
  return data;
}

async function getJson(url, signal) {
  return readJson(await fetch(url, { cache: 'no-store', signal }));
}

async function postJson(url, body, signal, headers = {}) {
  return readJson(await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...headers },
    body: JSON.stringify(body),
    signal,
  }));
}

export function openSettings(opts = {}) {
  if (active) {
    // 已经开着就别重建（重建会把用户填了一半的 key 弄丢）。
    // 但「从徽标点进来」时要能滚到授权区。
    if (opts.focusLicense) active.focusLicense?.();
    else active.providerSel.focus();
    return;
  }

  const restoreFocus = document.activeElement;
  const prevOverflow = document.body.style.overflow;
  document.body.style.overflow = 'hidden';

  // 请求代际号：关闭或重开后，晚到的响应必须作废。
  const gen = ++seq;

  const overlay = $el('div', 'dlg__overlay');
  const box = $el('div', 'dlg dlg--settings');
  box.setAttribute('role', 'dialog');
  box.setAttribute('aria-modal', 'true');
  box.setAttribute('aria-labelledby', 'settings-title');

  const title = $el('div', 'dlg__title', t('settings.title'));
  title.id = 'settings-title';

  const intro = $el('div', 'settings__msg', t('settings.intro', { file: 'settings.json' }));

  // ── 语言 ──────────────────────────────────────────────────────
  // 界面语言是**应用偏好**，和 AI 服务设置无关；但设置面板是全局唯一的
  // 入口，所以放在最上面。切换会整页重载（理由见 i18n.js 文件头）。
  const langSel = $el('select', 'settings__field');
  langSel.id = 'settings-language';
  const langHint = $el('div', 'settings__hint', t('settings.languageHint'));
  const langRow = $el('label', 'settings__row');
  langRow.append($el('span', 'settings__label', t('settings.language')), langSel);
  for (const [code, label] of [['zh', t('settings.langZh')], ['en', t('settings.langEn')]]) {
    const opt = $el('option', '', label);
    opt.value = code;
    langSel.append(opt);
  }
  langSel.value = lang();

  const alertEl = $el('div', 'settings__alert');
  alertEl.hidden = true;
  alertEl.setAttribute('role', 'alert');

  // ── 服务商 ────────────────────────────────────────────────────
  const providerSel = $el('select', 'settings__field');
  providerSel.id = 'settings-provider';
  const providerRow = $el('label', 'settings__row');
  providerRow.append($el('span', 'settings__label', t('settings.provider')), providerSel);

  const hintText = $el('span');
  const priceLink = $el('a', 'settings__price-link', t('settings.pricingLink'));
  priceLink.target = '_blank';
  priceLink.rel = 'noopener noreferrer';
  const providerHint = $el('div', 'settings__hint');
  providerHint.append(hintText, priceLink);

  // ── 地址 / 模型 / key ─────────────────────────────────────────
  const baseUrl = $el('input', 'settings__field');
  baseUrl.id = 'settings-base-url';
  baseUrl.type = 'text';
  baseUrl.autocomplete = 'off';
  baseUrl.spellcheck = false;
  const baseRow = $el('label', 'settings__row');
  baseRow.append($el('span', 'settings__label', t('settings.baseUrl')), baseUrl);

  const model = $el('input', 'settings__field');
  model.id = 'settings-model';
  model.type = 'text';
  model.autocomplete = 'off';
  model.spellcheck = false;
  const modelRow = $el('label', 'settings__row');
  modelRow.append($el('span', 'settings__label', t('settings.model')), model);

  const keyInput = $el('input', 'settings__field');
  keyInput.id = 'settings-api-key';
  keyInput.type = 'password';
  keyInput.autocomplete = 'new-password';
  keyInput.spellcheck = false;
  const keyRow = $el('label', 'settings__row');
  keyRow.append($el('span', 'settings__label', t('settings.apiKey')), keyInput);

  const clearCheck = $el('input');
  clearCheck.type = 'checkbox';
  clearCheck.id = 'settings-clear-key';
  const clearLabel = $el('label', 'settings__check');
  clearLabel.append(clearCheck, document.createTextNode(t('settings.clearKey')));
  clearLabel.hidden = true;

  // ── 测试连接 ──────────────────────────────────────────────────
  const testBtn = $el('button', 'dlg__btn', t('settings.test'));
  testBtn.type = 'button';
  const statusEl = $el('div', 'settings__status');
  statusEl.setAttribute('role', 'status');
  statusEl.setAttribute('aria-live', 'polite');
  const testRow = $el('div', 'settings__testrow');
  testRow.append(testBtn, statusEl);

  // ── 更新价目 ──────────────────────────────────────────────────
  // 联网拉一次公开价库（约 3 MB，几十秒）。所以它是**按钮**，不是
  // 算钱前自动调用 —— 费用计算永远只读本地缓存。
  const priceBtn = $el('button', 'dlg__btn', t('settings.priceRefresh'));
  priceBtn.type = 'button';
  const priceStatusEl = $el('div', 'settings__status');
  priceStatusEl.setAttribute('role', 'status');
  priceStatusEl.setAttribute('aria-live', 'polite');
  const priceRow = $el('div', 'settings__testrow');
  priceRow.append(priceBtn, priceStatusEl);
  const priceInfoEl = $el('div', 'settings__ready');

  const readyEl = $el('div', 'settings__ready');

  // ── 授权 ──────────────────────────────────────────────────────
  // 授权是**产品级**状态，与 AI 服务配置无关：没配 key 也能先激活，
  // 激活了也不代表 key 配好了。所以单独一块，不塞进服务商表单。
  const licenseBox = $el('div', 'settings__license');
  const licenseTitle = $el('div', 'settings__section', t('settings.license'));
  const licenseInfoEl = $el('div', 'settings__ready');
  const licenseIdEl = $el('div', 'settings__ready');
  licenseIdEl.hidden = true;

  const licenseCode = $el('textarea', 'settings__field settings__code');
  licenseCode.id = 'settings-license-code';
  licenseCode.rows = 3;
  licenseCode.autocomplete = 'off';
  licenseCode.spellcheck = false;
  licenseCode.placeholder = t('settings.licensePlaceholder');
  const licenseCodeRow = $el('label', 'settings__row settings__row--top');
  licenseCodeRow.append(
    $el('span', 'settings__label', t('settings.licenseCode')), licenseCode);

  const licenseBtn = $el('button', 'dlg__btn dlg__btn--primary',
                          t('settings.licenseActivate'));
  licenseBtn.type = 'button';
  const licenseRemoveBtn = $el('button', 'dlg__btn', t('settings.licenseRemove'));
  licenseRemoveBtn.type = 'button';
  licenseRemoveBtn.hidden = true;
  const licenseStatusEl = $el('div', 'settings__status');
  licenseStatusEl.setAttribute('role', 'status');
  licenseStatusEl.setAttribute('aria-live', 'polite');
  const licenseRow = $el('div', 'settings__testrow');
  licenseRow.append(licenseBtn, licenseRemoveBtn, licenseStatusEl);

  const licenseHint = $el('div', 'settings__hint', t('settings.licenseHint'));
  const licensePurchaseEl = $el('div', 'settings__hint');

  licenseBox.append(licenseTitle, licenseInfoEl, licenseIdEl, licenseCodeRow,
                    licenseRow, licenseHint, licensePurchaseEl);

  // ── Claude Code 聊天记录存档 ─────────────────────────────────
  // Claude Code 默认 30 天清理本机会话；Recto 是实时读的，源没了书就没了。
  // 这一块控制「每次打开 Recto 时自动备份」，并提示「固定某本书」的入口。
  const claudeTitle = $el('div', 'settings__section', t('settings.claudeBackup'));
  const claudeStatusEl = $el('div', 'settings__ready');
  const claudeCountEl = $el('div', 'settings__ready');
  const claudeLastEl = $el('div', 'settings__ready');
  const claudeAuto = document.createElement('input');
  claudeAuto.type = 'checkbox';
  claudeAuto.id = 'settings-claude-auto';
  const claudeAutoLabel = $el('label', 'settings__check');
  claudeAutoLabel.append(claudeAuto,
                         document.createTextNode(t('settings.claudeBackupAuto')));
  const claudeNowBtn = $el('button', 'dlg__btn', t('settings.claudeBackupNow'));
  claudeNowBtn.type = 'button';
  const claudeRunStatus = $el('div', 'settings__status');
  claudeRunStatus.setAttribute('role', 'status');
  claudeRunStatus.setAttribute('aria-live', 'polite');
  const claudeRow = $el('div', 'settings__testrow');
  claudeRow.append(claudeNowBtn, claudeRunStatus);
  const claudeHint = $el('div', 'settings__hint', t('settings.claudeBackupHint'));
  const claudePinHint = $el('div', 'settings__hint', t('settings.claudeBackupPinHint'));
  const claudeConfig = $el('div', 'settings__hint', t('settings.claudeBackupConfig'));
  const claudeCopyBtn = $el('button', 'dlg__btn', t('settings.claudeBackupCopy'));
  claudeCopyBtn.type = 'button';
  const claudeConfigRow = $el('div', 'settings__testrow');
  claudeConfigRow.append(claudeCopyBtn, claudeConfig);
  const claudeBox = $el('div', 'settings__backup');
  claudeBox.append(claudeTitle, claudeStatusEl, claudeCountEl, claudeLastEl,
                   claudeAutoLabel, claudeRow, claudeHint, claudePinHint,
                   claudeConfigRow);

  // ── 应用信息 / 退出 ──────────────────────────────────────────
  // 关掉标签页 **不等于** 退出：本地服务还在后台跑，用户会以为已经关了。
  // 所以设置面板是唯一明确的退出入口，而且必须二次确认。
  const appTitle = $el('div', 'settings__section', t('settings.app'));
  const appVersionEl = $el('div', 'settings__ready');
  // 检查更新：点了才联网。发现新版本后同一个按钮变成「更新到 x.y.z」，
  // 再点就在新标签页打开商店页（或 version.json 里指定的地址）。
  const updateBtn = $el('button', 'dlg__btn', t('settings.checkUpdate'));
  updateBtn.type = 'button';
  const updateStatusEl = $el('div', 'settings__status');
  updateStatusEl.setAttribute('role', 'status');
  updateStatusEl.setAttribute('aria-live', 'polite');
  const updateRow = $el('div', 'settings__testrow');
  updateRow.append(updateBtn, updateStatusEl);
  const dataPathEl = $el('code', 'settings__path', '—');
  const dataRow = $el('div', 'settings__row');
  dataRow.append($el('span', 'settings__label', t('settings.dataDir')), dataPathEl);
  const appHint = $el('div', 'settings__hint', t('settings.appHint'));

  const quitBtn = $el('button', 'dlg__btn', t('settings.quit'));
  quitBtn.type = 'button';
  const quitStatusEl = $el('div', 'settings__status');
  quitStatusEl.setAttribute('role', 'status');
  quitStatusEl.setAttribute('aria-live', 'polite');
  const quitRow = $el('div', 'settings__testrow');
  quitRow.append(quitBtn, quitStatusEl);

  // ── 底部按钮 ──────────────────────────────────────────────────
  const cancelBtn = $el('button', 'dlg__btn', t('settings.close'));
  cancelBtn.type = 'button';
  const saveBtn = $el('button', 'dlg__btn dlg__btn--primary', t('settings.save'));
  saveBtn.type = 'button';
  const actions = $el('div', 'dlg__actions');
  actions.append(cancelBtn, saveBtn);

  box.append(title, langRow, langHint, intro, alertEl, providerRow, providerHint,
             baseRow, modelRow, keyRow, clearLabel, testRow,
             priceRow, priceInfoEl, readyEl, licenseBox, claudeBox,
             appTitle, appVersionEl, updateRow, dataRow, appHint, quitRow, actions);
  overlay.append(box);
  document.body.append(overlay);

  const state = {
    gen, overlay, box, prevOverflow, restoreFocus,
    providerSel, hintText, priceLink, baseUrl, model, keyInput,
    clearCheck, clearLabel, testBtn, saveBtn, cancelBtn,
    statusEl, alertEl, readyEl, priceBtn, priceStatusEl, priceInfoEl,
    licenseBox, licenseInfoEl, licenseIdEl, licenseCodeRow, licenseCode,
    licenseBtn, licenseRemoveBtn, licenseStatusEl, licenseHint,
    licensePurchaseEl,
    claudeBox, claudeStatusEl, claudeCountEl, claudeLastEl, claudeAuto,
    claudeAutoLabel, claudeNowBtn, claudeRunStatus, claudeCopyBtn,
    appVersionEl, updateBtn, updateStatusEl, updateInfo: null,
    checkingUpdate: false, dataPathEl, quitBtn, quitStatusEl,
    providers: {}, lastProvider: '', hasKey: false,
    licenseActive: false,
    busy: false, abort: null,
  };
  active = state;

  // ── 小工具 ────────────────────────────────────────────────────
  const showAlert = (text) => {
    state.alertEl.textContent = text || '';
    state.alertEl.hidden = !text;
  };

  const setStatus = (text, kind = '') => {
    state.statusEl.textContent = text || '';
    state.statusEl.className = 'settings__status' + (kind ? ' is-' + kind : '');
  };

  const renderReady = (ready) => {
    if (!ready) {
      state.readyEl.textContent = '';
      state.readyEl.className = 'settings__ready';
      return;
    }
    // 就绪时显示「服务商 · 模型」；服务商名要按当前语言挑，
    // 不能直接用后端下发的中文 label。
    const preset = state.providers[ready.provider];
    const label = preset
      ? presetText(preset, 'label')
      : t('settings.unknownProvider', { name: ready.provider || '' });
    const msg = ready.ok
      ? `${label} · ${ready.model}`
      : apiError(ready, 'err.http');
    state.readyEl.textContent = ready.ok
      ? t('settings.statusReady', { msg })
      : t('settings.statusNotReady', { msg });
    state.readyEl.className = 'settings__ready' + (ready.ok ? '' : ' is-bad');
  };

  const setBusy = (which, on) => {
    state.busy = on;
    state.testBtn.disabled = on;
    state.saveBtn.disabled = on;
    state.priceBtn.disabled = on;
    state.licenseBtn.disabled = on;
    state.licenseRemoveBtn.disabled = on;
    state.licenseCode.disabled = on;
    state.testBtn.textContent = on && which === 'test'
      ? t('settings.testing') : t('settings.test');
    state.saveBtn.textContent = on && which === 'save'
      ? t('settings.saving') : t('settings.save');
    state.priceBtn.textContent = on && which === 'price'
      ? t('settings.priceUpdating') : t('settings.priceRefresh');
    state.licenseBtn.textContent = on && which === 'license'
      ? t('settings.licenseActivating') : t('settings.licenseActivate');
    state.licenseRemoveBtn.textContent = on && which === 'license-remove'
      ? t('settings.licenseRemoving') : t('settings.licenseRemove');
  };

  const renderPrices = (prices) => {
    const p = prices || {};
    if (!p.available) {
      state.priceInfoEl.textContent = t('settings.priceEmpty');
      return;
    }
    // 时间戳是 ISO 的 "2026-10-21T19:58:00"；只显示到分钟就够。
    const when = String(p.updated_at || '').replace('T', ' ').slice(0, 16);
    state.priceInfoEl.textContent = t('settings.priceUpdated', {
      when: when || '?', n: p.models || 0,
    });
  };

  // ── 授权 ──────────────────────────────────────────────────────
  const setLicenseStatus = (text, kind = '') => {
    state.licenseStatusEl.textContent = text || '';
    state.licenseStatusEl.className =
      'settings__status' + (kind ? ' is-' + kind : '');
  };

  const renderLicense = (st) => {
    const active = !!(st && st.active);
    // 老后端没有 trial 字段：按「未激活」显示，行为与 0.3.x 一致。
    const trial = (st && st.trial) || null;
    const trialState = trial ? String(trial.state || '') : '';
    state.licenseActive = active;

    if (active) {
      state.licenseInfoEl.textContent = t('settings.licenseActive', {
        email: st.email || '—',
        edition: st.edition || 'pro',
        issued: st.issued || '—',
      });
      state.licenseInfoEl.className = 'settings__ready';
    } else if (trialState === 'active') {
      state.licenseInfoEl.textContent = t('settings.licenseTrial', {
        n: Number(trial.days_left) || 0,
        date: trial.expires_date || '—',
      });
      // 试用不是「出错」，用正常色；只剩最后一天也不必吓人。
      state.licenseInfoEl.className = 'settings__ready';
    } else if (trialState === 'unused') {
      state.licenseInfoEl.textContent = t('settings.licenseTrialUnused');
      state.licenseInfoEl.className = 'settings__ready';
    } else if (trialState === 'expired') {
      state.licenseInfoEl.textContent = t('settings.licenseTrialExpired');
      state.licenseInfoEl.className = 'settings__ready is-bad';
    } else {
      state.licenseInfoEl.textContent = t('settings.licenseInactive');
      state.licenseInfoEl.className = 'settings__ready is-bad';
    }

    state.licenseIdEl.hidden = !active;
    state.licenseIdEl.textContent = active
      ? t('settings.licenseId', { id: st.license_id || '—' }) : '';

    // 已激活时收起输入区；要换码先移除，避免两条授权并存产生歧义。
    state.licenseCodeRow.hidden = active;
    state.licenseBtn.hidden = active;
    state.licenseHint.hidden = active;
    state.licenseRemoveBtn.hidden = !active;

    // 购买入口：没有落地页时只给一句说明，绝不给死链接。
    state.licensePurchaseEl.replaceChildren();
    state.licensePurchaseEl.hidden = active;
    if (!active) {
      const url = String((st && st.purchase_url) || '');
      if (/^https:\/\//i.test(url)) {
        const link = $el('a', 'settings__price-link',
                         t('settings.licensePurchase'));
        link.href = url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        state.licensePurchaseEl.append(link);
      } else {
        state.licensePurchaseEl.textContent = t('settings.licensePurchaseSoon');
      }
    }

    // 文件损坏 / 过期 / 码无效：显示可翻译的原因。
    if (!active && st && st.error) {
      setLicenseStatus(apiError(st, 'err.license.required'), 'err');
    } else {
      setLicenseStatus('');
    }
  };

  const focusLicense = () => {
    if (state.licenseActive) {
      state.licenseRemoveBtn.scrollIntoView({ block: 'center' });
      state.licenseRemoveBtn.focus();
    } else {
      state.licenseBox.scrollIntoView({ block: 'center' });
      state.licenseCode.focus();
    }
  };

  const renderClaudeBackup = (st) => {
    if (!st) {
      state.claudeStatusEl.textContent = '';
      state.claudeCountEl.textContent = '';
      state.claudeLastEl.textContent = '';
      return;
    }
    const configured = !!st.configured;
    const auto = !!st.effective;
    state.claudeAuto.checked = auto;
    state.claudeStatusEl.textContent = configured
      ? (auto ? t('settings.claudeBackupOn') : t('settings.claudeBackupOff'))
      : t('settings.claudeBackupDefault');
    state.claudeStatusEl.className = 'settings__ready' + (auto ? '' : ' is-bad');
    state.claudeCountEl.textContent = t('settings.claudeBackupCount', {
      n: Number(st.backed_up) || 0,
    });
    state.claudeLastEl.textContent = st.last_run
      ? t('settings.claudeBackupLast', { time: st.last_run })
      : '';
  };

  const loadClaudeBackup = () => getJson('/api/claude-backup')
    .then((st) => {
      if (active && active.gen === gen) renderClaudeBackup(st);
    })
    .catch((e) => {
      if (!active || active.gen !== gen) return;
      state.claudeStatusEl.textContent = t('settings.claudeBackupReadFail', {
        msg: e && e.message ? e.message : String(e),
      });
      state.claudeStatusEl.className = 'settings__ready is-bad';
    });

  const runClaudeBackup = async () => {
    state.claudeNowBtn.disabled = true;
    state.claudeRunStatus.textContent = t('settings.claudeBackupRunning');
    try {
      const result = await postJson('/api/claude-backup/run', {});
      const n = (Number(result.copied) || 0) + (Number(result.skipped) || 0);
      state.claudeRunStatus.textContent = t('settings.claudeBackupDone', { n });
      await loadClaudeBackup();
    } catch (e) {
      state.claudeRunStatus.textContent = t('settings.claudeBackupError', {
        msg: e && e.message ? e.message : String(e),
      });
    } finally {
      state.claudeNowBtn.disabled = false;
    }
  };

  const copyClaudeConfig = async () => {
    try {
      await navigator.clipboard.writeText('"cleanupPeriodDays": 36500');
      state.claudeCopyBtn.textContent = t('settings.claudeBackupCopied');
      setTimeout(() => {
        state.claudeCopyBtn.textContent = t('settings.claudeBackupCopy');
      }, 1600);
    } catch (_) {
      // 剪贴板被拒时至少让用户能选中上面的配置自己复制。
    }
  };

  const activateLicense = async () => {
    const code = state.licenseCode.value.trim();
    if (!code) {
      setLicenseStatus(t('err.license.empty'), 'err');
      state.licenseCode.focus();
      return;
    }
    if (state.busy) return;
    showAlert('');
    setLicenseStatus('');
    setBusy('license', true);
    state.abort = new AbortController();
    const timer = setTimeout(() => state.abort?.abort(), 20_000);
    try {
      const res = await postJson('/api/license/activate', { code },
                                 state.abort.signal,
                                 { 'X-ACB-Action': 'license' });
      if (!active || active.gen !== gen) return;
      renderLicense(res.license || null);
      if (res.ok) {
        state.licenseCode.value = '';
        setLicenseStatus(t('settings.licenseActivated'), 'ok');
        document.dispatchEvent(new CustomEvent('acb:license-changed'));
      } else {
        setLicenseStatus(apiError(res, 'err.license.required'), 'err');
      }
    } catch (e) {
      if (!active || active.gen !== gen) return;
      setLicenseStatus(e.name === 'AbortError'
        ? t('settings.licenseTimeout')
        : t('settings.licenseActivateFail', { msg: e.message }), 'err');
    } finally {
      clearTimeout(timer);
      state.abort = null;
      setBusy('license', false);
    }
  };

  const removeLicense = async () => {
    if (state.busy || !state.licenseActive) return;
    const confirmed = await confirmAction({
      title: t('settings.licenseRemoveTitle'),
      message: t('settings.licenseRemoveBody'),
    });
    if (!confirmed) return;
    setLicenseStatus('');
    setBusy('license-remove', true);
    state.abort = new AbortController();
    try {
      const res = await postJson('/api/license/deactivate', {},
                                 state.abort.signal,
                                 { 'X-ACB-Action': 'license' });
      if (!active || active.gen !== gen) return;
      renderLicense(res.license || null);
      setLicenseStatus(t('settings.licenseRemoved'), 'ok');
      document.dispatchEvent(new CustomEvent('acb:license-changed'));
    } catch (e) {
      if (!active || active.gen !== gen) return;
      setLicenseStatus(t('settings.licenseRemoveFail', { msg: e.message }), 'err');
    } finally {
      state.abort = null;
      setBusy('license-remove', false);
    }
  };

  state.focusLicense = focusLicense;

  const updateKeyPlaceholder = () => {
    if (!state.hasKey) {
      state.keyInput.placeholder = t('settings.keyPlaceholder');
      return;
    }
    const masked = String(state.settings?.api_key || '');
    const tail = masked.length > 4 ? masked.slice(-4) : '';
    state.keyInput.placeholder = tail
      ? t('settings.keySavedTail', { tail })
      : t('settings.keySaved');
  };

  // ── 表单同步 ──────────────────────────────────────────────────
  const syncProvider = ({ initial = false } = {}) => {
    const key = state.providerSel.value;
    const next = state.providers[key] || {};
    const prev = state.providers[state.lastProvider] || {};

    if (!initial) {
      const base = state.baseUrl.value.trim();
      const modelName = state.model.value.trim();
      // 只在「空」或「仍是上一个预设值」时覆盖，保住用户手改的值。
      if (!base || base === (prev.base_url || '')) {
        state.baseUrl.value = next.base_url || '';
      }
      if (!modelName || modelName === (prev.model || '')) {
        state.model.value = next.model || '';
      }
    }

    state.baseUrl.placeholder = next.base_url || t('settings.basePlaceholder');
    state.model.placeholder = next.model || t('settings.modelPlaceholder');
    const hint = presetText(next, 'hint');
    state.hintText.textContent = hint;
    state.hintText.hidden = !hint;

    let href = '';
    try {
      const u = new URL(String(next.pricing_url || ''));
      if (u.protocol === 'https:') href = u.href;
    } catch (e) { /* 没有或不是合法 https 链接就不显示 */ }
    state.priceLink.hidden = !href;
    if (href) state.priceLink.href = href;
    else state.priceLink.removeAttribute('href');

    state.lastProvider = key;
  };

  const syncClear = () => {
    if (state.clearCheck.checked) state.keyInput.value = '';
    state.keyInput.disabled = state.clearCheck.checked;
  };

  const formPayload = () => ({
    engine: 'openai-compat',
    provider: state.providerSel.value,
    base_url: state.baseUrl.value.trim(),
    model: state.model.value.trim(),
    api_key: state.keyInput.value.trim(),   // 空 = 保持原 key
    clear_api_key: state.clearCheck.checked,
  });

  const validateBaseUrl = () => {
    const url = state.baseUrl.value.trim();
    if (url && !/^https?:\/\//i.test(url)) {
      showAlert(t('settings.badUrl'));
      state.baseUrl.focus();
      return false;
    }
    return true;
  };

  // ── 填充表单 ──────────────────────────────────────────────────
  const fillForm = (data, { focus = true } = {}) => {
    const settings = data.settings || {};
    state.settings = settings;
    state.providers = data.providers || {};
    state.hasKey = Boolean(settings.has_api_key);

    state.providerSel.replaceChildren();
    for (const [key, preset] of Object.entries(state.providers)) {
      const opt = $el('option', '', presetText(preset, 'label') || key);
      opt.value = key;
      state.providerSel.append(opt);
    }
    // 手工改过、服务商已不在表里：明确标出来，不静默改成别的。
    if (settings.provider && !state.providers[settings.provider]) {
      const opt = $el('option', '', t('settings.unknownProvider', { name: settings.provider }));
      opt.value = settings.provider;
      state.providerSel.append(opt);
    }
    state.providerSel.value = settings.provider || 'custom';

    state.baseUrl.value = settings.base_url || '';
    state.model.value = settings.model || '';
    state.keyInput.value = '';
    updateKeyPlaceholder();
    state.clearCheck.checked = false;
    state.clearLabel.hidden = !state.hasKey;

    syncProvider({ initial: true });
    syncClear();
    renderReady(data.ready);
    renderPrices(data.prices);

    const notes = [];
    if (settings.engine && settings.engine !== 'openai-compat') {
      notes.push(t('settings.oldEngine'));
    }
    if (data.load_error) {
      const msg = data.load_error_info
        ? apiError(data.load_error_info, 'err.settings.loadErrorDetail')
        : data.load_error;
      notes.push(t('settings.loadError', { msg }));
    }
    showAlert(notes.join('\n'));

    // 从徽标点进来时焦点要落在授权区，别被设置的默认焦点抢走。
    if (focus) state.providerSel.focus();
  };

  // ── 测试连接 ──────────────────────────────────────────────────
  const runTest = async () => {
    if (state.busy || !validateBaseUrl()) return;
    showAlert('');
    setBusy('test', true);
    setStatus(t('settings.connecting'), '');

    state.abort = new AbortController();
    const timer = setTimeout(() => state.abort?.abort(), 40_000);
    try {
      const res = await postJson('/api/settings/test', formPayload(), state.abort.signal);
      if (res.ok) {
        setStatus(t('settings.testOk', {
          model: res.model, ms: res.latency_ms, reply: res.reply,
        }), 'ok');
      } else {
        setStatus(t('settings.testFail', {
          msg: apiError(res, 'settings.unknownError'),
        }), 'err');
      }
    } catch (e) {
      setStatus(e.name === 'AbortError'
        ? t('settings.testTimeout')
        : t('settings.testError', { msg: e.message }), 'err');
    } finally {
      clearTimeout(timer);
      state.abort = null;
      setBusy('test', false);
    }
  };

  // ── 更新价目 ──────────────────────────────────────────────────
  const runPriceRefresh = async () => {
    if (state.busy) return;
    showAlert('');
    setBusy('price', true);
    state.priceStatusEl.textContent = t('settings.priceUpdating');
    state.priceStatusEl.dataset.state = '';

    // 下载约 3 MB，服务端会依次换镜像，总预算 100 s；客户端再留余量。
    state.abort = new AbortController();
    const timer = setTimeout(() => state.abort?.abort(), 120_000);
    try {
      const res = await postJson('/api/prices/refresh', {}, state.abort.signal);
      if (res.ok) {
        state.priceStatusEl.dataset.state = 'ok';
        state.priceStatusEl.textContent = t('settings.priceDone', { n: res.models });
        renderPrices({ available: true, updated_at: res.updated_at,
                       models: res.models });
      } else {
        state.priceStatusEl.dataset.state = 'err';
        state.priceStatusEl.textContent = t('settings.priceFail', {
          msg: apiError(res, res.error || 'network error'),
        });
      }
    } catch (e) {
      state.priceStatusEl.dataset.state = 'err';
      state.priceStatusEl.textContent = e.name === 'AbortError'
        ? t('settings.priceTimeout')
        : t('settings.priceFail', { msg: e.message });
    } finally {
      clearTimeout(timer);
      state.abort = null;
      setBusy('price', false);
    }
  };

  // ── 保存 ──────────────────────────────────────────────────────
  const save = async () => {
    if (state.busy || !validateBaseUrl()) return;
    showAlert('');
    setBusy('save', true);
    try {
      const res = await postJson('/api/settings', formPayload());
      const settings = res.settings || {};
      state.hasKey = Boolean(settings.has_api_key);
      state.settings = settings;
      state.keyInput.value = '';
      state.clearCheck.checked = false;
      state.clearLabel.hidden = !state.hasKey;
      state.keyInput.disabled = false;
      updateKeyPlaceholder();
      renderReady(res.ready);
      const loadMsg = res.load_error_info
        ? apiError(res.load_error_info, 'err.settings.loadErrorDetail')
        : res.load_error;
      showAlert(loadMsg ? t('settings.loadError', { msg: loadMsg }) : '');

      if (res.ready && res.ready.ok === false) {
        setStatus(t('settings.savedButUnavailable', {
          msg: apiError(res.ready, 'err.http'),
        }), 'err');
      } else {
        setStatus(t('settings.saved'), 'ok');
      }
      // 换了服务商/模型，「能不能看图」的结论可能变了 ——
      // 输入框那头据此重新拉一次能力，不用重开程序。
      document.dispatchEvent(new CustomEvent('acb:settings-changed'));
    } catch (e) {
      showAlert(t('settings.saveFail', { msg: e.message }));
    } finally {
      setBusy('save', false);
    }
  };

  // ── 退出程序 ──────────────────────────────────────────────────
  // 后端先回 {"ok":true} 再关服务，所以这里的 fetch 一定会拿到响应；
  // 拿到之后页面就是一个"孤儿"——服务没了，刷新也打不开。用 info()
  // 明确告诉用户已经退出，而不是留一个看起来还能点的界面。
  const quit = async () => {
    if (state.busy) return;
    state.quitBtn.disabled = true;
    state.quitStatusEl.className = 'settings__status';
    state.quitStatusEl.textContent = '';
    try {
      const yes = await confirmAction({
        title: t('settings.quitConfirmTitle'),
        message: t('settings.quitConfirmBody'),
        confirmLabel: t('settings.quit'),
      });
      if (!yes) return;

      state.quitStatusEl.textContent = t('settings.quitting');
      const res = await fetch('/api/app/quit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-ACB-Action': 'quit' },
        body: '{}',
      });
      if (!res.ok) throw new Error('HTTP ' + res.status);

      close();
      await info({ title: t('settings.quitDoneTitle'), message: t('settings.quitDone') });
    } catch (e) {
      state.quitStatusEl.className = 'settings__status is-err';
      state.quitStatusEl.textContent = t('settings.quitFail', { msg: e.message });
    } finally {
      state.quitBtn.disabled = false;
    }
  };

  // ── 检查更新 ──────────────────────────────────────────────────
  // 只在用户点按钮时联网。发现新版本后 updateInfo 有值，按钮变成
  // 「更新到 x.y.z」；再次点击先确认、再打开商店页，不再重复请求。
  const showUpdateFound = (u) => {
    state.updateInfo = {
      latest: u.latest, current: u.current, url: u.url || '',
    };
    state.updateBtn.textContent = t('settings.updateNow', { v: u.latest });
    state.updateBtn.classList.add('dlg__btn--primary');
    state.updateStatusEl.className = 'settings__status is-ok';
    state.updateStatusEl.textContent = t('settings.updateFound', {
      v: u.latest, cur: u.current,
    });
  };
  const runUpdateCheck = async () => {
    if (state.updateInfo) {
      await promptAndOpenUpdate(state.updateInfo);
      return;
    }
    if (state.checkingUpdate) return;
    state.checkingUpdate = true;
    state.updateBtn.disabled = true;
    state.updateBtn.textContent = t('settings.checkingUpdate');
    state.updateStatusEl.className = 'settings__status';
    state.updateStatusEl.textContent = '';
    try {
      const res = await checkForUpdate();
      if (!active || active.gen !== gen) return;
      if (res.has_update) {
        showUpdateFound(res);
      } else {
        state.updateStatusEl.className = 'settings__status is-ok';
        state.updateStatusEl.textContent = t('settings.upToDate', { v: res.current });
      }
    } catch (e) {
      if (!active || active.gen !== gen) return;
      const msg = e && e.code
        ? e.message
        : t('settings.updateFail', { msg: e.message });
      state.updateStatusEl.className = 'settings__status is-err';
      state.updateStatusEl.textContent = msg;
      info({ title: t('settings.updateFailTitle'), message: msg });
    } finally {
      if (active && active.gen === gen) {
        state.checkingUpdate = false;
        state.updateBtn.disabled = false;
        if (!state.updateInfo) state.updateBtn.textContent = t('settings.checkUpdate');
      }
    }
  };
  // 左栏底部已经查出新版本了：设置面板一打开就直接显示「更新到」。
  const knownUpdate = foundUpdate();
  if (knownUpdate) showUpdateFound(knownUpdate);

  // ── 关闭 / 焦点 ───────────────────────────────────────────────
  const close = () => {
    if (active !== state) return;
    if (state.abort) state.abort.abort();
    document.removeEventListener('keydown', onKey, true);
    state.overlay.remove();
    document.body.style.overflow = state.prevOverflow;
    active = null;
    if (state.restoreFocus && state.restoreFocus.focus) {
      try { state.restoreFocus.focus(); } catch (e) { /* 元素可能已不在 */ }
    }
  };

  const focusables = () => [...state.box.querySelectorAll(
    'button, input, select, a[href]')]
    .filter((n) => !n.disabled && n.offsetParent !== null);

  const onKey = (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      close();
      return;
    }
    if (e.key !== 'Tab') return;
    const list = focusables();
    if (!list.length) return;
    const first = list[0];
    const last = list[list.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  };

  // ── 绑定 ──────────────────────────────────────────────────────
  langSel.addEventListener('change', () => setLang(langSel.value));
  providerSel.addEventListener('change', () => syncProvider());
  clearCheck.addEventListener('change', syncClear);
  testBtn.addEventListener('click', runTest);
  priceBtn.addEventListener('click', runPriceRefresh);
  updateBtn.addEventListener('click', runUpdateCheck);
  licenseBtn.addEventListener('click', activateLicense);
  licenseRemoveBtn.addEventListener('click', removeLicense);
  quitBtn.addEventListener('click', quit);
  state.claudeNowBtn.addEventListener('click', runClaudeBackup);
  state.claudeCopyBtn.addEventListener('click', copyClaudeConfig);
  state.claudeAuto.addEventListener('change', async () => {
    const want = state.claudeAuto.checked;
    state.claudeAuto.disabled = true;
    try {
      const st = await postJson('/api/claude-backup', { auto_backup: want });
      renderClaudeBackup(st);
    } catch (e) {
      state.claudeRunStatus.textContent = t('settings.claudeBackupError', {
        msg: e && e.message ? e.message : String(e),
      });
      state.claudeAuto.checked = !want;
    } finally {
      state.claudeAuto.disabled = false;
    }
  });
  saveBtn.addEventListener('click', save);
  cancelBtn.addEventListener('click', close);
  overlay.addEventListener('pointerdown', (e) => {
    if (e.target === overlay) close();
  });
  document.addEventListener('keydown', onKey, true);

  clearCheck.disabled = false;
  cancelBtn.focus();

  // ── 读取设置 ──────────────────────────────────────────────────
  getJson('/api/settings')
    .then((data) => {
      if (!active || active.gen !== gen) return;   // 面板已关闭 / 重开
      // 路径以后端为准：开发时在仓库 library/，打包后在 %APPDATA%。
      // 只显示文件名——完整路径又长又容易把用户名带进截图。
      const base = String((data && data.settings_path) || '')
        .split(/[\\/]/).filter(Boolean).pop();
      if (base) {
        intro.textContent = t('settings.intro', { file: base });
      }
      fillForm(data, { focus: !opts.focusLicense });
    })
    .catch((e) => {
      if (!active || active.gen !== gen) return;
      showAlert(t('settings.readFail', { msg: e.message }));
      setStatus('', '');
    });

  // 授权状态也是独立请求：拿不到就按「未激活」显示，不影响其他设置。
  getJson('/api/license')
    .then((st) => {
      if (!active || active.gen !== gen) return;
      renderLicense(st);
      if (opts.focusLicense) focusLicense();
    })
    .catch(() => {
      if (!active || active.gen !== gen) return;
      renderLicense(null);
      if (opts.focusLicense) focusLicense();
    });

  // Claude Code 存档状态也是独立请求：旧后端没有这个接口时只影响这一块。
  loadClaudeBackup();

  // 应用状态是**独立**请求：它挂了不该让整个设置面板报错。
  // 旧后端没有这个接口时，版本和路径就保持占位符。
  getJson('/api/app/status')
    .then((st) => {
      if (!active || active.gen !== gen) return;
      state.appVersionEl.textContent = t('settings.version', { v: st.version || '?' });
      state.dataPathEl.textContent = st.data_home || '—';
      state.dataPathEl.title = st.data_home || '';
    })
    .catch(() => { /* 状态拿不到不影响设置 */ });
}
