"""书内对话生成器测试 —— 假引擎、临时书库，不碰 HTTP、不联网。

覆盖第 5 步的四条硬约定：
    1. 只在完整收到回答后落盘；
    2. 中止 / 报错不留半截回答；
    3. 同一会话同时只能有一路生成（busy）；
    4. 费用未知时 cost = None，不谎报 0。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_chat_stream.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import chat  # noqa: E402
from book.engine.base import Engine  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class FakeEngine(Engine):
    """按脚本吐事件；记录收到的 messages。"""

    name = "fake"

    def __init__(self, events_factory):
        self.events_factory = events_factory
        self.seen = None
        self.include_usage_seen = None

    def ask(self, prompt, *, timeout=180):
        return ""

    def stream_events(self, messages, *, include_usage=True, timeout=180):
        self.seen = messages
        self.include_usage_seen = include_usage
        yield from self.events_factory()


def done_event(text, *, cost_known=True, usd=0.0012):
    return {
        "type": "done",
        "text": text,
        "finish_reason": "stop",
        "meta": {
            "model": "fake-model",
            "usage": {"input_tokens": 10, "output_tokens": 5,
                      "cache_read_input_tokens": 0},
            "usd": usd if cost_known else None,
            "cost_known": cost_known,
        },
    }


def make_session(live: LiveSource, *, user="第一问", answer="第一答",
                 extra=0) -> str:
    sid = live.create_session()
    live.append_message(sid, "human", user)
    live.append_message(sid, "assistant", answer)
    for i in range(extra):
        role = "human" if i % 2 == 0 else "assistant"
        live.append_message(sid, role, f"补充 {i}")
    return sid


def assistant_texts(live: LiveSource, sid: str) -> list[str]:
    return [b.text for b in live.read_session(sid).blocks
            if b.role == "assistant"]


def test_normal_reply(live: LiveSource) -> None:
    print("── 1. 正常流式回答 ─────────────────────────────────")
    sid = make_session(live)
    eng = FakeEngine(lambda: [
        {"type": "delta", "text": "这是"},
        {"type": "delta", "text": "回答。"},
        done_event("这是回答。"),
    ])

    events = list(chat.stream_reply(sid, source=live, engine=eng))
    kinds = [e["type"] for e in events]
    check(kinds == ["start", "delta", "delta", "done"],
          "事件顺序 start → delta… → done", str(kinds))

    view = events[0]["view_block_id"]
    check(view.startswith(sid[:8] + ":") and view.endswith(":0"),
          "view_block_id 用视图前缀", view)
    answer_block_id = view[len(sid[:8]) + 1:]
    check(events[-1]["view_block_id"] == view, "done 带回同一个 view id")
    check(events[1]["text"] + events[2]["text"] == "这是回答。", "增量拼成全文")

    saved = live.read_session(sid)
    check(saved.blocks[-1].role == "assistant", "助手消息已落盘")
    check(saved.blocks[-1].block_id == answer_block_id,
          "落盘块 id 和前端看到的 view id 一致", saved.blocks[-1].block_id)
    check(saved.blocks[-1].text == "这是回答。", "落盘的是完整回答")

    done = events[-1]
    check(done["cost_known"] is True and done["cost"] == 0.0012, "带回费用")
    check(done["usage"]["input_tokens"] == 10, "带回 usage")
    check(done["model"] == "fake-model", "带回模型名")
    check(done["finish_reason"] == "stop", "带回结束原因")
    check(eng.include_usage_seen is True, "请求 usage 统计")

    roles = [m["role"] for m in eng.seen]
    check(roles[0] == "system", "上下文以 system 开头")
    check(roles[1:] == ["user", "assistant"], "历史角色映射正确", str(roles))


def test_unknown_cost(live: LiveSource) -> None:
    print("\n── 2. 费用未知 ─────────────────────────────────────")
    sid = make_session(live, user="问", answer="答")
    eng = FakeEngine(lambda: [
        {"type": "delta", "text": "好"},
        done_event("好", cost_known=False),
    ])
    events = list(chat.stream_reply(sid, source=live, engine=eng))
    done = events[-1]
    check(done["type"] == "done", "未知费用不影响完成")
    check(done["cost_known"] is False and done["cost"] is None,
          "费用未知时 cost=None（不是 0.00）", repr(done["cost"]))


def test_abort(live: LiveSource) -> None:
    print("\n── 3. 中止不留半截 ─────────────────────────────────")
    sid = make_session(live, user="问", answer="答")
    before = assistant_texts(live, sid)
    eng = FakeEngine(lambda: [
        {"type": "delta", "text": "写到一半"},
        {"type": "delta", "text": "……"},
        done_event("写到一半……"),
    ])

    gen = chat.stream_reply(sid, source=live, engine=eng)
    first = next(gen)
    check(first["type"] == "start", "先拿到 start")
    check(next(gen)["type"] == "delta", "再拿到一小段正文")
    gen.close()                     # 模拟用户点「停止」/ 关标签页

    check(assistant_texts(live, sid) == before,
          "中止后盘上没有半截回答", str(assistant_texts(live, sid)))
    check(not chat.is_busy(sid), "中止后 busy 锁释放")


def test_pre_start_error(live: LiveSource) -> None:
    print("\n── 4. 发头前的错误 ─────────────────────────────────")
    sid = make_session(live, user="问", answer="答")
    before = assistant_texts(live, sid)

    def explode():
        raise RuntimeError("连接「测试服务」失败")
        yield                          # 让它成为生成器函数

    gen = chat.stream_reply(sid, source=live, engine=FakeEngine(explode))
    try:
        next(gen)
        check(False, "上游连不上时应在 start 之前抛错")
    except RuntimeError as e:
        check("连接" in str(e), "异常原样抛出，HTTP 层可回 502", str(e)[:40])
    check(assistant_texts(live, sid) == before, "失败不留半截")
    check(not chat.is_busy(sid), "失败后 busy 锁释放")


def test_midstream_error(live: LiveSource) -> None:
    print("\n── 5. 流中断 ───────────────────────────────────────")
    sid = make_session(live, user="问", answer="答")
    before = assistant_texts(live, sid)

    def broken():
        yield {"type": "delta", "text": "半截"}
        raise RuntimeError("上游断了")

    events = list(chat.stream_reply(
        sid, source=live, engine=FakeEngine(broken)))
    check([e["type"] for e in events] == ["start", "delta", "error"],
          "start 之后用 error 事件收场", str([e["type"] for e in events]))
    check("上游断了" in events[-1]["error"], "错误信息透传")
    check(assistant_texts(live, sid) == before, "中断不留半截")


def test_busy(live: LiveSource) -> None:
    print("\n── 6. 同一会话 busy ────────────────────────────────")
    sid = make_session(live, user="问", answer="答")
    eng = FakeEngine(lambda: [
        {"type": "delta", "text": "慢"},
        done_event("慢"),
    ])
    gen = chat.stream_reply(sid, source=live, engine=eng)
    next(gen)
    check(chat.is_busy(sid), "生成中标记 busy")

    second = chat.stream_reply(sid, source=live, engine=eng)
    try:
        next(second)
        check(False, "第二个请求应被拒绝")
    except chat.ChatBusy as e:
        check("正在生成" in str(e), "busy 给出人话", str(e)[:40])
    finally:
        second.close()

    gen.close()
    check(not chat.is_busy(sid), "结束后释放 busy")

    events = list(chat.stream_reply(sid, source=live, engine=eng))
    check(events[-1]["type"] == "done", "释放后可以继续生成")


def test_tutor_plan_sync(live: LiveSource) -> None:
    print("\n── 7. 辅导计划随回答同步 ──────────────────────────")
    from book import plan

    sid = make_session(live, user="我想学常微分方程", answer="先问你三个问题")
    plan.create(sid, root=live.root)
    plan.set_items(sid, [
        {"id": "p1", "title": "一阶线性方程", "done": False},
        {"id": "p2", "title": "全微分方程", "done": False},
        {"id": "p3", "title": "积分因子", "done": False},
    ], root=live.root)

    text = ("到这里你用自己的话复述一遍了，这一节可以过关。\n\n"
            "- [x] 一阶线性方程\n"
            "- [ ] 全微分方程\n"
            "- [ ] 积分因子")
    eng = FakeEngine(lambda: [
        {"type": "delta", "text": text},
        done_event(text),
    ])
    events = list(chat.stream_reply(sid, source=live, engine=eng))
    check(events[-1]["type"] == "done", "带任务列表的回答正常结束")

    got = plan.read(sid, root=live.root)
    check([x["done"] for x in got["items"]] == [True, False, False],
          "回答里的 [x] 同步进计划", str(got and got["items"]))
    check([x["id"] for x in got["items"]] == ["p1", "p2", "p3"],
          "同步不改条目结构")


def test_build_messages_limits() -> None:
    print("\n── 8. 上下文裁剪 ───────────────────────────────────")
    from book.model import BLOCK_TEXT, Block, SourceSession

    blocks = [Block(f"{i:032x}:0", BLOCK_TEXT,
                    "human" if i % 2 == 0 else "assistant",
                    text=f"消息{i}")
              for i in range(25)]
    session = SourceSession(session_id="0" * 32, blocks=blocks)
    msgs = chat.build_messages(session)
    check(len(msgs) == 1 + chat.HISTORY_MESSAGES,
          "只带最近 20 条（另加 system）", f"{len(msgs)} 条")
    check(msgs[-1]["content"] == "消息24", "保留的是最新消息")
    check(msgs[1]["content"] == "消息5", "丢弃的是最旧消息", msgs[1]["content"])

    big = [Block(f"{i:032x}:0", BLOCK_TEXT, "human",
                 text="字" * 20000) for i in range(3)]
    msgs = chat.build_messages(
        SourceSession(session_id="0" * 32, blocks=big), char_limit=30000)
    check(len(msgs) == 2, "字数上限只留下最新一条", f"{len(msgs)} 条")

    try:
        chat.build_messages(SourceSession(session_id="0" * 32, blocks=[]))
        check(False, "空会话应该报错")
    except ValueError:
        check(True, "空会话给出人话错误")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="chat-test-") as tmp:
        live = LiveSource(Path(tmp) / "live")
        test_normal_reply(live)
        test_unknown_cost(live)
        test_abort(live)
        test_pre_start_error(live)
        test_midstream_error(live)
        test_busy(live)
        test_tutor_plan_sync(live)
        test_build_messages_limits()

    print()
    if failures:
        print(f"[FAIL] {len(failures)} 项失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("[PASS] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
