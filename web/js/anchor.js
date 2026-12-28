/* 标注的锚点 —— 怎么定位一段话，以及内容变了之后怎么把它找回来。
 *
 * 两条设计来自对 W3C Web Annotation Data Model 的调研：
 *
 * ① **锚点是「位置 + 内容」配对，不能只靠位置。**
 *    位置（块序号 + 段序号 + 段内偏移）负责**快**；
 *    内容引用 {exact, prefix, suffix} 负责**救** —— 内容被编辑、重排、
 *    甚至渲染器改了之后，靠它把标注找回来。
 *    纯位置锚在内容变动后**没有任何恢复能力**，这是它的已知短板。
 *
 * ② **解析结果分三态：Found / Ambiguous / Orphaned，而且 Orphaned 从不丢弃。**
 *    宁可标成"待重锚"让用户处理，也不要静默丢掉，更不要错锚到别处。
 *
 * 段的粒度
 * --------
 * 一条 AI 消息在源数据里是**一个块**（中位 3000 字），渲染成 Markdown 后
 * 变成几十个段落。所以锚点必须细到**段**：
 *
 *     <消息uuid>:<块序号>.<段序号>          例：4b863d6e-…:2.5
 *
 * 段序号就是 `md.js` 打在每个顶层块上的 `data-sub`。
 *
 * ⚠ 但段序号是**渲染器算出来的** —— 改了 `md.js` 的切块逻辑，所有位置锚都会
 *   移位。这正是必须有内容副本兜底的原因，不是"以防万一"。
 *
 * 已知局限
 * --------
 * 同一段里出现多次完全相同的文字时，只靠 `exact` 分不清是哪一处；
 * 前后文（prefix/suffix）通常能消歧，消不掉就报 Ambiguous，
 * 交给用户点一下，而不是猜。
 */

/** 内容引用两侧各取多少字当消歧上下文。标准实践是 30–50 字。 */
export const CONTEXT = 32;

/** 拼接书视图给块 id 加的前缀：`<源会话 id 前 8 位>:`
 *
 *  ⚠ 这个前缀只存在于 **DOM 与 payload** 里，绝不能进标注数据。
 *  同一段内容可能出现在源会话视图、区间书视图、复合书视图里，
 *  锚点必须是同一个原始块 id，否则「在 A 书划线，B 书看不到」。
 */
const VIEW_PREFIX = /^[0-9a-f]{8}:/;

/** 剥掉视图前缀，得到全局唯一的原始块 id。 */
export function rawBlockId(blockId) {
  return String(blockId || '').replace(VIEW_PREFIX, '');
}

/** 从一个锚点里取出原始块 id（`abcd1234:uuid:2.5` → `uuid:2`）。 */
export function anchorBlock(anchor) {
  const s = String(anchor || '');
  const dot = s.lastIndexOf('.');
  return rawBlockId(dot < 0 ? s : s.slice(0, dot));
}

/** 把锚点里的块 id 归一化：去前缀，段序号保留。 */
export function normalizeAnchor(anchor) {
  const s = String(anchor || '');
  const dot = s.lastIndexOf('.');
  if (dot < 0) return rawBlockId(s);
  return rawBlockId(s.slice(0, dot)) + s.slice(dot);
}

/** 拼一个锚点字符串：块 id + 段序号。 */
export function makeAnchor(blockId, sub) {
  return `${rawBlockId(blockId)}.${sub}`;
}

/** 拆一个锚点字符串。 */
export function parseAnchor(s) {
  const m = /^(.*):(\d+)\.(\d+)$/.exec(s || '');
  if (!m) return null;
  return { blockId: `${m[1]}:${m[2]}`, blockIndex: Number(m[2]), sub: Number(m[3]) };
}

/**
 * 从一段纯文本里截出内容引用。
 * @param {string} text  该段的完整文本
 * @param {number} start 选中起点（段内偏移）
 * @param {number} end   选中终点
 */
export function captureQuote(text, start, end, ctx = CONTEXT) {
  return {
    exact: text.slice(start, end),
    prefix: text.slice(Math.max(0, start - ctx), start),
    suffix: text.slice(end, end + ctx),
  };
}

/** 这条引用在这段文字里落在哪？找不到返回 null。 */
function locate(text, exact) {
  if (!text || !exact) return -1;
  return text.indexOf(exact);
}

/** 前后文能对上几项 —— 用来在多个候选里挑最像的那个。 */
function ctxScore(text, q) {
  let s = 0;
  if (q.prefix && text.includes(q.prefix)) s += 1;
  if (q.suffix && text.includes(q.suffix)) s += 1;
  return s;
}

/**
 * 把一条标注解析到当前文档上。
 *
 * @param {{anchor:string, offset:number, length:number, quote:object}} ann
 * @param {Map<string,string>} index  锚点 → 该段纯文本
 * @returns {{state:'found'|'ambiguous'|'orphaned', anchor?:string,
 *            offset?:number, moved?:boolean, candidates?:string[]}}
 */
export function resolve(ann, index) {
  const q = ann.quote || {};
  const text = index.get(ann.anchor);

  // ── ① 位置还作数吗？先信位置（快）
  if (text != null && Number.isInteger(ann.offset) && ann.length > 0
      && text.slice(ann.offset, ann.offset + ann.length) === q.exact) {
    return { state: 'found', anchor: ann.anchor, offset: ann.offset, moved: false };
  }
  if (text != null) {
    const at = locate(text, q.exact);
    if (at >= 0) return { state: 'found', anchor: ann.anchor, offset: at, moved: false };
  }

  // ── ② 位置失效了 —— 用内容找（救）
  const hits = [];
  for (const [a, t] of index) {
    if (locate(t, q.exact) >= 0) hits.push(a);
  }
  if (hits.length === 0) return { state: 'orphaned' };
  if (hits.length === 1) {
    return { state: 'found', anchor: hits[0], offset: locate(index.get(hits[0]), q.exact), moved: true };
  }

  // 多个候选 —— 用前后文挑；挑不出来就报 Ambiguous，交给用户，不猜
  const scored = hits.map((a) => [a, ctxScore(index.get(a) || '', q)]);
  const best = Math.max(...scored.map(([, s]) => s));
  const top = scored.filter(([, s]) => s === best).map(([a]) => a);
  if (top.length === 1) {
    return { state: 'found', anchor: top[0], offset: locate(index.get(top[0]), q.exact), moved: true };
  }
  return { state: 'ambiguous', candidates: top };
}
