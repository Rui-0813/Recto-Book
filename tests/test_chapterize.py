"""阶段 5 的分章测试：合法章首、提示词、解析、缓存、并发。

为什么用假引擎和临时目录
------------------------
这里断言的是**分章的规则**，不是模型的质量。真调一次 AI 要 $0.11，
而且回答每次都不一样 —— 测试会因为模型心情而红绿闪烁。
所以引擎用假的、缓存写进临时目录，**不碰真实 library/**。

零第三方依赖，直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_chapterize.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book import price_catalog, pricing  # noqa: E402

# 本机点过「更新价目」时，价格会被 library/prices.json 覆盖；
# 这个文件断言的是内置基线，所以把价目来源钉空。
price_catalog.load = lambda root=None: {}  # noqa: E731
from book.model import BLOCK_TEXT, BLOCK_TOOL, Block, SourceSession  # noqa: E402
from book.pipeline import chapterize, segment  # noqa: E402

SID = "aaaa1111-0000-4000-8000-000000000001"
SID2 = "bbbb2222-0000-4000-8000-000000000002"

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class FakeEngine:
    """只负责吞提示词、吐固定回答。"""

    def __init__(self, response, barrier: threading.Barrier | None = None):
        self.response = response
        self.barrier = barrier
        self.prompts: list[str] = []

    def ask_with_cost(self, prompt: str, *, timeout: float = 180):
        self.prompts.append(prompt)
        if self.barrier:
            self.barrier.wait(timeout=5)
        return self.response, 0.11


def mk_session(sid: str, n: int) -> SourceSession:
    """n 条消息，每条只有一段正文 —— 每条都合法当章首。"""
    return SourceSession(
        session_id=sid,
        title="测试会话",
        blocks=[
            Block(f"msg{i:04d}:0", BLOCK_TEXT, "human" if i % 2 == 0 else "assistant",
                  text=f"第{i}段正文内容")
            for i in range(n)
        ],
    )


def one_chapter(start: int = 0, title: str = "第一章") -> dict:
    return {"index": 0, "start_index": start, "block_id": f"msg{start:04d}:0",
            "title": title, "intro": ""}


# ── 1. 合法章首：只在消息开头切 ────────────────────────────────────


def test_valid_starts() -> None:
    print("\n[1] 合法章首")
    blocks = [
        Block("m1:0", BLOCK_TEXT, "human", text="第一段"),
        Block("m1:1", BLOCK_TEXT, "human", text="同一条消息的第二段"),
        Block("m2:0", BLOCK_TOOL, "assistant", tool_name="Bash"),
        Block("m2:1", BLOCK_TEXT, "assistant", text="回答一"),
        Block("m2:2", BLOCK_TEXT, "assistant", text="同一条回答的第二段"),
        Block("no-colon", BLOCK_TEXT, "human", text="没有冒号的独立块"),
        Block("", BLOCK_TEXT, "human", text="空 ID"),
        Block("m3:0", BLOCK_TEXT, "human", text="   "),
        Block("m3:1", BLOCK_TEXT, "human", text="第三段"),
    ]
    session = SourceSession(session_id=SID, blocks=blocks)
    units = segment.as_reading_units(session)

    got = chapterize.valid_starts(units)
    # m1:0 / m2:1 / no-colon / 空 ID / m3:1 —— 空白段 m3:0 被跳过
    check(got == [0, 3, 5, 6, 8], "同一条消息只有第一段正文合法", str(got))
    check(chapterize.valid_start_count(session) == len(got),
          "valid_start_count 与 valid_starts 一致",
          f"{chapterize.valid_start_count(session)} vs {len(got)}")

    # 消息前面的卡片不影响该消息的首段正文
    check(3 in got, "带前置工具卡片的消息，其首个正文段仍合法")

    # 空 ID 不能被折叠成同一条消息
    empty_ids = [i for i, b in enumerate(blocks) if not b.block_id]
    check(len(empty_ids) == 1 and empty_ids[0] in got, "空 block_id 用下标兜底")


# ── 2. 目标章数 / 提示词 ────────────────────────────────────────────


def test_target_and_prompt() -> None:
    print("\n[2] 目标章数与提示词")

    check(chapterize.target_chapters(100, 5) == 3, "100 字 → 至少 3 章")
    check(chapterize.target_chapters(18_000, 10) == 4, "18000 字 → 4 章")
    check(chapterize.target_chapters(10_000_000, 100) == 20, "极长 → 封顶 20")
    check(chapterize.target_chapters(9_000, 3) == 3, "不能超过合法章首数")
    check(chapterize.target_chapters(9_000, 2) == 0, "合法章首不足 3 → 0")

    long_human = "人" * (chapterize.USER_FULL_LIMIT + 100)
    long_ai = "机" * (chapterize.PREVIEW + 100)
    blocks = [
        Block("a:0", BLOCK_TEXT, "human", text=long_human),
        Block("b:0", BLOCK_TEXT, "assistant", text=long_ai),
        Block("c:0", BLOCK_TEXT, "human", text="短问题"),
        Block("d:0", BLOCK_TEXT, "assistant", text="短回答"),
    ]
    session = SourceSession(session_id=SID, blocks=blocks)
    units = segment.as_reading_units(session)

    lines, valid, total = chapterize._lines(session, units)
    check(valid == [0, 1, 2, 3], "四段正文都是合法章首", str(valid))
    check(total == len(long_human) + len(long_ai) + 6,
          "总字数统计全部正文", str(total))
    check("[0*] 用户 · %d字" % len(long_human) in lines,
          "用户行带 * 和字数")
    check("……（已截断）……" in lines, "超长用户文本被截断")
    check("…（末尾）…" in lines, "长 AI 段落补了结尾预览")
    check("[2*] 用户 · 3字: 短问题" in lines, "短用户文本给全文")

    engine = FakeEngine(json.dumps({
        "chapters": [
            {"start": 0, "title": "开头", "intro": ""},
            {"start": 2, "title": "转折", "intro": "用户换了话题"},
        ]
    }))
    result = chapterize.build(engine, session, units)
    prompt = engine.prompts[0]

    check(str(total) in prompt, "提示词含总字数")
    check("大约 3 章" in prompt, "提示词含目标章数")
    check("3000–6000" in prompt, "提示词含每章字数范围")
    check("[0*]" in prompt and "[3*]" in prompt, "每行带编号与章首星号")
    check(len(result["chapters"]) == 2, "解析出 2 章")
    check(result["cost"] == 0.11, "花费原样透出")


# ── 3. 解析校验 ────────────────────────────────────────────────────


def test_parse_validation() -> None:
    print("\n[3] 解析校验")
    session = mk_session(SID, 25)
    units = segment.as_reading_units(session)

    chapters = [
        {"start": "3*", "title": "三星号", "intro": ""},
        {"start": "3", "title": "重复起点", "intro": ""},
        {"start": 1, "title": "一", "intro": ""},
        {"start": "x", "title": "非数字", "intro": ""},
        {"start": True, "title": "布尔", "intro": ""},
        {"start": 999, "title": "非法起点", "intro": ""},
        "不是字典",
    ]
    chapters += [{"start": i, "title": f"第{i}章", "intro": ""} for i in range(2, 30)]

    engine = FakeEngine(json.dumps({"chapters": chapters}))
    result = chapterize.build(engine, session, units)
    got = result["chapters"]

    starts = [c["start_index"] for c in got]
    check(len(got) == chapterize.MAX_CHAPTERS, "超过 20 章被截断", str(len(got)))
    check(starts == sorted(starts), "章按起点有序", str(starts[:5]))
    check(len(set(starts)) == len(starts), "起点去重")
    check(starts[0] == 0, "首章强制对齐第一个合法章首")
    check(got[0]["title"] == "开头", "对齐出来的首章叫「开头」")
    check(all(units[c["start_index"]]["block_id"] == c["block_id"]
              for c in got), "每章 block_id 与其起点对齐")
    check(all(c["index"] == i for i, c in enumerate(got)), "index 连续")
    check("3*" in engine.prompts[0] or "[3*]" in engine.prompts[0],
          "星号被容忍")

    # 合法章首不足 3 段：不调用 AI、不花钱
    weak = mk_session(SID2, 2)
    weak_units = segment.as_reading_units(weak)
    no_engine = FakeEngine("不该被调用")
    r = chapterize.build(no_engine, weak, weak_units)
    check(r["chapters"] == [] and r["cost"] == 0.0, "正文太少返回空且 cost=0")
    check(no_engine.prompts == [], "正文太少不调用引擎")

    # 非 dict 结果：当作无可用分章，但保留花费
    class ListEngine(FakeEngine):
        def ask_with_cost(self, prompt, *, timeout=180):
            self.prompts.append(prompt)
            return "[1, 2, 3]", 0.11

    r = chapterize.build(ListEngine("x"), session, units)
    check(r["chapters"] == [] and r["cost"] == 0.11,
          "非 dict 结果保留已产生的花费")


# ── 4. rebuild 写缓存 ──────────────────────────────────────────────


def test_rebuild_cache() -> None:
    print("\n[4] rebuild 写新格式缓存")
    session = mk_session(SID, 6)
    units = segment.as_reading_units(session)
    response = json.dumps({"chapters": [
        {"start": 0, "title": "开头", "intro": ""},
        {"start": 3, "title": "后半", "intro": ""},
    ]})

    with tempfile.TemporaryDirectory() as td:
        # 预置一个无关条目：写回时绝不能把它冲掉
        p = Path(td) / "chapters.json"
        p.write_text(json.dumps({"other-key": {"chapters": [1]}}), encoding="utf-8")

        result = chapterize.rebuild(FakeEngine(response), session, units, root=td)
        cache = chapterize.load(td)

        check(set(cache) == {SID, "other-key"}, "无关条目仍在", str(set(cache)))
        entry = cache[SID]
        check(entry["unit_count"] == len(units), "unit_count 正确")
        check(entry["chapters"] == result["chapters"], "章节原样落盘")
        check(entry["hash"] == chapterize.fingerprint(session), "整场指纹写入")
        check(len(entry["block_ids"]) == len(session.blocks), "block_ids 写入")
        check(len(entry["block_hashes"]) == len(session.blocks), "block_hashes 写入")


# ── 5. 两种缓存格式 ────────────────────────────────────────────────


def test_cached_for_formats() -> None:
    print("\n[5] 两种缓存格式")
    session = mk_session(SID, 3)
    units = segment.as_reading_units(session)
    ch = one_chapter(0)

    with tempfile.TemporaryDirectory() as td:
        # 新格式：前缀匹配 + 追加内容补 naive tail
        chapterize.save({SID: chapterize.cache_entry(session, units, [ch])}, root=td)
        check(chapterize.cached_for(SID, session, units, root=td) == [ch],
              "新格式：内容未变命中")

        session2 = SourceSession(
            session_id=SID,
            blocks=session.blocks + [Block("new:0", BLOCK_TEXT, "human", text="新问题")],
        )
        units2 = segment.as_reading_units(session2)
        got = chapterize.cached_for(SID, session2, units2, root=td)
        check(got is not None and len(got) == 2, "追加内容补了低配章", str(got))
        check(got[-1]["start_index"] == 3 and got[-1]["title"].startswith("新问题"),
              "低配章落在新消息开头")

        # 早期块文本变化 → 旧章表作废
        session3 = mk_session(SID, 3)
        session3.blocks[0].text = "改了"
        check(chapterize.cached_for(SID, session3, None, root=td) is None,
              "早期块内容变化 → 缓存作废")

        # 老格式：整场 hash 精确匹配
        chapterize.save({SID: {"hash": chapterize.fingerprint(session),
                               "chapters": [ch]}}, root=td)
        check(chapterize.cached_for(SID, session, units, root=td) == [ch],
              "老格式：完全相同才命中")
        session4 = mk_session(SID, 3)
        session4.blocks[2].text = "末尾改了"
        check(chapterize.cached_for(SID, session4, None, root=td) is None,
              "老格式：内容变化 → None")


# ── 5b. 补图的显示属性不作废缓存 ───────────────────────────────────


def test_manual_image_keeps_cache() -> None:
    print("\n[5b] 补图的 data-occ / src 不算正文变化")
    session = mk_session(SID, 3)
    session.blocks[0].text = ('<AsyncImage query="封面" aspectRatio="3:4" '
                              'data-occ="0"/>')
    units = segment.as_reading_units(session)
    ch = one_chapter(0)

    with tempfile.TemporaryDirectory() as td:
        chapterize.save({SID: chapterize.cache_entry(session, units, [ch])},
                        root=td)
        # 用户补了一张图：src 从不存在的空串变成 /media/…，正文 JSONL 没变。
        session.blocks[0].text = (
            '<AsyncImage query="封面" aspectRatio="3:4" data-occ="0" '
            'src="/media/aaaa/a.png"/>')
        check(chapterize.cached_for(SID, session, None, root=td) == [ch],
              "补图前后仍命中同一份 AI 分章")


# ── 6. 并发不丢更新 ────────────────────────────────────────────────


def test_concurrent_rebuild() -> None:
    print("\n[6] 并发不丢更新")
    s1, s2 = mk_session(SID, 6), mk_session(SID2, 6)
    u1, u2 = segment.as_reading_units(s1), segment.as_reading_units(s2)
    barrier = threading.Barrier(2)
    response = json.dumps({"chapters": [
        {"start": 0, "title": "开头", "intro": ""},
        {"start": 3, "title": "后半", "intro": ""},
    ]})

    with tempfile.TemporaryDirectory() as td:
        errors: list[BaseException] = []

        def run(session, units):
            try:
                chapterize.rebuild(FakeEngine(response, barrier), session, units, root=td)
            except BaseException as e:      # noqa: BLE001 — 测试要看见任何异常
                errors.append(e)

        t1 = threading.Thread(target=run, args=(s1, u1))
        t2 = threading.Thread(target=run, args=(s2, u2))
        t1.start(); t2.start()
        t1.join(timeout=15); t2.join(timeout=15)

        cache = chapterize.load(td)
        check(not errors, "两个线程都没有抛异常", str(errors))
        check(SID in cache and SID2 in cache,
              "两场会话的缓存都在（锁内重新 load）", str(set(cache)))


def test_pricing() -> None:
    print("\n[7] 花费计算")
    check(pricing.price_for("deepseek-flash[1m]") is not None,
          "带 [1m] 后缀的模型名能认出来")
    check(pricing.price_for("acme-supermodel-9") is None,
          "没收录的模型返回 None（退回 CLI 的数）")

    peak = datetime(2026, 10, 19, 2, 0, tzinfo=timezone.utc)   # 周一
    off = datetime(2026, 10, 17, 12, 0, tzinfo=timezone.utc)   # 周六
    check(pricing.is_peak(peak), "周一 02:00 UTC 是高峰")
    check(not pricing.is_peak(off), "周六是空闲")

    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}
    check(abs(pricing.cost_from_usage(usage, "deepseek-flash", peak) - 1.50) < 1e-9,
          "高峰价：输入 0.30 + 输出 1.20 = $1.50")
    check(abs(pricing.cost_from_usage(usage, "deepseek-flash", off) - 0.75) < 1e-9,
          "空闲价是高峰的一半")

    cached = {"input_tokens": 1000, "cache_read_input_tokens": 800,
              "output_tokens": 0}
    got = pricing.cost_from_usage(cached, "deepseek-flash", peak)
    check(abs(got - (200 * 0.30 + 800 * 0.006) / 1_000_000) < 1e-12,
          "DeepSeek 的 input 里含缓存命中，不能重复计价", str(got))

    with tempfile.TemporaryDirectory() as td:
        pricing.record_sample({
            "model": "deepseek-flash", "prompt_chars": 10_000,
            "input_tokens": 22_471 + 7_000, "output_tokens": 1_000,
        }, td)
        samples = pricing.load_samples(td)
        check(len(samples) == 1, "用量样本落盘")
        ratio = pricing.learned_tokens_per_char(samples, "deepseek-flash[1m]")
        check(ratio is not None and abs(ratio - 0.7) < 1e-9,
              "从样本里学到 0.7 token/字", str(ratio))
        short = pricing.estimate_cost(1_000, 3, "deepseek-flash", td)
        long = pricing.estimate_cost(50_000, 20, "deepseek-flash", td)
        check(short is not None and long is not None and long > short,
              "提示词越长预估越高", f"{short} → {long}")


def main() -> int:
    test_valid_starts()
    test_target_and_prompt()
    test_parse_validation()
    test_rebuild_cache()
    test_cached_for_formats()
    test_manual_image_keeps_cache()
    test_concurrent_rebuild()
    test_pricing()

    print()
    if failures:
        print(f"{len(failures)} 项失败：")
        for label in failures:
            print("  ×", label)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
