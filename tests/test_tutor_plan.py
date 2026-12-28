"""辅导模式的状态文件：建、读、开场信息、任务列表解析、写保护。

不联网、不碰真实书库，全部在临时目录里跑。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_tutor_plan.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import plan  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


def test_roundtrip(root: Path) -> None:
    sid = "a" * 32
    check(plan.read(sid, root=root) is None, "没有文件时读出 None")

    made = plan.create(sid, root=root)
    check(made["mode"] == plan.MODE_TUTOR, "创建的是辅导模式")
    check(plan.exists(sid, root=root), "计划文件已落盘")

    got = plan.read(sid, root=root)
    check(got is not None and got["items"] == [], "读回空计划")
    again = plan.create(sid, root=root)
    check(again["updated_at"] == made["updated_at"], "重复 create 不覆盖已有计划")


def test_intake(root: Path) -> None:
    sid = "b" * 32
    plan.create(sid, root=root)

    plan.append_intake(sid, "我想三周学会 Python", root=root)
    plan.append_intake(sid, "  零基础，\n没写过完整程序  ", root=root)
    plan.append_intake(sid, "  ", root=root)          # 空白忽略
    plan.append_intake(sid, "每天 30 分钟", root=root)
    plan.append_intake(sid, "第四条不该进来", root=root)

    got = plan.read(sid, root=root)
    check(len(got["intake"]) == plan.INTAKE_MAX,
          f"开场信息最多 {plan.INTAKE_MAX} 条", f"{len(got['intake'])} 条")
    check(got["intake"][0] == "我想三周学会 Python", "第一条原样保存")
    check(got["intake"][1] == "零基础， 没写过完整程序", "换行压成空格")
    check(got["intake"][2] == "每天 30 分钟", "空白条目不占名额")

    long = "字" * (plan.INTAKE_CHARS + 50)
    plan.append_intake(sid, long, root=root)
    check(len(plan.read(sid, root=root)["intake"]) == 3,
          "满了之后不再追加")

    sid2 = "e" * 32
    plan.create(sid2, root=root)
    plan.append_intake(sid2, long, root=root)
    check(len(plan.read(sid2, root=root)["intake"][0]) == plan.INTAKE_CHARS,
          "单条超长时截断")


def test_parse_items() -> None:
    text = (
        "这是学习计划。\n"
        "- [ ] 第 1 步：变量与类型\n"
        "- [x] **第 2 步**：条件与循环\n"
        "- [ ] 第 3 步：函数与参数\n"
    )
    items = plan.parse_items(text)
    check(len(items) == 3, "解析出 3 步", f"{len(items)} 步")
    check(items[0]["title"] == "变量与类型", "剥掉「第 1 步：」", items[0]["title"])
    check(items[1]["title"] == "条件与循环", "剥掉粗体和步骤前缀", items[1]["title"])
    check(items[1]["done"] is True, "x 标记成已完成")

    check(plan.parse_items("- [ ] 甲\n- [ ] 乙") == [],
          "只有 2 条且没有「计划」字样，不当成计划")
    check(len(plan.parse_items("学习计划：\n- [ ] 甲\n- [ ] 乙")) == 2,
          "有「计划」字样时 2 条也认")
    check(len(plan.parse_items("- [ ] 甲\n- [ ] 乙\n- [ ] 丙")) == 3,
          "3 条以上不需要关键词")

    nested = "学习计划：\n- [ ] 顶层\n    - [ ] 缩进太深\n- [ ] 另一条"
    check(len(plan.parse_items(nested)) == 2, "只认顶层任务列表")

    english = "Plan:\n- [ ] Step 1: types\n- [ ] Step 2: loops"
    check(len(plan.parse_items(english)) == 2, "英文任务列表也能解析")

    numbered = "计划：\n- [ ] 1. 变量\n- [ ] 2. 函数"
    numbered_items = plan.parse_items(numbered)
    check(numbered_items and numbered_items[0]["title"] == "变量",
          "剥掉「1. 」这种数字前缀",
          str(numbered_items[:1]))

    two = "- [x] 变量\n- [ ] 循环"
    check(plan.parse_items(two) == [], "默认仍要求两步时出现「计划」字样")
    check(len(plan.parse_items(two, require_plan_word=False)) == 2,
          "同步已有计划时两步也解析（靠标题匹配兜底）")


def test_set_items(root: Path) -> None:
    sid = "c" * 32
    plan.create(sid, root=root)

    first = [
        {"id": "p1", "title": "变量", "done": True},
        {"id": "p2", "title": "循环", "done": False},
    ]
    plan.set_items(sid, first, source_block_id="msg1", root=root)
    got = plan.read(sid, root=root)
    check([x["title"] for x in got["items"]] == ["变量", "循环"], "写入第一版计划")
    check(got["source_block_id"] == "msg1", "记住来源块")

    second = [
        {"id": "p1", "title": "别覆盖1", "done": False},
        {"id": "p2", "title": "别覆盖2", "done": False},
    ]
    plan.set_items(sid, second, root=root)
    got = plan.read(sid, root=root)
    check(got["items"][0]["title"] == "变量", "默认不覆盖已有计划")

    plan.set_items(sid, second, root=root, replace=True)
    got = plan.read(sid, root=root)
    check(got["items"][0]["title"] == "别覆盖1", "replace=True 时才覆盖")

    check(plan.set_items(sid, [{"title": "只有一条"}], root=root,
                         replace=True) is None,
          "少于 2 条拒绝写入")


def test_set_done(root: Path) -> None:
    sid = "f" * 32
    plan.create(sid, root=root)
    plan.set_items(sid, [
        {"id": "p1", "title": "变量", "done": False},
        {"id": "p2", "title": "循环", "done": False},
    ], root=root)

    got = plan.set_done(sid, "p1", True, root=root)
    check(got is not None and got["items"][0]["done"] is True,
          "勾选第一步")
    check(plan.read(sid, root=root)["items"][1]["done"] is False,
          "别的步骤不受影响")

    got = plan.set_done(sid, "p1", False, root=root)
    check(got["items"][0]["done"] is False, "取消勾选")
    check(plan.set_done(sid, "nope", True, root=root) is None,
          "不存在的步骤返回 None")
    check(plan.set_done("0" * 32, "p1", True, root=root) is None,
          "不存在的会话返回 None")


def test_sync_done(root: Path) -> None:
    """模型复述的任务列表：只同步已有条目的勾选，不改结构。"""
    sid = "9" * 32
    plan.create(sid, root=root)
    plan.set_items(sid, [
        {"id": "p1", "title": "变量、类型", "done": False},
        {"id": "p2", "title": "条件与循环", "done": False},
        {"id": "p3", "title": "函数", "done": False},
    ], root=root)

    got = plan.sync_done(sid, [
        {"title": "变量类型", "done": True},
        {"title": "条件与循环", "done": True},
        {"title": "函数", "done": False},
    ], root=root)
    check(got is not None
          and [x["done"] for x in got["items"]] == [True, True, False],
          "按归一化标题同步勾选", str(got and got["items"]))
    check([x["id"] for x in got["items"]] == ["p1", "p2", "p3"],
          "不新增条目、不改 id、不改顺序")

    before = plan.read(sid, root=root)["items"]
    plan.sync_done(sid, [
        {"title": "完全对不上的练习甲", "done": True},
        {"title": "完全对不上的练习乙", "done": True},
    ], root=root)
    check(plan.read(sid, root=root)["items"] == before,
          "标题全都对不上时不改计划（防止练习清单污染）")

    got = plan.sync_done(sid, [{"title": "条件与循环", "done": False}],
                         root=root)
    check(got["items"][1]["done"] is True,
          "复述里漏写 [x] 不会取消用户已勾的步骤（只勾上、不取消）")
    check(plan.sync_done("0" * 32, [{"title": "x", "done": True}],
                         root=root) is None,
          "没有计划的会话返回 None")


def test_merge() -> None:
    old = [
        {"id": "p1", "title": "变量、类型", "done": True},
        {"id": "p2", "title": "条件与循环：猜数字", "done": False},
        {"id": "p3", "title": "已废弃的步骤", "done": True},
    ]
    new = [
        {"id": "n1", "title": "变量类型", "done": False},
        {"id": "n2", "title": "条件与循环（猜数字）", "done": False},
        {"id": "n3", "title": "函数", "done": False},
    ]
    merged = plan.merge(old, new)
    check([x["title"] for x in merged][:3]
          == ["变量类型", "条件与循环（猜数字）", "函数"],
          "新计划在前，标题用新版本", str(merged))
    check(merged[0]["done"] is True, "标点不同的同一标题继承勾选")
    check(merged[1]["done"] is False, "旧条目没勾选的保持未勾选")
    check(merged[3]["title"] == "已废弃的步骤",
          "匹配不上的旧步骤追加在末尾")
    check(old[0]["done"] is True and old[1]["title"] == "条件与循环：猜数字",
          "merge 不修改入参")


def test_replan(root: Path) -> None:
    """重新规划：新计划在前，旧勾选保留，没匹配上的旧步骤不丢。"""
    sid = "e" * 32
    plan.create(sid, root=root)
    plan.set_items(sid, [
        {"id": "p1", "title": "变量、类型", "done": False},
        {"id": "p2", "title": "条件与循环", "done": True},
        {"id": "p3", "title": "已废弃的步骤", "done": True},
    ], root=root)
    plan.set_done(sid, "p1", True, root=root)

    got = plan.replan(sid, [
        {"id": "n1", "title": "变量类型", "done": False},
        {"id": "n2", "title": "函数", "done": False},
    ], source_block_id="answer-1", root=root)

    check(got is not None, "重新规划返回新计划")
    titles = [x["title"] for x in got["items"]]
    check(titles[:2] == ["变量类型", "函数"],
          "新计划排在最前", str(titles))
    check(got["items"][0]["done"] is True,
          "标点不同的同名步骤继承勾选")
    check(got["items"][1]["done"] is False, "新步骤默认未完成")
    check(got["items"][2]["title"] == "条件与循环"
          and got["items"][2]["done"] is True,
          "没匹配上的旧步骤追加在末尾，勾选保留")
    check(got["source_block_id"] == "answer-1", "记录来源回答块")

    stored = plan.read(sid, root=root)
    check(stored["items"] == got["items"], "合并结果已落盘")
    check(plan.replan("0" * 32, [{"title": "x"}, {"title": "y"}],
                      root=root) is None,
          "没有计划的会话返回 None")

    root.joinpath(f"f{'f' * 31}.plan.json").write_text(
        '{"mode": "chat", "items": []}', encoding="utf-8")
    check(plan.replan("f" * 32, [{"title": "x"}, {"title": "y"}],
                      root=root) is None,
          "非辅导会话不能重新规划")


def test_concurrent(root: Path) -> None:
    """两个标签页同时勾选：不能丢更新，也不能留下半截 JSON。"""
    sid = "3" * 32
    plan.create(sid, root=root)
    plan.set_items(sid, [
        {"id": "p1", "title": "变量", "done": False},
        {"id": "p2", "title": "循环", "done": False},
    ], root=root)

    errors: list[str] = []

    def worker(item_id: str) -> None:
        for _ in range(30):
            if plan.set_done(sid, item_id, True, root=root) is None:
                errors.append(item_id)

    threads = [threading.Thread(target=worker, args=("p1",)),
               threading.Thread(target=worker, args=("p2",))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    got = plan.read(sid, root=root)
    check(not errors, "并发写入没有报错", str(errors))
    check(got is not None and got["items"][0]["done"] is True
          and got["items"][1]["done"] is True,
          "并发写完后两格都是勾上的", str(got and got["items"]))


def test_delete(root: Path) -> None:
    sid = "1" * 32
    plan.create(sid, root=root)
    check(plan.delete(sid, root=root) is True, "删除已存在的计划")
    check(plan.read(sid, root=root) is None, "删完之后读不到")
    check(plan.delete(sid, root=root) is False, "重复删除是幂等的")


def test_bad_file(root: Path) -> None:
    sid = "d" * 32
    path = plan.path_of(sid, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ 这不是 JSON", encoding="utf-8")
    check(plan.read(sid, root=root) is None, "坏文件读出 None，不崩")
    check(plan.append_intake(sid, "x", root=root) is None, "坏文件不写入")

    path.write_text('{"mode": "chat"}', encoding="utf-8")
    check(plan.read(sid, root=root) is None, "非辅导模式返回 None")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="tutor-test-") as tmp:
        root = Path(tmp) / "live"
        test_roundtrip(root)
        test_intake(root)
        test_parse_items()
        test_set_items(root)
        test_set_done(root)
        test_sync_done(root)
        test_merge()
        test_replan(root)
        test_concurrent(root)
        test_delete(root)
        test_bad_file(root)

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
