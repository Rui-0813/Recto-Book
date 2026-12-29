/* 导入外部导出文件（ChatGPT / Claude 的 json 或 zip）。
 *
 * 为什么用 XHR 而不是 fetch：
 *   **上传进度**。一份导出可以上百 MB，传到一半没有任何反馈，用户会以为
 *   界面卡死了。`XMLHttpRequest.upload.onprogress` 是唯一稳的进度来源。
 *
 * 为什么直接把 File 当请求体：
 *   浏览器会**流式**读磁盘发出，不会在 JS 里先 `file.text()` 生成一个
 *   同样大的字符串；服务端那边也是分块落临时文件。两边内存都与文件大小无关。
 *
 * 这里只负责「选文件之后」的交互：进度遮罩、结果确认、错误翻译。
 * 书架刷新和打开书由 main.js 通过 hooks 注入 —— 本模块不碰全局状态。
 */

import { t, fmtChars, lang } from './i18n.js?v=5';
import { apiError } from './errors.js?v=1';
import { confirmAction, info } from './editmenu.js?v=50';

//: 与后端 book/importer.py 的 MAX_RAW_BYTES 保持一致。
const MAX_BYTES = 256 * 1024 * 1024;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function makeOverlay(filename) {
  const overlay = el('div', 'dlg__overlay import-overlay');
  const box = el('div', 'dlg dlg--import');
  box.setAttribute('role', 'dialog');
  box.setAttribute('aria-modal', 'true');

  const title = el('h2', 'dlg__title', t('import.busyTitle'));
  title.id = 'import-title';
  box.setAttribute('aria-labelledby', 'import-title');

  const name = el('div', 'dlg__msg import__name', filename);
  const bar = el('div', 'import__bar');
  const fill = el('div', 'import__fill');
  bar.append(fill);
  const status = el('div', 'import__status', t('import.uploading'));
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');

  const actions = el('div', 'dlg__actions');
  const cancel = el('button', 'dlg__btn', t('import.cancel'));
  cancel.type = 'button';
  actions.append(cancel);

  box.append(title, name, bar, status, actions);
  overlay.append(box);

  const previous = document.activeElement;
  let abort = null;

  const close = () => {
    document.removeEventListener('keydown', onKey, true);
    overlay.remove();
    if (previous && typeof previous.focus === 'function') previous.focus();
  };
  const onKey = (ev) => {
    if (ev.key === 'Escape') {
      ev.preventDefault();
      doAbort();
    }
  };
  const doAbort = () => {
    if (abort) abort();
  };
  cancel.addEventListener('click', doAbort);

  document.body.append(overlay);
  document.addEventListener('keydown', onKey, true);
  cancel.focus();

  return {
    close,
    setProgress(ratio) {
      const pct = Math.max(0, Math.min(1, Number(ratio) || 0)) * 100;
      fill.style.width = `${pct.toFixed(1)}%`;
      if (pct < 100) {
        status.textContent = t('import.uploading')
          + ` ${Math.round(pct)}%`;
      }
    },
    setStatus(text) {
      status.textContent = text;
    },
    setAbort(fn) {
      abort = fn;
    },
  };
}

function upload(file, ui, url) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    let cancelled = false;

    ui.setAbort(() => {
      cancelled = true;
      xhr.abort();
      reject(Object.assign(new Error('aborted'), { aborted: true }));
    });

    xhr.open('POST', url);
    xhr.setRequestHeader('Content-Type',
      file.type || 'application/octet-stream');

    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && ev.total > 0) ui.setProgress(ev.loaded / ev.total);
    };
    // 传完了还要等服务端解析：大文件这一段可能比上传还久。
    xhr.upload.onload = () => {
      ui.setProgress(1);
      ui.setStatus(t('import.parsing'));
    };
    xhr.onload = () => {
      if (cancelled) return;
      let data = null;
      try {
        data = JSON.parse(xhr.responseText || '{}');
      } catch (e) {
        data = null;
      }
      if (xhr.status >= 200 && xhr.status < 300 && data && data.ok) {
        resolve(data);
        return;
      }
      reject({ payload: data, status: xhr.status });
    };
    xhr.onerror = () => {
      if (!cancelled) reject({ payload: null, status: 0 });
    };
    xhr.onabort = () => {
      if (!cancelled) reject(Object.assign(new Error('aborted'),
        { aborted: true }));
    };

    xhr.send(file);
  });
}

