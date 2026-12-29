/* 「问 AI」—— 从底部拉起的覆盖式抽屉，一问一答，可以接着追问。
 *
 * 为什么是抽屉不是批注卡片
 * ------------------------
 * 这已经不是"批注"了，是"对话"：
 *   批注 = 一句话，挂在正文旁边，写完就完了
 *   对话 = 可能很多轮，要自己的空间，关掉之后还得能重新打开接着聊
 * 用装批注的容器装对话，两边都别扭。
 */

import { t } from './i18n.js?v=5';
import { apiError } from './errors.js?v=1';
import { renderMarkdown, inlineHtml } from './md.js?v=55';

let root = null;
let ctx = null;

const $ = (sel) => root.querySelector(sel);

// 费用口径与 main.js 保持一致：小额保留三位，避免一堆 $0.00。
const CNY_PER_USD = 7.2;
const fmtUsd = (v) => (v < 0.1 ? `$${v.toFixed(3)}` : `$${v.toFixed(2)}`);
const fmtCny = (v) => (v < 1 ? `¥${v.toFixed(2)}` : `¥${v.toFixed(1)}`);

//: 「参考本章图片」开关：记住上次选择，默认关（不额外花图片 token）。
const REF_IMG_KEY = 'acb.askRefImages';
function readRefImages() {
  try { return localStorage.getItem(REF_IMG_KEY) === '1'; } catch (e) { return false; }
}
function saveRefImages(on) {
  try { localStorage.setItem(REF_IMG_KEY, on ? '1' : '0'); } catch (e) { /* ignore */ }
}

function ensure() {
  if (root) return root;

  root = document.createElement('div');
  root.className = 'drawer';
  root.hidden = true;
  root.innerHTML = `
    <div class="drawer__head">
      <div class="drawer__quote"></div>
      <button class="drawer__close" type="button" title="${t('thread.closeTitle')}">✕</button>
    </div>
    <div class="drawer__thread"></div>
    <div class="drawer__compose">
      <textarea class="drawer__input" rows="2"
        placeholder="${t('thread.placeholder')}"></textarea>
      <div class="drawer__side">
        <label class="drawer__imgtoggle" title="${t('thread.refImagesHint')}">
          <input class="drawer__imgcheck" type="checkbox">
          <span>${t('thread.refImages')}</span>
        </label>
        <button class="drawer__send" type="button">${t('thread.send')}</button>
      </div>
    </div>`;
  document.body.append(root);

  $('.drawer__close').addEventListener('click', close);

  const ta = $('.drawer__input');
  ta.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
    if (e.key === 'Escape') close();
  });
  $('.drawer__send').addEventListener('click', send);
  const check = $('.drawer__imgcheck');
  check.checked = readRefImages();
  check.addEventListener('change', () => saveRefImages(check.checked));

  // 点抽屉外面也关掉
  document.addEventListener('mousedown', (e) => {
    if (!root.hidden && !root.contains(e.target)) close();
  });

  return root;
}

function renderThread() {
  const box = $('.drawer__thread');
  box.replaceChildren();

  if (!ctx.messages.length) {
    const hint = document.createElement('div');
    hint.className = 'drawer__hint';
    hint.textContent = t('thread.emptyHint');
    box.append(hint);
    return;
  }

  ctx.messages.forEach((m, i) => {
    const row = document.createElement('div');
    row.className = 'drawer__row drawer__row--' + (m.role === 'user' ? 'me' : 'ai');

    // 引用：这条是在回哪一句（像番茄小说的"回复"）
    if (m.quote) {
      const q = document.createElement('div');
      q.className = 'drawer__replyto';
      // 引用里可能有公式（display 用的是 $TeX$ 形式）
      q.innerHTML = inlineHtml(m.quote, { math: true });
      row.append(q);
    }

    const d = document.createElement('div');
    d.className = 'drawer__msg drawer__msg--' + (m.role === 'user' ? 'me' : 'ai');
    if (m.role === 'user') {
      // 读者自己的话按原样排 —— 与书页正文同一条规则。
      d.textContent = m.text;
    } else {
      // AI 的回答按 Markdown 排。它经常用列表和粗体，纯文本会露出一堆
      // `**` 和 `-`（2026-10-22 用户实测）。
      d.classList.add('drawer__msg--md');
      d.append(renderMarkdown(m.text || ''));
    }

    // 本次问答的估算费用。服务商没给用量时显示「未知」，绝不写 $0.00。
    let cost = null;
    if (m.role === 'ai' && (m.cost != null || m.cost_known === false)) {
      cost = document.createElement('div');
      cost.className = 'drawer__cost';
      if (m.cost_known === false) {
        cost.textContent = t('thread.costUnknown');
      } else {
        const usd = Number(m.cost) || 0;
        cost.textContent = t('thread.cost', {
          usd: fmtUsd(usd), cny: fmtCny(usd * CNY_PER_USD),
        });
      }
    }

    const acts = document.createElement('div');
    acts.className = 'drawer__acts';

    const rep = document.createElement('button');
    rep.type = 'button';
    rep.className = 'drawer__reply';
    rep.textContent = t('thread.reply');
    rep.title = t('thread.replyTitle');
    rep.addEventListener('click', () => startReply(i));

    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'drawer__reply';
    del.textContent = t('common.delete');
    del.addEventListener('click', () => {
      ctx.messages.splice(i, 1);
      clearReply();
      renderThread();
      if (ctx.onSave) ctx.onSave(ctx.messages);
    });

    acts.append(rep, del);
    row.append(d);
    if (cost) row.append(cost);
    row.append(acts);
    box.append(row);
  });
  box.scrollTop = box.scrollHeight;
}

