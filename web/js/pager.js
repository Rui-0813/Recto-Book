/* 翻页 —— 把已经渲染好的正文切成「页」。
 *
 * 分页只做一次，之后窗口怎么变都不重算。
 * 靠的是**缩放整张纸**而不是重排文字：等比缩放不改变"每行多少字、
 * 每页多少行"，所以旧的切分点永远成立。这是 PDF 的做法，
 * 也是「窗口 = 桌子，纸 = 纸」那条隐喻的落地。
 *
 * 已定的设计：翻页的「页」**不承担坐标职责**。
 * 没有页码，进度仍由百分比和字数承担 —— 所以页边界变了也无所谓。
 */

/**
 * 把正文摊平成「可分页的块」。
 *
 * ⚠ 不能只看顶层元素。一条 AI 消息渲染出来是**一个** `.md` 容器，
 * 里面装着几十个段落 —— 整条消息往往比一整页还高。只按顶层切的话，
 * 那一整条会独占一页并溢出，前后两页各留一大片空白。
 *
 * （这是「段粒度过粗」第三次咬人：第一次是进度条一整条消息跳一步，
 *   第二次是标注只能锚到整条消息，第三次就是这里。根因同一个。）
 *
 * 所以把 `.md` 容器拆成它的子块 —— `md.js` 已经给每个顶层块打好了
 * `data-sub` 和 `data-off`，粒度现成。
 */
export function collectBlocks(host) {
  const out = [];

  for (const el of host.children) {
    // 展开的「思考」块同样要摊平 —— 折叠时它只占一行，一展开就是几千字，
    // 整块比一页还高，只能独占一页、前后空一大片。摊平之后它的段落
    // 就能跨页，空白被填掉。
    if (el.tagName === 'DETAILS' && el.open) {
      out.push(el.querySelector('summary') || el);
      const md = el.querySelector('.md');
      if (md && md.children.length) out.push(...md.children);
      // 展开的「PDF 页面图」组也要摊平：一张图可能比一页还高，
      // 不摊平等于是让整组挤在一页里溢出。
      const figs = el.querySelector('.page-figs__body');
      if (figs && figs.children.length) out.push(...figs.children);
      // 折叠答案（Markdown 里的 <details>）：展开后可能几千字，
      // 同样要摊平成可切分的段落，否则整块独占一页并溢出。
      const body = el.querySelector('.md-details__body');
      if (body && body.children.length) out.push(...body.children);
      continue;
    }
    // .md 容器（一条 AI 消息）也要摊平，否则整条消息是一个不可切分的块
    if (el.classList.contains('md') && el.children.length) out.push(...el.children);
    else out.push(el);
  }
  return out;
}

/**
 * 按高度把块切成若干页。
 *
 * 用 `offsetTop` / `offsetHeight` 累加，**不用 getBoundingClientRect**：
 * 前者天然包含外边距折叠的结果，后者不含外边距，累加会少算。
 *
 * 单个块比一整页还高时不切它 —— 宁可让它独占一页并溢出（调用方会把
 * 那页变成可滚动的），也不要在中间切开一个代码块或表格。
 *
 * @param {HTMLElement[]} blocks  已经摊平过的块
 * @param {number} pageHeight     一页能装多高（px，未缩放状态下量）
 * @returns {{pages: HTMLElement[][], overflowing: Set<number>}}
 */
function isThinkingBlock(el) {
  return !!(el && el.classList && el.classList.contains('thinking'));
}

export function paginate(blocks, pageHeight) {
  const pages = [];
  const overflowing = new Set();

  let start = 0;
  while (start < blocks.length) {
    const top = blocks[start].offsetTop;
    let end = start;

    while (end + 1 < blocks.length) {
      const next = blocks[end + 1];

      // **每章另起一页**（纸书就是这个做法）。
      //
      // 不这么做的话，"第四章开始的那一页"开头必然是第三章的尾巴 ——
      // 一页同时属于两章，而"当前是第几章"只能报一个，于是必然有一章
      // 被判错、目录跟着错。
      // 另起一页之后，**一页只属于一章**，判定没有歧义。
      // 代价是章末可能留白 —— 这是纸书本来就有的代价。
      if (next.classList.contains('chapter-start')) break;

      if (next.offsetTop + next.offsetHeight - top > pageHeight) break;
      end++;
    }

    // 思考块（折叠时只有一行「思考 · N 字」）**不能做一页的最后一块**。
    //
    // 原因：它贴着纸的底边时，视觉上就是一条不起眼的细线，
    // 很容易被当成页脚或直接被裁掉 —— 用户会以为这里根本没有思考样例。
    // 把它推到下一页开头，读者至少能看到它、知道可以点开。
    //
    // 只往回退一块就够了：退完之后下一页从思考块开始，页高按它的
    // offsetTop 重新算，不会溢出。若这一页只有它一块，就让它在下一页
    // 独占，不再往前挤（没别的东西可挤了）。
    if (end > start && isThinkingBlock(blocks[end])) end--;

    if (blocks[start].offsetHeight > pageHeight) overflowing.add(pages.length);
    pages.push(blocks.slice(start, end + 1));
    start = end + 1;
  }

  return { pages, overflowing };
}

/**
 * 只显示第 index 页的内容，其余 `display: none`。
 *
 * 用「藏起来」而不是「搬来搬去」，是为了**保住 DOM 里的顺序和锚点** ——
 * 标注挂在 block_id 上，元素被搬走或重建都可能让锚点失效。
 */
export function showPage(allBlocks, pages, index) {
  const cur = pages[index] || [];
  const wanted = new Set(cur);

  for (const el of allBlocks) {
    el.hidden = !wanted.has(el);
    el.classList.remove('is-page-end');
  }

  // 视觉上的最后一块要把 margin-bottom 归零。
  //
  // 因为 `.md > *:last-child { margin-bottom: 0 }` 只认**DOM 里**最后一个子元素，
  // 而分页显示时那一块可能在别的页上 —— 于是这页视觉上最后一块的下边距
  // 照样生效（`.md-p` 是 1.15em ≈ 19px），而分页时没算进这 19px，页面就溢出了。
  const last = cur[cur.length - 1];
  if (last) last.classList.add('is-page-end');
}
