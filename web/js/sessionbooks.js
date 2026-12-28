/* 一场源会话被几本书收录了？
 *
 * 章节的改名/删除写的是 `overrides.chapters[源会话 id]`，所以同一个
 * 源章可能同时出现在好几本书里。界面要在动刀之前告诉用户「还有
 * 哪些书会跟着变」。
 *
 * 纯函数，方便在没有 DOM 的情况下测。书架的 group → book 结构里，
 * 每本书都带 `sources`（它包含的源会话 id）。
 */

/** 除了 `bookId` 之外，还有哪些书收录了 `sessionId`。 */
export function booksSharingSession(groups, bookId, sessionId) {
  if (!sessionId) return [];
  const out = [];
  for (const g of groups || []) {
    for (const b of g.books || []) {
      if (b.id === bookId) continue;
      if ((b.sources || []).includes(sessionId)) out.push(b);
    }
  }
  return out;
}
