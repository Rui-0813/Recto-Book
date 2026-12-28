/* 书内对话的**通信层** —— 输入框、POST、NDJSON 解析。
 *
 * 这里刻意不碰正文排版：怎么把 `delta` 变成 DOM，是 main.js 的事。
 * 于是这个模块只负责三件容易出错的事：
 *
 *   1. 懒创建：第一条消息才 POST /api/live/new
 *   2. NDJSON 逐行解析（按 \n 切，保留半行）
 *   3. 停止：abort 掉 fetch，服务端会看到断开并放弃这一轮
 *
 * 所有 UI 变化都通过回调交给 main.js —— live.js 不知道 `.md` / `measurePoints`
 * 是什么，main.js 也不需要知道 HTTP 流长什么样。
 */

import { t } from './i18n.js?v=5';
import { apiError } from './errors.js?v=1';

const JSON_HEADERS = { 'Content-Type': 'application/json' };

async function postJson(url, payload) {
  const res = await fetch(url, {
    method: 'POST',
    headers: JSON_HEADERS,
    body: JSON.stringify(payload || {}),
  });
  let data = {};
  try { data = await res.json(); } catch (_) { /* 非 JSON：下面按状态码报错 */ }
  if (!res.ok || data.error) {
    const err = new Error(apiError(data, 'err.http'));
    err.status = res.status;
    throw err;
  }
  return data;
}

/**
 * 装配对话输入框。
 *
 * 回调：
 *   onOpenBook(bookId)  草稿发出去之后，把新书打开（返回 Promise<bool>）
 *   onUserTurn(turn)    已有书里追加了一轮用户消息
 *   onStart / onDelta / onDone / onError / onAbort  流事件
 */
