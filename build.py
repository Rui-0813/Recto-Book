"""AI 编书的小命令行。

用法：
    python build.py chapters <会话id>     让 AI 给这场会话重新分章、起标题、写导语
    python build.py chapters --all       只补还没有 AI 分章的会话（先估花费）
    python build.py chapters --all --force --yes
                                         全部重跑（真的调用 AI）
    python build.py chapters --list      列出有哪些会话
    python build.py shelf                让 AI 把所有会话组织成几本书（一次调用）

**为什么要你手动敲，而不是打开书就自动跑**：每次调用都带约 2 万 token
的固定系统提示，再短的问题也要付这笔输入费。自动跑意味着你每翻一次书
就花一次钱 —— 那不合适。所以这类花钱的操作一律显式触发，结果落盘缓存，
之后打开书是读缓存（免费）。
"""

from __future__ import annotations

import sys

from book import api
from book.engine import get_engine
from book.pipeline import chapterize


def out(s: str = "") -> None:
    # 直接吐 UTF-8 字节 —— Windows 控制台默认 GBK，print 中文会变乱码
    sys.stdout.buffer.write((s + "\n").encode("utf-8"))


def _usage() -> int:
    out("用法：")
    out("  python build.py chapters <会话id>       给一场会话重新分章（可只写前 8 位）")
    out("  python build.py chapters --all [--force] [--yes]")
    out("                                          批量补齐全库分章")
    out("  python build.py chapters --list         列出会话")
    return 1


def _resolve_sid(sid: str) -> str:
    """允许只写前 8 位。"""
    if len(sid) >= 32:
        return sid
    return next((s["session_id"] for s in api.list_sessions()
                 if s["session_id"].startswith(sid)), sid)


def _money(usd: float) -> str:
    return "$%.2f（≈ ¥%.1f）" % (usd, usd * chapterize.CNY_PER_USD)


def cmd_chapters(args: list[str]) -> int:
    if "--list" in args or not args:
        out("会话列表（标题由 Claude Code 自己生成，免费）：")
        for s in api.list_sessions():
            out("  %s  %s" % (s["session_id"][:8], s["title"] or "（无标题）"))
        out()
        out("用法：python build.py chapters <会话id>（可以只写前 8 位）")
        out("      python build.py chapters --all [--force] [--yes]")
        return 0

    positional = [a for a in args if not a.startswith("--")]
    force = "--force" in args
    yes = "--yes" in args
    all_mode = "--all" in args

    if all_mode and positional:
        out("--all 不能和具体会话 id 一起用。")
        return _usage()
    if len(positional) > 1:
        out("一次只能指定一场会话。")
        return _usage()

    if all_mode:
        return cmd_chapters_all(force=force, yes=yes)
    if not positional:
        out("缺少会话 id（或用 --all 批量处理）。")
        return _usage()

    return cmd_chapters_one(positional[0], force=force)


def cmd_chapters_one(sid: str, *, force: bool = False) -> int:
    """给一场会话重新分章。

    单场不强制 ``--yes`` —— 用户已经用会话 id 明确点名了这场，
    再要求确认一次是多余的。``--force`` 对单场无影响（本来就会重跑）。
    """
    sid = _resolve_sid(sid)
    try:
        session = api.get_session(sid)
    except (OSError, ValueError) as e:
        out("读不到这场会话：%s" % e)
        return 1

    valid = chapterize.valid_start_count(session)
    if valid < chapterize.MIN_CHAPTERS:
        out("这场会话正文太少（合法章首 %d 段，至少需要 %d 段），不分章。"
            % (valid, chapterize.MIN_CHAPTERS))
        return 1

    units = api.segment.as_reading_units(session)
    prose_count = sum(1 for u in units if u.get("placement") == "prose"
                      and (u.get("text") or "").strip())
    usd = chapterize.estimate_usd(session, units)

    out("会话：%s" % (session.title or session.session_id))
    out("正文段数：%d（其中合法章首 %d）" % (prose_count, valid))
    out("预计花费 %s" % _money(usd))
    out("正在让 AI 分章（约一两分钟，请稍等）……")

    try:
        result = chapterize.rebuild(get_engine(), session, units)
    except Exception as e:
        out("AI 调用失败：%s: %s" % (type(e).__name__, e))
        return 1

    chapters = result["chapters"]
    if not chapters:
        out("AI 没有给出可用的分章结果，缓存未改动。")
        return 1

    out()
    out("分好了 %d 章（花费 $%.4f）：" % (len(chapters), result["cost"]))
    for c in chapters:
        out("  %2d. %s" % (c["index"] + 1, c["title"]))
        if c.get("intro"):
            out("      %s" % c["intro"])
    out()
    out("已写入 library/chapters.json（旧版本在 library/backups/）。")
    out("刷新页面就能看到新目录。")
    return 0