/**
 * 导入预览：让用户勾选要导入哪几段对话。
 *
 * **一段对话 = 一本书**：勾 5 段就生成 5 本。每行带「新书 / 将更新」
 * 标签；续聊是否更新由后端按稳定 source_id 判定，前端只负责展示。
 * 返回 ``null``（取消）或 ``{picks:[…]}``。
 */
function importPreview(preview) {
  return new Promise((resolve) => {
    const rows = preview.conversations || [];
    const selected = new Set(rows.map((r) => r.index));

    const overlay = el('div', 'dlg__overlay');
    const box = el('div', 'dlg dlg--wide');
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');

    box.append(el('div', 'dlg__title', t('import.previewTitle')));

    const msgParts = [t('import.previewMsg', {
      n: rows.length,
      messages: preview.message_count,
      chars: fmtChars(preview.chars),
    })];
    if (preview.skipped_conversations) {
      msgParts.push(t('import.previewSkipped', {
        n: preview.skipped_conversations,
      }));
    }
    box.append(el('div', 'dlg__msg', msgParts.join('\n')));
    box.append(el('div', 'dlg__msg', t('import.previewSplitNote')));

    const bar = el('div', 'imp-toolbar');
    const allWrap = el('label', 'imp-all');
    const all = document.createElement('input');
    all.type = 'checkbox';
    const allText = el('span', '', t('import.previewSelectAll'));
    allWrap.append(all, allText);
    const count = el('span', 'imp-count', '');
    bar.append(allWrap, count);
    box.append(bar);

    const list = el('div', 'imp-list');
    for (const r of rows) {
      const row = el('label', 'imp-row');
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = true;
      cb.addEventListener('change', () => {
        if (cb.checked) selected.add(r.index);
        else selected.delete(r.index);
        sync();
      });
      const main = el('div', 'imp-main');
      const titleRow = el('div', 'imp-title');
      titleRow.append(el('span', 'imp-title__text', r.title));
      if (r.will_update && r.existing) {
        titleRow.append(el('span', 'imp-badge imp-badge--update',
          t('import.previewWillUpdate', { book: r.existing.book_title })));
      } else if (r.legacy_merged && r.existing) {
        titleRow.append(el('span', 'imp-badge',
          t('import.previewLegacyMerged', { book: r.existing.book_title })));
      } else {
        titleRow.append(el('span', 'imp-badge',
          t('import.previewNewBook')));
      }
      main.append(titleRow, el('div', 'imp-snippet', r.preview || ''));
      const meta = el('div', 'imp-meta', t('import.previewRowMeta', {
        messages: r.messages, chars: fmtChars(r.chars),
      }));
      row.append(cb, main, meta);
      list.append(row);
    }
    box.append(list);

    const warn = el('div', 'imp-warn');
    box.append(warn);

    const actions = el('div', 'dlg__actions');
    const cancel = el('button', 'dlg__btn', t('common.cancel'));
    cancel.type = 'button';
    cancel.addEventListener('click', () => done(null));
    const go = el('button', 'dlg__btn dlg__btn--primary', '');
    go.type = 'button';
    actions.append(cancel, go);
    box.append(actions);

    const sync = () => {
      all.checked = selected.size === rows.length;
      all.indeterminate = selected.size > 0 && selected.size < rows.length;
      const chosen = rows.filter((r) => selected.has(r.index));
      const updates = chosen.filter((r) => r.will_update).length;
      count.textContent = t('import.previewBooks', {
        n: chosen.length, created: chosen.length - updates, updated: updates,
      });
      go.textContent = t('import.previewImport', { n: chosen.length });
      warn.textContent = '';
    };

    all.addEventListener('change', () => {
      selected.clear();
      if (all.checked) rows.forEach((r) => selected.add(r.index));
      sync();
    });

    go.addEventListener('click', () => {
      if (!selected.size) {
        warn.textContent = t('import.previewEmpty');
        return;
      }
      done({ picks: [...selected].sort((a, b) => a - b) });
    });

    let settled = false;
    const done = (value) => {
      if (settled) return;
      settled = true;
      document.removeEventListener('keydown', onKey, true);
      overlay.remove();
      resolve(value);
    };
    const onKey = (ev) => {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        done(null);
      }
    };
    document.addEventListener('keydown', onKey, true);
    overlay.addEventListener('pointerdown', (ev) => {
      if (ev.target === overlay) done(null);
    });

    overlay.append(box);
    document.body.append(overlay);
    sync();
    go.focus();
  });
}