/** 进入"回复某一条"的状态 —— 下一条消息会带上对它的引用。 */
function startReply(i) {
  ctx.replyTo = i;
  const ta = $('.drawer__input');
  const parent = ctx.messages[i] || {};
  ta.placeholder = t('thread.replyPlaceholder', {
    text: (parent.text || '').slice(0, 28),
  });
  ta.focus();
}

function clearReply() {
  ctx.replyTo = null;
  $('.drawer__input').placeholder = t('thread.placeholder');
}

function setBusy(on) {
  const btn = $('.drawer__send');
  btn.disabled = on;
  btn.textContent = on ? t('thread.thinking') : t('thread.send');
}

async function send() {
  const ta = $('.drawer__input');
  const q = ta.value.trim();
  if (!q || ctx.busy) return;

  const parent = ctx.replyTo != null ? ctx.messages[ctx.replyTo] : null;

  ta.value = '';
  const mine = { role: 'user', text: q };
  if (parent) mine.quote = (parent.text || '').slice(0, 60);
  ctx.messages.push(mine);
  clearReply();
  renderThread();

  ctx.busy = true;
  setBusy(true);

  // 回复某一条时，把被回复的那句也写进问题里 —— 不然 AI 不知道"这个"指什么
  const question = parent
    ? t('thread.questionWithParent', {
      text: (parent.text || '').slice(0, 120), question: q,
    })
    : q;

  try {
    const refImages = !!$('.drawer__imgcheck').checked;
    const imgs = refImages && Array.isArray(ctx.images)
      ? ctx.images
        .map((x) => (typeof x === 'string' ? x : x && x.src))
        .filter(Boolean)
      : [];
    const res = await fetch('/api/ai/ask', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text: ctx.text,
        context: ctx.context || '',
        messages: ctx.messages.slice(0, -1),   // 历史里不含刚问的这句
        question,
        images: imgs,
      }),
    });
    const data = await res.json();
    const answer = data.error
      ? t('thread.error', { msg: apiError(data, 'thread.requestFailed') })
      : (data.answer || t('thread.noAnswer'));
    // cost 跟着这条回答一起存进线程：重新打开抽屉时还能看到当时花了多少。
    ctx.messages.push({
      role: 'ai', text: answer,
      cost: data.error ? null : data.cost,
      cost_known: data.error ? true : (data.cost_known !== false),
    });
    // 第一次成功调用会开始试用计时，徽标上的天数需要立刻更新。
    if (!data.error) {
      document.dispatchEvent(new CustomEvent('acb:license-changed'));
    }
  } catch (e) {
    ctx.messages.push({ role: 'ai', text: t('thread.requestFailed', { msg: e.message }) });
  } finally {
    ctx.busy = false;
    setBusy(false);
    renderThread();
    if (ctx.onSave) ctx.onSave(ctx.messages);
  }
}

/**
 * 打开抽屉。
 * @param {{anchor:string, offset:number, length:number, quote:string, text:string,
 *          images?:Array, messages?:Array, onSave?:(messages:Array)=>void}} next
 */
export function openThread(next) {
  const el = ensure();
  ctx = {
    ...next,
    images: Array.isArray(next.images) ? next.images : [],
    messages: next.messages ? next.messages.map((m) => ({ ...m })) : [],
    busy: false,
    replyTo: null,
  };

  $('.drawer__quote').innerHTML = inlineHtml(ctx.quote || '', { math: true });
  renderThread();
  setBusy(false);
  clearReply();

  el.hidden = false;
  requestAnimationFrame(() => {
    el.classList.add('is-up');
    $('.drawer__input').focus();
  });
}

/** 从正文交互组件里「发起一轮提问」：只**预填**输入框，不自动发送。
 *
 * 抽屉已经开着时保留当前线程，只换输入框内容；没开就新开一个
 * 临时对话（不挂批注，关掉即散）。这样用户不会因为点错按钮就花钱。 */
export function prefillThread(text) {
  const el = ensure();
  const prompt = String(text || '');
  if (el.hidden) {
    ctx = {
      anchor: '', offset: 0, length: 0, quote: '', text: prompt,
      context: '', images: [], messages: [], busy: false, replyTo: null,
    };
    $('.drawer__quote').textContent = '';
    renderThread();
    setBusy(false);
    clearReply();
    el.hidden = false;
    requestAnimationFrame(() => el.classList.add('is-up'));
  }
  const ta = $('.drawer__input');
  ta.value = prompt;
  ta.focus();
}

export function close() {
  if (!root || root.hidden) return;
  root.classList.remove('is-up');
  setTimeout(() => { root.hidden = true; }, 220);
}

export function isOpen() {
  return !!(root && !root.hidden);
}
