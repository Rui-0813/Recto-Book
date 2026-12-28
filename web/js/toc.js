/* 左栏：目录。
 *
 * 目录是「结构层」的界面化身 —— 它只存 block_id 的引用，
 * 所以 AI 把整本书重新分章时，目录跟着变，而**内容一个字都不动**。
 *
 * 将来搜索框和摘录本也放这一栏（参考番茄：书签和想法在同一个面板里）。
 */

export function renderToc(host, payload, { onJump }) {
  host.replaceChildren();

  payload.chapters.forEach((c) => {
    const btn = document.createElement('button');
    btn.className = 'toc__item';
    btn.type = 'button';
    btn.dataset.chapter = c.index;
    // 右键菜单要用：章节锚点 + 当前显示名
    btn.dataset.title = c.title;
    btn.dataset.start = c.start_index;
    btn.dataset.block = c.block_id || '';

    const num = document.createElement('span');
    num.className = 'toc__num';
    num.textContent = String(c.index + 1).padStart(2, '0');

    btn.append(num, document.createTextNode(c.title));
    btn.addEventListener('click', () => onJump(c));
    host.append(btn);
  });
}

export function markCurrent(host, index) {
  host.querySelectorAll('.toc__item').forEach((n) => {
    n.classList.toggle('is-current', Number(n.dataset.chapter) === index);
  });
}
