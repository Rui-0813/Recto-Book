/* 全屏看图 —— 可缩放、可平移。
 *
 * 为什么要有这一层：页边栏最宽也就 640px，一张截图缩进去之后字太小，
 * 没法看细节。页边栏负责「原图在这个位置」，全屏负责「真的看清」。
 * 所以全屏不是「再放一张大图就完了」：要能滚轮放大、拖动平移、双击
 * 放大/还原，才真的看得清一张 2000px 宽的流程图或长截图。
 *
 * 实现上的要点：
 *   · 弹层挂到 <body> 上，不挂书页里 —— 翻页模式会给 .sheet 设 zoom，
 *     挂在里面会跟着被缩小。
 *   · 打开时在 document 的**捕获阶段**截住键盘：翻页模式的 ←/→/空格
 *     监听在 window 的冒泡阶段，捕获阶段 stopPropagation 能确保
 *     弹层打开时不会在背后翻页。
 *   · 缩放用 CSS transform：translate(tx,ty) scale(k)，transform-origin
 *     在图的中心（布局盒子中心 = 舞台中心）。滚轮缩放时按鼠标位置
 *     反推平移量，让鼠标指着的那一点在屏幕上不动。
 *   · 单指/鼠标拖动平移；只有「点在空白背景上且没拖动」才关闭 ——
 *     点图本身不关，否则刚想拖动/双击就把图关了。
 */

import { t } from './i18n.js?v=5';

const MIN_SCALE = 0.2;
const MAX_SCALE = 12;
//: 双击一次的放大倍数（相对「适应窗口」的 100%）。
const DOUBLE_CLICK_SCALE = 2.5;

let overlay = null;
let lastFocus = null;
let stage = null;
let img = null;
let pctEl = null;
let scale = 1;
let tx = 0;
let ty = 0;

function clampScale(v) {
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, v));
}

function apply() {
  if (!img) return;
  img.style.transform = `translate(${tx}px, ${ty}px) scale(${scale})`;
  if (pctEl) pctEl.textContent = `${Math.round(scale * 100)}%`;
  if (overlay) overlay.classList.toggle('is-zoomed', scale > 1.001);
}

/** 舞台（也就是图在 100% 时的布局盒子）的中心。 */
function stageCenter() {
  const r = stage.getBoundingClientRect();
  return [r.left + r.width / 2, r.top + r.height / 2];
}

/** 以屏幕上的 (clientX, clientY) 为中心缩放到 nextScale。 */
function zoomAt(clientX, clientY, nextScale) {
  const k2 = clampScale(nextScale);
  if (Math.abs(k2 - scale) < 1e-4) return;
  const [cx, cy] = stageCenter();
  const f = k2 / scale;
  // 保持光标下的内容点不动：S' = C + t' + k'·r，r = (S - C - t)/k
  tx = (clientX - cx) - f * (clientX - cx - tx);
  ty = (clientY - cy) - f * (clientY - cy - ty);
  scale = k2;
  apply();
}

function zoomAtCenter(nextScale) {
  const [cx, cy] = stageCenter();
  zoomAt(cx, cy, nextScale);
}

function reset() {
  scale = 1;
  tx = 0;
  ty = 0;
  apply();
}

function close() {
  if (!overlay) return;
  document.removeEventListener('keydown', onKey, true);
  overlay.remove();
  overlay = null;
  stage = null;
  img = null;
  pctEl = null;
  scale = 1;
  tx = 0;
  ty = 0;
  if (lastFocus && typeof lastFocus.focus === 'function') lastFocus.focus();
  lastFocus = null;
}

function onKey(e) {
  // 弹层开着时，背后的键盘操作全部失效（翻页、搜索框等）
  e.stopPropagation();
  if (e.key === 'Escape') {
    e.preventDefault();
    close();
    return;
  }
  if (e.key === '+' || e.key === '=') {
    e.preventDefault();
    zoomAtCenter(scale * 1.25);
    return;
  }
  if (e.key === '-' || e.key === '_') {
    e.preventDefault();
    zoomAtCenter(scale / 1.25);
    return;
  }
  if (e.key === '0') {
    e.preventDefault();
    reset();
    return;
  }
  // 空格 / 翻页键的默认行为是滚动文档 —— 全屏看图时别让背后的书动
  if ([' ', 'PageDown', 'PageUp', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].includes(e.key)) {
    e.preventDefault();
  }
}

function toolButton(text, label, onClick, className = '') {
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'zoom__btn' + (className ? ' ' + className : '');
  b.textContent = text;
  b.title = label;
  b.setAttribute('aria-label', label);
  b.addEventListener('click', (e) => {
    e.stopPropagation();
    onClick();
  });
  return b;
}