//: /api/app/status 只取一次 —— 报告里要版本号，但没必要每次报错都问一遍。
let statusPromise = null;

function appStatus() {
  if (!statusPromise) {
    statusPromise = fetch('/api/app/status', { cache: 'no-store' })
      .then((res) => res.json())
      .catch(() => null);
  }
  return statusPromise;
}

function safeJson(value) {
  try {
    return JSON.stringify(value);
  } catch (e) {
    return String(value);
  }
}

/**
 * 拼一份「贴回去就能看懂」的报告。
 *
 * 标签一律用英文：这份文本的读者是外部开发者（dev.to 的回复、issue），
 * 不该跟着界面语言走。内容只包含文件名、大小、错误码和后端给的结构摘要
 * —— **不含对话内容**，用户可以放心公开。
 */
async function buildReport(err, ctx) {
  const data = (err && err.payload) || {};
  const file = (ctx && ctx.file) || null;
  const status = await appStatus();
  const lines = [
    'Recto import report',
    '---',
    'app: ' + ((status && status.version) || '?'),
    'ui: ' + lang(),
    'os: ' + (navigator.userAgent || '?'),
    'stage: ' + ((ctx && ctx.stage) || '?'),
    'file: ' + (file ? file.name + ' (' + file.size + ' bytes)' : '?'),
    'http: ' + (err && err.status != null ? err.status : '?'),
    'code: ' + (data.code || '-'),
    'message: ' + (data.error || (err && err.message) || '-'),
  ];
  if (data.params) lines.push('params: ' + safeJson(data.params));
  // 后端给的「你的文件长什么样」：单层 zip / 分片 zip / 裸 json。
  if (data.diag) lines.push('diag: ' + data.diag);
  return lines.join('\n');
}

/**
 * 上传/解析失败的统一提示：原文一句 + 一个「复制错误信息」的按钮。
 *
 * 为什么要这个按钮
 * ----------------
 * 会来反馈导入失败的人，通常给不出我们真正需要的东西（版本、文件大小、
 * 压缩包结构）。让他手动拼，成功率近乎零；给一个按钮，成功率接近 100%。
 */
async function uploadFailed(err, ctx) {
  if (err && err.aborted) return false;       // 用户主动取消，不报错
  const data = err && err.payload;
  const report = await buildReport(err, ctx);
  await info({
    title: t('import.failedTitle'),
    message: (data ? apiError(data, 'err.import.failed') : t('err.import.failed'))
      + '\n\n' + t('import.reportHint'),
    copyLabel: t('import.copyReport'),
    copyText: report,
  });
  return false;
}