export function createLive({
  form, input, sendBtn, stopBtn, statusEl,
  attachBtn, fileInput, attachmentsEl, hintEl, boxEl, modeEl,
  onOpenBook, onUserTurn, onStart, onDelta, onDone, onError, onAbort,
  onBusyChange,
}) {
  let sessionId = '';
  let draft = false;
  //: 草稿是不是辅导模式。只在第一条消息之前有效 —— 会话建好后模式就固定了。
  let tutorDraft = false;
  let busy = false;
  let controller = null;
  let aborted = false;
  //: 这一轮回答是不是「重新规划」。它只在 /reply 的请求体里生效；
  //: 网络失败后点重试要沿用，普通消息发送时必须清掉，避免串到下一轮。
  let turnReplan = false;
  //: send() 的用户消息没写进盘时，把内容留在这里；错误条上的「重试」
  //: 要先把这条消息重新发出去，而不是只重发生成。
  let retrySend = null;

  // ── 待发送的图片 ──────────────────────────────────────────────
  // pending 里的每一项都已经压缩、转成 base64 —— 发送时直接取用。
  // 不在 submit 里现压：用户按了发送就不该再干等几秒。
  const pending = [];
  let preparing = 0;
  let vision = null;          // /api/settings 返回的 vision 段
  let visionPromise = null;

  function autosize() {
    input.style.height = 'auto';
    input.style.height = Math.min(160, input.scrollHeight) + 'px';
  }

  function setBusy(on) {
    busy = Boolean(on);
    sendBtn.disabled = busy;
    stopBtn.hidden = !busy;
    input.disabled = false;         // 忙的时候也能先把下一句打出来
    if (!busy) autosize();
    renderAttachments();            // 忙时锁住缩略图上的「×」
    if (onBusyChange) onBusyChange(busy);
  }

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text || '';
  }

  /** 草稿态的模式提示：只有「还没发第一条消息」时才显示。
   *  发出去之后模式已经写进会话，标签再由计划面板（阶段 2）接手。 */
  function applyDraftMode() {
    const on = Boolean(draft && tutorDraft);
    if (modeEl) modeEl.hidden = !on;
    input.placeholder = t(on ? 'composer.tutorPlaceholder'
                              : 'composer.placeholder');
  }

  // ── 图片：选文件 / 粘贴 / 拖入 ────────────────────────────────

  const MAX_PENDING = 4;                    // 一条消息的附件总数（图 + 文件）
  const MAX_SIDE = 1600;                    // 客户端先缩到这个尺寸
  const MAX_BYTES = 6 * 1024 * 1024;        // 压缩后仍超限就拒绝
  const MAX_INPUT_BYTES = 20 * 1024 * 1024; // 原文件超过这个大小直接不处理

  // ── 文件附件（和后端 live_files / file_text 的白名单一致）──
  const MAX_FILES = 3;                      // 文件单独再限一次
  const MAX_FILE_BYTES = 10 * 1024 * 1024;  // 和 live_files.MAX_FILE_BYTES 一致
  const FILE_EXTS = new Set([
    'pdf', 'docx', 'xlsx', 'pptx',
    'txt', 'md', 'markdown', 'csv', 'tsv', 'json', 'jsonl', 'log',
    'xml', 'yaml', 'yml', 'ini', 'toml', 'tex',
    'py', 'js', 'mjs', 'ts', 'tsx', 'jsx', 'java', 'c', 'cc', 'cpp',
    'h', 'hpp', 'cs', 'go', 'rs', 'rb', 'php', 'swift', 'kt', 'sql',
    'sh', 'bat', 'ps1',
  ]);

  function extOf(name) {
    const base = String(name || '');
    const i = base.lastIndexOf('.');
    return i >= 0 ? base.slice(i + 1).toLowerCase() : '';
  }

  function humanSize(bytes) {
    if (bytes >= 1024 * 1024) return (bytes / 1024 / 1024).toFixed(1) + ' MB';
    return Math.round(bytes / 1024) + ' KB';
  }

  function loadBitmap(file) {
    if (window.createImageBitmap) {
      return createImageBitmap(file).catch(() => loadViaImage(file));
    }
    return loadViaImage(file);
  }

  function loadViaImage(file) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      const url = URL.createObjectURL(file);
      img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
      img.onerror = () => { URL.revokeObjectURL(url); reject(new Error(t('composer.imageFailed'))); };
      img.src = url;
    });
  }

  function canvasBlob(canvas, mime, quality) {
    return new Promise((resolve, reject) => {
      canvas.toBlob((b) => (b ? resolve(b) : reject(new Error(t('composer.imageFailed')))),
        mime, quality);
    });
  }

  function blobData(blob) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => {
        const s = String(fr.result || '');
        const i = s.indexOf(',');
        resolve(i >= 0 ? s.slice(i + 1) : s);
      };
      fr.onerror = () => reject(new Error(t('composer.imageFailed')));
      fr.readAsDataURL(blob);
    });
  }

  /** 解码 → 缩到最长边 1600px → 重新编码（截图留 PNG，照片用 JPEG）。 */
  async function prepareImage(file) {
    if (file.size > MAX_INPUT_BYTES) {
      throw new Error(t('composer.imageTooLarge', { size: humanSize(file.size) }));
    }
    const bmp = await loadBitmap(file);
    const w0 = bmp.width || bmp.naturalWidth || 1;
    const h0 = bmp.height || bmp.naturalHeight || 1;
    const scale = Math.min(1, MAX_SIDE / Math.max(w0, h0));
    const w = Math.max(1, Math.round(w0 * scale));
    const h = Math.max(1, Math.round(h0 * scale));

    const canvas = document.createElement('canvas');
    canvas.width = w;
    canvas.height = h;
    canvas.getContext('2d').drawImage(bmp, 0, 0, w, h);
    if (bmp.close) bmp.close();

    // 截图里的文字用 JPEG 会糊，所以 PNG 优先；PNG 仍然太大时退回 JPEG。
    let mime = file.type === 'image/png' ? 'image/png' : 'image/jpeg';
    let blob = await canvasBlob(canvas, mime, 0.85);
    if (blob.size > MAX_BYTES && mime === 'image/png') {
      mime = 'image/jpeg';
      blob = await canvasBlob(canvas, mime, 0.85);
    }
    if (blob.size > MAX_BYTES) {
      throw new Error(t('composer.imageTooLarge', { size: humanSize(blob.size) }));
    }
    return {
      name: file.name || 'image',
      mime,
      data: await blobData(blob),
      w, h,
      preview: URL.createObjectURL(blob),
    };
  }

  /** 文件不压缩、不改写：原样读成 base64 交给服务端解析。
   *
   * 为什么不在浏览器里抽文字：PDF/Office 的解析规则必须只有**一份**，
   * 放在服务端才能同时被接口测试和卡片复用；前端各写一套迟早对不上。
   */
  async function prepareFile(file) {
    if (file.size > MAX_FILE_BYTES) {
      throw new Error(t('composer.fileTooLarge', { size: humanSize(file.size) }));
    }
    return {
      name: file.name || ('file.' + extOf(file.name)),
      mime: file.type || '',
      ext: extOf(file.name),
      data: await blobData(file),
      size: file.size,
    };
  }

  function removePending(item) {
    const i = pending.indexOf(item);
    if (i < 0) return;
    if (item.preview) URL.revokeObjectURL(item.preview);
    pending.splice(i, 1);
    renderAttachments();
    refreshVisionHint();
  }

  function clearPending() {
    for (const p of pending) {
      if (p.preview) URL.revokeObjectURL(p.preview);
    }
    pending.length = 0;
    renderAttachments();
    refreshVisionHint();
  }

  function renderAttachments() {
    if (!attachmentsEl) return;
    attachmentsEl.replaceChildren();
    attachmentsEl.hidden = !pending.length;
    for (const p of pending) {
      const chip = document.createElement('div');
      chip.className = 'composer__chip' + (p.working ? ' is-working' : '');
      if (p.kind === 'file') {
        chip.classList.add('composer__chip--file');
        const badge = document.createElement('span');
        badge.className = 'composer__chip-ext';
        badge.textContent = (p.ext || extOf(p.name) || 'file').toUpperCase();
        const meta = document.createElement('span');
        meta.className = 'composer__chip-name';
        meta.textContent = p.name || '';
        meta.title = p.name || '';
        const size = document.createElement('span');
        size.className = 'composer__chip-size';
        size.textContent = humanSize(Number(p.size) || 0);
        chip.append(badge, meta, size);
      } else if (p.preview) {
        const img = document.createElement('img');
        img.src = p.preview;
        img.alt = p.name || '';
        chip.append(img);
      }
      const x = document.createElement('button');
      x.type = 'button';
      x.textContent = '×';
      x.title = t('composer.removeImage');
      x.setAttribute('aria-label', t('composer.removeImage'));
      x.disabled = busy || p.working;
      x.addEventListener('click', () => removePending(p));
      chip.append(x);
      attachmentsEl.append(chip);
    }
    if (attachBtn) attachBtn.disabled = busy || pending.length >= MAX_PENDING;
  }

  async function addFiles(list) {
    const files = Array.from(list || []);
    if (!files.length || busy) return;
    ensureVision();
    for (const file of files) {
      if (pending.length >= MAX_PENDING) {
        setStatus(t('composer.imageTooMany', { max: MAX_PENDING }));
        break;
      }
      const isImage = /^image\//.test(file.type || '');
      let slot;
      if (isImage) {
        slot = { kind: 'image', working: true, name: file.name || 'image',
                 preview: '' };
      } else {
        const ext = extOf(file.name);
        if (!FILE_EXTS.has(ext)) {
          setStatus(t('composer.fileBadType'));
          continue;
        }
        if (pending.filter((p) => p.kind === 'file').length >= MAX_FILES) {
          setStatus(t('composer.fileTooMany', { max: MAX_FILES }));
          continue;
        }
        if (file.size > MAX_FILE_BYTES) {
          setStatus(t('composer.fileTooLarge', { size: humanSize(file.size) }));
          continue;
        }
        slot = { kind: 'file', working: true, name: file.name || ('file.' + ext),
                 ext, preview: '', size: file.size };
      }
      pending.push(slot);
      preparing += 1;
      renderAttachments();
      try {
        const ready = isImage ? await prepareImage(file) : await prepareFile(file);
        Object.assign(slot, ready, { working: false });
      } catch (e) {
        pending.splice(pending.indexOf(slot), 1);
        setStatus(e.message
          || t(isImage ? 'composer.imageFailed' : 'composer.fileFailed'));
      } finally {
        preparing -= 1;
        renderAttachments();
        refreshVisionHint();
      }
    }
    if (!preparing && pending.length) {
      const hasFile = pending.some((p) => p.kind === 'file');
      setStatus(t(hasFile ? 'composer.attachReady' : 'composer.imageReady',
                  { n: pending.length }));
    }
  }

  // ── 模型能不能看图 ────────────────────────────────────────────
  // 只做提示，不拦发送 —— 最终由后端判断（它才是能力表的唯一来源）。

  function ensureVision() {
    if (vision || visionPromise) return visionPromise || Promise.resolve(vision);
    visionPromise = fetch('/api/settings', { cache: 'no-store' })
      .then((r) => r.json())
      .then((d) => { vision = (d && d.vision) || null; refreshVisionHint(); return vision; })
      .catch(() => null)
      .finally(() => { visionPromise = null; });
    return visionPromise;
  }

  function refreshVisionHint() {
    if (!hintEl) return;
    const status = vision && vision.status;
    // 只有图片才受「模型能不能看图」限制；发文件不需要视觉能力。
    const hasImage = pending.some((p) => p.kind !== 'file');
    if (!hasImage || !status || status === 'yes') {
      hintEl.hidden = true;
      hintEl.textContent = '';
      hintEl.classList.remove('is-warning');
      return;
    }
    const model = (vision && vision.model) || '';
    hintEl.textContent = status === 'no'
      ? t('composer.visionNo', { model })
      : t('composer.visionUnknown', { model });
    hintEl.classList.add('is-warning');
    hintEl.hidden = false;
  }

  async function submit() {
    if (busy) return;
    // 图片还在压缩：这时候发出去只能带半截 base64。
    if (preparing > 0) {
      setStatus(t('composer.imagePreparing'));
      return;
    }
    const text = input.value.trim();
    if (!text && !pending.length) return;

    // 快照：发送期间用户还能往输入框里打字、也能删缩略图，
    // 但这一条消息必须发的是按下发送那一刻的内容。
    const images = pending.filter((p) => p.kind !== 'file');
    const files = pending.filter((p) => p.kind === 'file');
    const payload = { text };
    if (images.length) {
      payload.images = images.map((p) => ({
        name: p.name, mime: p.mime, data: p.data, w: p.w, h: p.h,
      }));
    }
    if (files.length) {
      payload.files = files.map((p) => ({
        name: p.name, mime: p.mime, data: p.data, size: p.size,
      }));
    }
    // 模式只在草稿的第一条消息里带一次；会话建好后由后端从 plan.json 认。
    if (draft && tutorDraft) payload.mode = 'tutor';

    input.value = '';
    autosize();
    setBusy(true);
    aborted = false;
    setStatus('');

    let userSaved = false;
    try {
      if (draft) {
        const r = await postJson('/api/live/new', payload);
        draft = false;
        sessionId = r.session_id;
        userSaved = true;            // 第一条消息已经落盘了
        clearPending();              // 已经进书了，缩略图不再需要
        // 第一条消息已经在盘上了：整本重开一次，让它按正常路径排进书里。
        const ok = await onOpenBook(r.book_id);
        if (!ok) throw new Error(t('live.bookOpenFailed'));
      } else {
        if (!sessionId) throw new Error(t('live.noSession'));
        const r = await postJson(`/api/live/${sessionId}/message`, payload);
        onUserTurn(r);
        userSaved = true;
        clearPending();
      }
      // 输入框发的是普通消息，不能沿用上一次「重新规划」的标记。
      turnReplan = false;
      await reply();
    } catch (e) {
      if (aborted) {
        onAbort();
      } else {
        // 用户消息**没写进盘**（断网 / 409 / 新建失败）：把刚打的字放回输入框，
        // 图片也原样留在缩略图条里，否则它们就这么消失了。
        // 已经写进盘的不还原 —— 书里已经有这一句/这张图。
        if (!userSaved) {
          if (!input.value.trim()) input.value = text;
        } else if (draft) {
          draft = false;
        }
        onError(e);
      }
    } finally {
      setBusy(false);
      renderAttachments();
      refreshVisionHint();
    }
  }

  /** 直接以当前会话发一条消息（计划面板的「重新规划」用）。
   *
   * 和 submit() 的区别：
   *   · 不读输入框、不带走待发送的图片 / 文件 —— 这是程序发起的一条消息；
   *   · 必须已经有一个会话（草稿不行）；
   *   · 可以带 ``replan``，只影响紧接着的那一次 ``/reply``。
   *
   * 返回 ``false`` 表示当前状态根本发不了（忙、草稿、没有 sid），
   * 调用方不用再等；其余情况错误都通过 ``onError`` 汇报。
   */
  async function send(text, { replan = false } = {}) {
    const body = String(text || '').trim();
    if (!body || busy || preparing > 0 || draft || !sessionId) return false;
    setBusy(true);
    aborted = false;
    turnReplan = Boolean(replan);
    setStatus('');
    let userSaved = false;
    try {
      const r = await postJson(`/api/live/${sessionId}/message`,
                               { text: body });
      userSaved = true;
      retrySend = null;
      onUserTurn(r);
      await reply();
      return true;
    } catch (e) {
      if (aborted) {
        onAbort();
      } else {
        // 消息本身没进书：记下来，让「重试」重发这一条。
        // 已经进书的只重生成回复，不重复写用户消息。
        if (!userSaved) retrySend = { text: body, replan: Boolean(replan) };
        onError(e);
      }
      return true;
    } finally {
      setBusy(false);
      refreshVisionHint();
    }
  }

  async function reply() {
    const ctl = new AbortController();
    controller = ctl;
    try {
      const res = await fetch(`/api/live/${sessionId}/reply`, {
        method: 'POST',
        headers: JSON_HEADERS,
        body: JSON.stringify(turnReplan ? { replan: true } : {}),
        signal: ctl.signal,
      });
      if (!res.ok) {
        let data = {};
        try { data = await res.json(); } catch (_) { /* 非 JSON */ }
        throw new Error(apiError(data, 'err.http'));
      }
      if (!res.body) throw new Error(t('live.noStream'));

      const reader = res.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buf = '';

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });

        // 按行切；**最后半行留在 buf 里** —— 一次 read 不保证读到整行。
        let nl;
        while ((nl = buf.indexOf('\n')) >= 0) {
          const line = buf.slice(0, nl).trim();
          buf = buf.slice(nl + 1);
          if (line) handle(JSON.parse(line));
        }
      }
      const tail = buf.trim();
      if (tail) handle(JSON.parse(tail));
    } finally {
      if (controller === ctl) controller = null;
    }
  }

  function handle(ev) {
    switch (ev && ev.type) {
      case 'start': onStart(ev); break;
      case 'delta': onDelta(ev); break;
      case 'done':
        // 这一轮已经完整结束：重新规划标记不能留给下一轮。
        turnReplan = false;
        retrySend = null;
        onDone(ev);
        // 第一次成功对话会开始试用计时，刷新右下角徽标。
        document.dispatchEvent(new CustomEvent('acb:license-changed'));
        break;
      case 'error':
        // 抛出去让 submit / retry 统一走 onError，只报一次。
        throw new Error(apiError(ev, 'live.aiError'));
      default: break;             // 将来加事件类型时，旧前端不会炸
    }
  }

  /** 停止当前生成。服务端收到断开后不会保存半截回答。 */
  function abort() {
    if (!controller) return;
    aborted = true;
    controller.abort();
  }

  /** 错误条上的「重试」。
   *
   * 两种情况：
   *   · 会话还没建成（草稿发送失败）→ 重新走一遍 submit（输入框里已还原那句话）
   *   · 会话已在、只是回答失败 → 只重发回答，不重复写用户消息
   */
  async function retry() {
    if (busy) return;
    // 程序发起的那条消息根本没写进盘：先把消息重发一遍。
    if (retrySend) {
      const pendingSend = retrySend;
      retrySend = null;
      await send(pendingSend.text, { replan: pendingSend.replan });
      return;
    }
    if (draft || !sessionId) {
      await submit();
      return;
    }
    setBusy(true);
    aborted = false;
    setStatus('');
    try {
      await reply();
    } catch (e) {
      if (aborted) onAbort();
      else onError(e);
    } finally {
      setBusy(false);
    }
  }

  function startDraft({ tutor = false } = {}) {
    abort();
    clearPending();       // 换了一本书：绝不能把上一本的图带过去
    sessionId = '';
    draft = true;
    tutorDraft = Boolean(tutor);
    turnReplan = false;
    retrySend = null;
    setStatus('');
    setBusy(false);
    applyDraftMode();
  }

  function attach(sid) {
    // ⚠ **不要在这里 setBusy(false)**：草稿的第一条消息是在 submit() 里
    // 「先建会话 → 打开书 → 再开始 reply」，openBook 会顺手调 attach。
    // 如果它把 busy 清掉，流输期间「停止」按钮就没了，用户以为停不下来。
    abort();
    clearPending();       // 草稿的图已经随第一条消息进书了；其余场景也不该带走
    sessionId = String(sid || '');
    draft = false;
    tutorDraft = false;   // 模式已经写进会话，草稿提示不再需要
    turnReplan = false;
    retrySend = null;
    setStatus('');
    applyDraftMode();
  }

  function reset() {
    abort();
    clearPending();
    sessionId = '';
    draft = false;
    tutorDraft = false;
    turnReplan = false;
    retrySend = null;
    setStatus('');
    setBusy(false);
    applyDraftMode();
  }

  form.addEventListener('submit', (e) => {
    e.preventDefault();
    submit();
  });

  input.addEventListener('keydown', (e) => {
    // isComposing：中文输入法选字时的 Enter 是「确认候选词」，不是发送。
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      submit();
    }
  });
  input.addEventListener('input', autosize);
  stopBtn.addEventListener('click', abort);

  // ── 图片入口：选文件 / 粘贴 / 拖入 ─────────────────────────────

  if (attachBtn && fileInput) {
    attachBtn.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', () => {
      const files = Array.from(fileInput.files || []);
      fileInput.value = '';       // 允许再次选同一个文件
      addFiles(files);
    });
  }

  input.addEventListener('paste', (e) => {
    const items = (e.clipboardData && e.clipboardData.items) || [];
    const files = [];
    for (const it of items) {
      if (it.kind === 'file' && /^image\//.test(it.type || '')) {
        const f = it.getAsFile();
        if (f) files.push(f);
      }
    }
    // 只有剪贴板里真的有图片时才拦截；纯文字粘贴照常。
    if (files.length) {
      e.preventDefault();
      addFiles(files);
    }
  });

  function hasFiles(e) {
    const dt = e.dataTransfer;
    return Boolean(dt && Array.from(dt.types || []).includes('Files'));
  }

  form.addEventListener('dragover', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    if (boxEl) boxEl.classList.add('is-dragover');
  });
  form.addEventListener('dragleave', (e) => {
    if (boxEl && !form.contains(e.relatedTarget)) {
      boxEl.classList.remove('is-dragover');
    }
  });
  form.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    if (boxEl) boxEl.classList.remove('is-dragover');
    addFiles(e.dataTransfer.files);
  });

  // 用户在设置里换了模型：能力结论可能变了，下次带图时重新问一次。
  document.addEventListener('acb:settings-changed', () => {
    vision = null;
    if (pending.length) ensureVision();
  });

  return {
    startDraft, attach, reset, abort, retry, send,
    setStatus, addFiles,
    // 补图（导入的 AsyncImage）复用同一套压缩逻辑，避免两处尺寸/格式漂移。
    prepareImageFile: prepareImage,
    get busy() { return busy; },
    get sessionId() { return sessionId; },
  };
}
