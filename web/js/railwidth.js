/* 页边栏宽度的**自动分配** —— 让纸两边那两条空白尽可能小。
 *
 * 这里**没有拖拽**。曾经有一个可手动调宽的分割把手，但当自动宽度已经能
 * 稳定算出"纸两侧空白最小"的布局之后，手动调节就成了多余的第二套规则：
 * 它只会产生一个和自动值不一样的宽度，让下次 resize 时又得夹回去。
 * （原来的实现还留在对话记录里；要恢复的话，就是 pointerdown/move/up +
 *  localStorage 那一套。）
 *
 * 现在只做一件事，反推页边栏宽度：
 *
 *     页边栏 = 窗口 − 目录 − 中栏刚好装下纸所需的宽度
 *
 * 两种模式"所需宽度"不一样：
 *   · 滚动模式：纸宽固定（34em + 左右页边距），两侧各留 EDGE_GAP 的缝
 *   · 翻页模式：纸被 zoom 缩放，必须用**高度决定的纸宽**（按窗口高度
 *     能放多大），再给翻页按钮留出 NAV_RESERVE。用未缩放的 642 去算
 *     会多留出两条空白 —— 这正是用户最初看到的问题。
 */

const MIN_RAIL = 300;       // 页边栏不能窄到这个程度以下
const MIN_MIDDLE = 240;     // 中栏的机械下限（约 8 个字宽），防止布局崩掉
const NAV_RESERVE = 44;     // 翻页按钮需要的横向空间（和 main.js 的 fit() 一致）
const EDGE_GAP = 24;        // 滚动模式下纸与两侧的缝 —— 要有，但不必宽

const LEGACY_KEY = 'acb.railWidth';   // 旧版手动宽度：现在只用来清掉残留值

export function installRailWidth({ onResize, getFit } = {}) {
  const root = document.documentElement;
  const app = document.querySelector('.app');
  const toc = document.querySelector('.pane--toc');
  const scroller = document.getElementById('scroller');
  const paper = document.getElementById('paper');

  // 手动调宽功能去掉了，旧的手动值留着只会让人误会它还在生效。
  try { localStorage.removeItem(LEGACY_KEY); } catch { /* 隐私模式等，忽略 */ }

  let raf = 0;

  /** 纸当前字号下的**自然宽度**（滚动模式用；翻页模式纸会被 zoom）。 */
  function naturalPaperWidth() {
    const cs = getComputedStyle(paper);
    const measureEm = parseFloat(root.style.getPropertyValue('--measure'))
      || parseFloat(getComputedStyle(root).getPropertyValue('--measure')) || 34;
    return measureEm * (parseFloat(cs.fontSize) || 17)
      + (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
  }

  /** 中栏"刚好装下纸"需要多宽。 */
  function idealMiddle() {
    const cs = getComputedStyle(scroller);
    const padX = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);

    if (document.body.classList.contains('is-page')) {
      const f = getFit && getFit();
      if (!f || !f.natW || !f.natH || !f.availH) return 0;   // 还没 fit 过
      // 高度决定纸最大能多大；中栏 = 这个宽度 + 翻页按钮带 + 内边距。
      // 这样纸刚好不被宽度限制：两侧留白最小的同时，纸也是最大的。
      return f.natW * (f.availH / f.natH) + NAV_RESERVE + padX;
    }
    return naturalPaperWidth() + EDGE_GAP * 2;
  }

  /** 重新计算并应用自动宽度。
   *
   * 幂等：算出来和当前目标一致就直接返回。fit() 里会调它，而它又会
   * 触发 onResize → fit() —— 必须能自己停下来，否则就是每帧死循环。
   * 比较的是**写入的值**而不是实时宽度：grid 列宽有过渡，实时宽度
   * 在动画中间，拿它比较会让本函数每帧都重新触发一次 fit。
   */
  function apply() {
    const mid = idealMiddle();
    if (!mid) return;
    const total = app.clientWidth;
    const tocW = toc.getBoundingClientRect().width;
    // 中栏被限制在 [MIN_MIDDLE, mid]：窗口太窄时先保页边栏的 MIN_RAIL。
    const w = Math.round(Math.max(
      MIN_RAIL,
      Math.min(total - tocW - mid, total - tocW - MIN_MIDDLE),
    ));
    const current = parseFloat(root.style.getPropertyValue('--pane-rail'));
    if (current === w) return;
    root.style.setProperty('--pane-rail', w + 'px');
    schedule();
  }

  /** 下一帧再通知外面重新测量 —— 一帧最多一次。 */
  function schedule() {
    if (raf) return;
    raf = requestAnimationFrame(() => {
      raf = 0;
      if (onResize) onResize();
    });
  }

  // 窗口变化：等 main.js 的 fit() 跑完再算 —— 它要先更新 lastFit。
  window.addEventListener('resize', () => requestAnimationFrame(apply));

  return { apply };
}