/**
 * 选完文件后的完整流程。返回后端摘要（取消则 null）。
 *
 * 两遍上传：第一遍只解析拿预览（不落盘），用户勾选后第二遍才写入。
 * 走的是 127.0.0.1，第二遍的传输开销可以忽略；换来的是服务端完全无状态，
 * 不用管暂存文件的过期和清理。
 *
 * hooks:
 *   onImported(result)  导入成功（包括重复）后先调它 —— 刷新书架
 *   openBook(bookId)    用户点「打开这本书」时调
 */
export async function openImport(file, hooks = {}) {
  if (!file) return null;

  if (file.size > MAX_BYTES) {
    await info({
      title: t('import.failedTitle'),
      message: t('err.import.too_big', {
        size: file.size, limit: MAX_BYTES,
      }),
    });
    return null;
  }

  const nameQuery = '?name=' + encodeURIComponent(file.name);
  let preview;
  let ui = makeOverlay(file.name);
  try {
    preview = await upload(file, ui, '/api/import/preview' + nameQuery);
  } catch (err) {
    ui.close();
    await uploadFailed(err, { file, stage: 'preview' });
    return null;
  }
  ui.close();

  const choice = await importPreview(preview);
  if (!choice) return null;

  let url = '/api/import' + nameQuery;
  const total = (preview.conversations || []).length;
  if (choice.picks && choice.picks.length !== total) {
    url += '&pick=' + choice.picks.join(',');
  }

  let result;
  ui = makeOverlay(file.name);
  ui.setStatus(t('import.writing'));
  try {
    result = await upload(file, ui, url);
  } catch (err) {
    ui.close();
    await uploadFailed(err, { file, stage: 'write' });
    return null;
  }
  ui.close();

  return finishImport(result, hooks);
}

/** 导入写盘之后的统一收尾：刷书架 + 结果弹窗 + 打开书。 */
async function finishImport(result, hooks = {}) {
  // 先把书架刷出来 —— 即使用户不打开，书也应该已经在那儿了。
  if (typeof hooks.onImported === 'function') {
    await hooks.onImported(result);
  }

  const books = Array.isArray(result.books) ? result.books : [];
  if (books.length > 1) {
    const created = books.filter((b) => b.status === 'created').length;
    const updated = books.filter((b) => b.status === 'updated').length;
    const duplicate = books.filter((b) => b.status === 'duplicate').length;
    const label = (s) => (s === 'updated' ? t('import.statusUpdated')
      : s === 'duplicate' ? t('import.statusDuplicate')
        : t('import.statusNew'));
    const lines = books.slice(0, 20)
      .map((b) => `· 《${b.title}》 — ${label(b.status)}`);
    const nothingNew = created + updated === 0;
    await info({
      title: nothingNew
        ? t('import.batchAllDuplicateTitle')
        : t('import.batchTitle'),
      message: (nothingNew
        ? t('import.batchAllDuplicateMsg', { n: books.length })
        : t('import.batchMsg', { created, updated, duplicate }))
        + (lines.length ? '\n\n' + lines.join('\n') : ''),
    });
    return result;
  }

  const one = books[0] || null;
  const bookTitle = one ? one.title : result.title;
  if (one && one.status === 'duplicate') {
    const open = await confirmAction({
      title: t('import.duplicateTitle'),
      message: t('import.duplicateMsg', { title: bookTitle }),
      confirmLabel: t('import.open'),
    });
    if (open && typeof hooks.openBook === 'function') {
      hooks.openBook(one.book_id);
    }
    return result;
  }
  if (one && one.status === 'updated') {
    const open = await confirmAction({
      title: t('import.updatedTitle'),
      message: t('import.updatedMsg', { title: bookTitle }),
      confirmLabel: t('import.open'),
    });
    if (open && typeof hooks.openBook === 'function') {
      hooks.openBook(one.book_id);
    }
    return result;
  }

  const open = await confirmAction({
    title: t('import.doneTitle'),
    message: t('import.doneMsg', {
      title: bookTitle,
      conversations: 1,
      messages: one ? one.messages : result.messages,
      chars: one ? one.chars : result.chars,
    }),
    confirmLabel: t('import.open'),
  });
  if (open && typeof hooks.openBook === 'function') {
    hooks.openBook(one ? one.book_id : result.book_id);
  }
  return result;
}