def cmd_chapters_all(*, force: bool = False, yes: bool = False) -> int:
    """批量补齐全库分章。

    分两段：**先做个不花钱的计划**，把要处理几场、花多少钱算清楚；
    没有 ``--yes`` 就到此为止。真正执行前备份四个数据文件。
    """
    planned: list[tuple[str, object, float]] = []
    skipped_short = skipped_cached = skipped_other = 0

    for item in api.list_sessions():
        sid = item["session_id"]
        try:
            session = api.get_session(sid)
        except (OSError, ValueError):
            skipped_other += 1
            continue

        if chapterize.valid_start_count(session) < chapterize.MIN_CHAPTERS:
            skipped_short += 1
            continue

        # 预估也要用到 units —— 它和真正调用时是同一份提示词
        units = api.segment.as_reading_units(session)
        if not force and chapterize.cached_for(sid, session, units) is not None:
            skipped_cached += 1
            continue

        planned.append((sid, session, chapterize.estimate_usd(session, units)))

    if not planned:
        out("没有需要处理的会话（正文不足 %d 段或都已有 AI 分章）。"
            % chapterize.MIN_CHAPTERS)
        if skipped_cached and not force:
            out("已有分章的会话可以用 --force 重跑。")
        return 0

    total_usd = sum(p[2] for p in planned)
    detail = []
    if not force and skipped_cached:
        detail.append("跳过 %d 场已有 AI 缓存" % skipped_cached)
    if skipped_short:
        detail.append("%d 场正文不足 %d 段" % (skipped_short, chapterize.MIN_CHAPTERS))
    if skipped_other:
        detail.append("%d 场读取失败" % skipped_other)
    out("计划处理 %d 场会话%s"
        % (len(planned), "（%s）" % "、".join(detail) if detail else ""))
    out("预计花费 %s" % _money(total_usd))
    if not force:
        out("（--force 会把已有分章的会话也重跑，费用另计）")

    if not yes:
        out()
        out("加 --yes 才会真正调用 AI。")
        return 1

    chapterize.backup_targets()
    out()
    out("备份已写入 library/backups/。开始调用 AI……")

    engine = get_engine()          # 只构造一次
    ok = failed = 0
    actual = 0.0
    failures: list[str] = []

    for i, (sid, session, _est) in enumerate(planned, 1):
        title = (session.title or "").strip() or sid[:8]
        try:
            units = api.segment.as_reading_units(session)
            r = chapterize.rebuild(engine, session, units)
            n = len(r["chapters"])
            cost = float(r.get("cost") or 0.0)
            actual += cost
            if n == 0:
                failed += 1
                failures.append("%s：AI 没有给出可用的分章结果" % title)
                out("[%d/%d] %s · 0 章 · 失败" % (i, len(planned), title))
            else:
                ok += 1
                out("[%d/%d] %s · %d 章 · $%.4f"
                    % (i, len(planned), title, n, cost))
        except Exception as e:
            failed += 1
            failures.append("%s：%s: %s" % (title, type(e).__name__, e))
            out("[%d/%d] %s · 失败：%s" % (i, len(planned), title, e))

    out()
    out("完成 %d 场，失败 %d 场。" % (ok, failed))
    out("花费约 $%.4f（≈ ¥%.1f，按 token 用量计算）"
        % (actual, actual * chapterize.CNY_PER_USD))
    for line in failures:
        out("  × %s" % line)
    return 1 if failed else 0


def cmd_shelf(_args: list[str]) -> int:
    """让 AI 把所有会话组织成几本书。

    只调用**一次** AI：给它每场会话的免费信号（标题、目录、字数、开场白），
    让它决定整体怎么切。一次调用，不是每场各调一次。
    """
    from book.pipeline import arrange, cleanse

    sessions = []
    for s in api.list_sessions():
        try:
            sessions.append(api.get_session(s["session_id"]))
        except (OSError, ValueError):
            continue

    kept, dropped = cleanse.cleanse(sessions)
    infos = [arrange.info_of(s) for s in kept]

    out("会话 %d 场（丢掉空壳 %d 场）" % (len(kept), len(dropped)))
    out("正在让 AI 归置（一次调用，请稍等）……")

    result = arrange.build(get_engine(), infos)
    if not result["books"]:
        out("AI 没有给出可用的归置结果，缓存未改动。")
        return 1

    arrange.save({"books": result["books"], "unplaced": result["unplaced"]})

    out()
    out("归置完成：%d 本书（花费 $%.4f）" % (len(result["books"]), result["cost"]))
    title_of = {s["id"]: s["title"] or "（无标题）" for s in infos}
    for n, b in enumerate(result["books"], 1):
        out()
        out("《%s》" % b["title"])
        out("   %s" % b["summary"])
        for p in b["parts"]:
            out("   - %s" % title_of.get(p["session_id"], "?"))
            if p["note"]:
                out("       %s" % p["note"])
    if result["unplaced"]:
        out()
        out("没归进任何书：%d 场" % len(result["unplaced"]))
    out()
    out("已写入 library/shelf.json。刷新页面就能看到新书架。")
    return 0


def main(argv: list[str]) -> int:
    cmds = {"chapters": cmd_chapters, "shelf": cmd_shelf}
    if len(argv) < 2 or argv[1] not in cmds:
        out(__doc__)
        return 1
    return cmds[argv[1]](argv[2:])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