/**
 * 打开一张全屏图。
 * @param {string} src 图片地址（也可以是 SVG 的 data URL —— Mermaid 图走同一条路）
 * @param {string} [alt] 替代文本，同时给读屏软件
 * @param {Element} [from] 触发元素，关闭时把焦点还回去
 */
export function openZoom(src, alt = null, from = null) {
  if (!alt) alt = t('zoom.image');
  if (overlay) return;          // 已经开着，不叠第二层

  lastFocus = from || document.activeElement;
  scale = 1;
  tx = 0;
  ty = 0;

  overlay = document.createElement('div');
  overlay.className = 'zoom';
  overlay.tabIndex = -1;
  overlay.setAttribute('role', 'dialog');
  overlay.setAttribute('aria-modal', 'true');
  overlay.setAttribute('aria-label', alt);

  stage = document.createElement('div');
  stage.className = 'zoom__stage';

  img = document.createElement('img');
  img.className = 'zoom__img';
  img.src = src;
  img.alt = alt;
  img.draggable = false;
  stage.append(img);

  // 右上角工具条：缩小 / 百分比 / 放大 / 适应窗口 / 关闭
  const bar = document.createElement('div');
  bar.className = 'zoom__bar';
  pctEl = document.createElement('span');
  pctEl.className = 'zoom__pct';
  pctEl.textContent = '100%';
  bar.append(
    toolButton('−', t('zoom.out'), () => zoomAtCenter(scale / 1.25)),
    pctEl,
    toolButton('+', t('zoom.in'), () => zoomAtCenter(scale * 1.25)),
    toolButton(t('zoom.reset'), t('zoom.resetTitle'), reset),
    toolButton('✕', t('zoom.close'), close, 'zoom__btn--close'),
  );

  const hint = document.createElement('div');
  hint.className = 'zoom__hint';
  hint.textContent = t('zoom.hint');

  // ── 滚轮：以光标为中心缩放（触控板双指捏合同样走 wheel + ctrl）──
  stage.addEventListener('wheel', (e) => {
    e.preventDefault();
    const unit = e.deltaMode === 1 ? 16 : (e.deltaMode === 2 ? 400 : 1);
    const factor = Math.exp(-e.deltaY * unit * 0.0015);
    zoomAt(e.clientX, e.clientY, scale * factor);
  }, { passive: false });

  // ── 拖动平移：按住在图上/空白处拖都行（空白处不拖则算点击关闭）──
  let dragging = false;
  let moved = false;
  let downOnBackdrop = false;
  let downX = 0;
  let downY = 0;
  let lastX = 0;
  let lastY = 0;
  let pointerId = null;

  stage.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    dragging = true;
    moved = false;
    downOnBackdrop = e.target === stage;
    downX = lastX = e.clientX;
    downY = lastY = e.clientY;
    pointerId = e.pointerId;
    try { stage.setPointerCapture(e.pointerId); } catch (_) { /* 看图不依赖它 */ }
  });

  stage.addEventListener('pointermove', (e) => {
    if (!dragging || e.pointerId !== pointerId) return;
    // 位移超过 4px 才算拖动 —— 否则手抖一下就把「点空白关闭」吃掉了
    if (!moved && Math.hypot(e.clientX - downX, e.clientY - downY) < 4) return;
    moved = true;
    tx += e.clientX - lastX;
    ty += e.clientY - lastY;
    lastX = e.clientX;
    lastY = e.clientY;
    overlay.classList.add('is-dragging');
    apply();
  });

  const endDrag = (e) => {
    if (!dragging || e.pointerId !== pointerId) return;
    dragging = false;
    pointerId = null;
    overlay.classList.remove('is-dragging');
    try { stage.releasePointerCapture(e.pointerId); } catch (_) { /* 忽略 */ }
    if (!moved && downOnBackdrop && e.type === 'pointerup') close();
  };
  stage.addEventListener('pointerup', endDrag);
  stage.addEventListener('pointercancel', endDrag);

  // ── 双击：放大到 2.5×，已经放大了就还原 ──
  stage.addEventListener('dblclick', (e) => {
    e.preventDefault();
    if (scale < DOUBLE_CLICK_SCALE * 0.99) {
      zoomAt(e.clientX, e.clientY, DOUBLE_CLICK_SCALE);
    } else {
      reset();
    }
  });

  document.addEventListener('keydown', onKey, true);
  overlay.append(stage, bar, hint);
  document.body.append(overlay);
  overlay.focus();
}