/** 分享导入的 JSON POST；错误形状与 upload() 对齐（{payload, status}）。 */
async function postShare(url, payload, signal) {
  let res;
  try {
    res = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
      signal,
    });
  } catch (err) {
    if (err && err.name === 'AbortError') {
      throw Object.assign(new Error('aborted'), { aborted: true });
    }
    throw { payload: null, status: 0 };
  }
  let data = null;
  try {
    data = await res.json();
  } catch (e) {
    data = null;
  }
  if (res.ok && data && data.ok) return data;
  throw { payload: data, status: res.status };
}

async function shareFailed(err) {
  const data = err && err.payload;
  await info({
    title: t('import.failedTitle'),
    message: data
      ? apiError(data, 'err.import.share_failed')
      : t('err.import.share_network'),
  });
  return false;
}

function fmtDuration(sec) {
  const s = Math.max(1, Math.round(Number(sec) || 1));
  if (s < 60) return t('import.estSeconds', { n: s });
  return t('import.estMinutes', { n: Math.max(1, Math.round(s / 60)) });
}

/**
 * 从 ChatGPT 公开分享链接导入。流程与 openImport 一致：
 * 抓页面拿预览（不落盘）→ 用户确认 → 抓取并写入 → 结果弹窗。
 * 链接是唯一的输入，不需要文件对象。
 */
export async function openImportShare(rawUrl, hooks = {}) {
  const url = String(rawUrl || '').trim();
  if (!url) return null;

  let preview;
  let ui = makeOverlay(url);
  ui.setStatus(t('import.shareFetching'));
  const ctrl = new AbortController();
  ui.setAbort(() => ctrl.abort());
  try {
    preview = await postShare('/api/import/share/preview', { url }, ctrl.signal);
  } catch (err) {
    ui.close();
    if (err && err.aborted) return null;
    await shareFailed(err);
    return null;
  }
  ui.close();

  const choice = await importPreview(preview);
  if (!choice) return null;

  const payload = { url };
  const total = (preview.conversations || []).length;
  if (choice.picks && choice.picks.length !== total) {
    payload.picks = choice.picks;
  }

  let result;
  ui = makeOverlay(url);
  ui.setStatus(t('import.shareImporting'));
  const ctrl2 = new AbortController();
  ui.setAbort(() => ctrl2.abort());
  try {
    result = await postShare('/api/import/share', payload, ctrl2.signal);
  } catch (err) {
    ui.close();
    if (err && err.aborted) return null;
    await shareFailed(err);
    return null;
  }
  ui.close();

  // 首次只下载前 40 张图；剩下的问一句要不要继续（不设时间上限）。
  const initial = result;
  if (result && Number(result.images_remaining) > 0 && !payload.all_images) {
    const remaining = Number(result.images_remaining) || 0;
    const more = await confirmAction({
      title: t('import.moreImagesTitle'),
      message: t('import.moreImagesMsg', {
        n: remaining,
        time: fmtDuration(result.image_estimate_seconds),
      }),
      confirmLabel: t('import.moreImagesContinue'),
      cancelLabel: t('import.moreImagesLater'),
    });
    if (more) {
      const busy = makeOverlay(url);
      busy.setStatus(t('import.moreImagesBusy'));
      const ctrl3 = new AbortController();
      busy.setAbort(() => ctrl3.abort());
      try {
        result = await postShare('/api/import/share', {
          url,
          all_images: true,
          session_id: result.session_id || '',
        }, ctrl3.signal);
      } catch (err) {
        busy.close();
        if (!(err && err.aborted)) await shareFailed(err);
        return finishImport(initial, hooks);
      }
      busy.close();
    }
  }
  return finishImport(result, hooks);
}
