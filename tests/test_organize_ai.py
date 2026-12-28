"""AI 归置（只决定「书在哪个分组」）—— 不联网、不花钱。

覆盖：
    - 中英提示词：都写清「只选分组，不分章/不改名/不合并」
    - 未归置：plan 建议 → apply 后书进目标组，标题/区间不变
    - 导入的对话：归属存进 overrides.imported_groups，书本从合成组消失
    - 无效 AI 返回、同名新组、保留名、无候选、授权失败
    - 删除分组 / 删除导入 时清掉归属映射

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_organize_ai.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

from book import api, overrides  # noqa: E402
from book.errors import UserValueError  # noqa: E402
from book.model import BLOCK_TEXT, Block, SourceSession  # noqa: E402
from book.sources.base import Source  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class StaticSource(Source):
    """两场普通会话。不碰磁盘，也不会有新的内容进来。"""

    name = "claude-code"

    def __init__(self, sessions: list[SourceSession]):
        self._sessions = {s.session_id: s for s in sessions}

    def list_sessions(self):
        return [(sid, s.title) for sid, s in self._sessions.items()]

    def read_session(self, sid: str) -> SourceSession:
        if sid not in self._sessions:
            raise FileNotFoundError(sid)
        return self._sessions[sid]

    def mtime_of(self, sid: str):
        return (1, 1) if sid in self._sessions else (0, 0)


class FakeEngine:
    def __init__(self, answer: str, cost: float = 0.0012,
                 cost_known: bool = True):
        self.answer = answer
        self.cost = cost
        self.last_meta = {"cost_known": cost_known}
        self.prompts: list[str] = []

    def ask(self, prompt: str, *, timeout: float = 180) -> str:
        self.prompts.append(prompt)
        return self.answer

    def ask_with_cost(self, prompt: str, *, timeout: float = 180):
        self.prompts.append(prompt)
        return self.answer, self.cost


def make_sessions() -> list[SourceSession]:
    return [
        SourceSession(
            session_id="11111111" + "0" * 24,
            title="会话一：项目计划",
            cwd="/work/project",
            started_at="2026-01-05T09:00:00",
            blocks=[
                Block("s1m0:0", BLOCK_TEXT, "human", text="我们来做项目计划。"),
                Block("s1m1:0", BLOCK_TEXT, "assistant", text="好的，先列目标。"),
            ],
        ),
        SourceSession(
            session_id="22222222" + "0" * 24,
            title="会话二：数学复习",
            cwd="/work/math",
            started_at="2026-03-02T09:00:00",
            blocks=[
                Block("s2m0:0", BLOCK_TEXT, "human", text="帮我复习微积分。"),
                Block("s2m1:0", BLOCK_TEXT, "assistant", text="从极限开始。"),
            ],
        ),
    ]


EXPORT_A = [{"name": "读书笔记", "chat_messages": [
    {"sender": "human", "text": "这本书在讲什么？"},
    {"sender": "assistant", "text": "讲如何做笔记。"},
]}]
EXPORT_B = [{"name": "旅行计划", "chat_messages": [
    {"sender": "human", "text": "帮我规划一次旅行。"},
    {"sender": "assistant", "text": "先定目的地。"},
]}]


def find_group(lib: dict, gid: str) -> dict | None:
    return next((g for g in lib.get("groups") or [] if g.get("id") == gid), None)


def group_by_title(lib: dict, title: str) -> dict | None:
    return next((g for g in lib.get("groups") or [] if g.get("title") == title), None)


def assignments_from(items: list[dict]) -> list[dict]:
    out = []
    for it in items:
        s = it.get("suggested") or {}
        if s.get("type") == "existing":
            out.append({"id": it["id"], "kind": it["kind"],
                        "group_id": s["group_id"]})
        elif s.get("type") == "new":
            out.append({"id": it["id"], "kind": it["kind"],
                        "new_group": s["title"]})
    return out


INITIAL_OVERRIDES = {
    "layout": {
        "groups": [{
            "id": "g-test", "title": "项目", "summary": "",
            "hidden": False, "empty_ok": True, "books": [],
        }],
    },
}


def main() -> int:
    old_source = api._source
    old_load, old_save, old_mtime = overrides.load, overrides.save, overrides.mtime
    old_arrange_load = api.arrange.load
    old_cached = api.chapterize.cached_for
    old_engine = api._get_engine

    try:
        with tempfile.TemporaryDirectory(prefix="organize-ai-test-") as tmp:
            root = Path(tmp)
            imports_root = root / "imports"
            ov_path = root / "overrides.json"
            ov_path.write_text(json.dumps(INITIAL_OVERRIDES, ensure_ascii=False),
                               encoding="utf-8")

            adapter = ImportedSource(imports_root)
            api._source = SourceRegistry([StaticSource(make_sessions()), adapter])
            api._cache.clear()
            api._library_cache = None

            overrides.load = lambda root=None: old_load(root if root else Path(tmp))
            overrides.save = lambda data, root=None: old_save(
                data, root if root else Path(tmp))
            overrides.mtime = lambda root=None: old_mtime(
                root if root else Path(tmp))
            api.arrange.load = lambda: {}
            api.chapterize.cached_for = lambda *a, **k: None

            def reset_overrides():
                ov_path.write_text(json.dumps(INITIAL_OVERRIDES,
                                              ensure_ascii=False),
                                   encoding="utf-8")
                api._library_cache = None

            def use_engine(eng):
                api._get_engine = lambda: eng

            # 导入两份文件，作为「导入的对话」的候选。
            for name, payload in (("导出A.json", EXPORT_A),
                                  ("导出B.json", EXPORT_B)):
                upload = root / name
                upload.write_text(json.dumps(payload, ensure_ascii=False),
                                  encoding="utf-8")
                api.import_export(upload, name, root=imports_root)

            print("── 1. 初始书架 ────────────────────────────────────")
            lib = api.library_payload()
            unplaced = find_group(lib, "g-unplaced")
            imported_g = find_group(lib, "g-imported")
            check(unplaced is not None and len(unplaced["books"]) == 2,
                  "两场普通会话都在「未归置」",
                  str(len((unplaced or {}).get("books") or [])))
            check(imported_g is not None and len(imported_g["books"]) == 2,
                  "两份导入各占一本",
                  str(len((imported_g or {}).get("books") or [])))
            check(unplaced.get("organizable") is True
                  and imported_g.get("organizable") is True,
                  "两种分组都标了 organizable")

            print("\n── 2. 提示词语言 ──────────────────────────────────")
            cands, targets, _d, _f = api._organize_context("g-unplaced", "zh")
            p_zh = api._organize_prompt(cands, targets, "zh")
            p_en = api._organize_prompt(cands, targets, "en")
            check("只做一件事：选分组" in p_zh and "开场白" in p_zh,
                  "中文提示词写清只选分组")
            check("Do only one thing: choose a group" in p_en
                  and "Opening:" in p_en,
                  "英文提示词写清只选分组")
            check("只做一件事" not in p_en and "开场白" not in p_en,
                  "英文提示词没有中文模板残留")
            check("Do NOT re-chapter" in p_en, "英文明确禁止重新分章")

            print("\n── 2b. AI 用已有组名 new_group → 视为现有分组 ──────")
            same_name = json.dumps({"assignments": [
                {"id": "C0", "new_group": "项目"},
            ]})
            use_engine(FakeEngine(same_name))
            plan_same = api.ai_organize_plan("g-unplaced")
            s0 = plan_same["items"][0]["suggested"]
            check(s0.get("type") == "existing"
                  and s0.get("group_id") == "g-test",
                  "new_group 与现有组同名时按现有组处理", str(s0))

            print("\n── 2c. 分类维度：提示词与持久化 ──────────────────")
            p_dim = api._organize_prompt(cands, targets, "zh", "按项目", True)
            check("分类维度：按项目" in p_dim and "不要换成别的轴" in p_dim,
                  "维度写进中文提示词")
            p_infer = api._organize_prompt(cands, targets, "zh", "", True)
            check("未指定" in p_infer and '"dimension"' in p_infer,
                  "没定维度时要求 AI 推断并写回")
            p_deny = api._organize_prompt(cands, targets, "zh", "按项目", False)
            check("NONE" in p_deny and "new_group" not in p_deny,
                  "关闭新建时不给 new_group 样例、给 NONE 出口")
            p_en = api._organize_prompt(cands, targets, "en",
                                        "By project", True)
            check("Classification axis: By project" in p_en
                  and "分类维度" not in p_en,
                  "英文提示词也有维度段、没有中文残留")

            use_engine(FakeEngine(json.dumps({"assignments": [
                {"id": "C0", "group": "G0"},
            ]})))
            plan_dim = api.ai_organize_plan(
                "g-unplaced", dimension="按项目", allow_new=False)
            saved_org = overrides.load().get("organize") or {}
            check(saved_org.get("dimension") == "按项目"
                  and saved_org.get("allow_new") is False,
                  "维度与新建开关存进 overrides", str(saved_org))
            check(plan_dim.get("dimension") == "按项目"
                  and plan_dim.get("dimension_source") == "user",
                  "plan 回带维度与来源",
                  str(plan_dim.get("dimension_source")))

            print("\n── 2d. 让 AI 推断维度 ────────────────────────────")
            reset_overrides()          # 清掉刚存的维度
            use_engine(FakeEngine(json.dumps({
                "dimension": "按工作目录",
                "assignments": [{"id": "C0", "group": "G0"}],
            })))
            plan_inf = api.ai_organize_plan("g-unplaced")
            check(plan_inf.get("dimension") == "按工作目录"
                  and plan_inf.get("dimension_source") == "inferred",
                  "AI 推断的维度被采用")
            check((overrides.load().get("organize") or {}).get("dimension")
                  == "按工作目录",
                  "推断的维度也存下来，下次不再问")

            print("\n── 2e. 关闭新建 + NONE 出口 ──────────────────────")
            reset_overrides()
            use_engine(FakeEngine(json.dumps({"assignments": [
                {"id": "C0", "group": "NONE"},
                {"id": "C1", "new_group": "临时组"},
            ]})))
            plan_none = api.ai_organize_plan(
                "g-unplaced", dimension="按主题", allow_new=False)
            s_none = plan_none["items"][0]["suggested"]
            s_new = plan_none["items"][1]["suggested"]
            check(s_none.get("type") == "skip",
                  "NONE 解析成「暂不移动」", str(s_none))
            check(s_new.get("type") == "skip"
                  and s_new.get("wanted_new") == "临时组",
                  "关闭新建时 new_group 降级成跳过并保留名字", str(s_new))
            check(plan_none.get("new_blocked") == ["临时组"],
                  "new_blocked 告诉界面 AI 想建什么",
                  str(plan_none.get("new_blocked")))
            check(plan_none.get("ignored") == 0,
                  "NONE 与 new_group 都不算无效建议",
                  str(plan_none.get("ignored")))

            # 后面的用例要回到默认设置（允许新建），否则会被这里存的
            # allow_new=False 影响 —— 测试之间的隔离靠这条。
            reset_overrides()

            print("\n── 3. 未归置：无效建议 + 正常应用 ─────────────────")
            bad = json.dumps({"assignments": [
                {"id": "C99", "group": "G0"},       # 未知候选
                {"id": "C0", "group": "G99"},        # 越界分组
                {"id": "C0", "group": "G0"},         # 有效
                {"id": "C0", "new_group": "重复"},    # 重复候选，忽略
            ]})
            use_engine(FakeEngine(bad))
            plan = api.ai_organize_plan("g-unplaced")
            check(plan.get("ok") is True, "plan 返回 ok")
            check(plan.get("ignored") == 3, "三条无效建议被计入 ignored",
                  str(plan.get("ignored")))
            check(plan.get("cost") == 0.0012 and plan.get("cost_known") is True,
                  "花费与可信度透传", str(plan.get("cost")))
            first = plan["items"][0]
            check(first["suggested"].get("type") == "existing"
                  and first["suggested"].get("group_id") == "g-test",
                  "有效建议指向现有分组", str(first["suggested"]))
            check(plan["items"][1]["suggested"].get("type") == "skip",
                  "没有有效建议的书默认「暂不移动」")

            before_titles = {b["title"] for b in unplaced["books"]}
            applied = api.ai_organize_apply("g-unplaced",
                                             assignments_from(plan["items"]))
            check(applied.get("moved") == 1 and applied.get("created") == 0,
                  "只移动一本，没有新建组", str(applied))
            check(len(applied.get("remaining_titles") or []) == 1,
                  "apply 回带留在原处的书名",
                  str(applied.get("remaining_titles")))
            lib2 = api.library_payload()
            check(find_group(lib2, "g-unplaced") is not None
                  and len(find_group(lib2, "g-unplaced")["books"]) == 1,
                  "另一本仍留在「未归置」")
            project = find_group(lib2, "g-test")
            check(project is not None and len(project["books"]) == 1,
                  "第一本进了「项目」组")
            check(project["books"][0]["title"] in before_titles,
                  "书名没有被改", project["books"][0]["title"])
            check(bool(project["books"][0]["segments"]),
                  "区间（segments）保留")

            # 不允许用已有分组名新建：apply 层也挡一次，而不是悄悄并进去。
            remaining_id = find_group(lib2, "g-unplaced")["books"][0]["id"]
            rejected = api.ai_organize_apply("g-unplaced", [{
                "id": remaining_id, "kind": "unplaced",
                "new_group": "项目",
            }])
            check(rejected.get("skipped") == 1 and rejected.get("created") == 0
                  and rejected.get("moved") == 0,
                  "用已有组名新建会被跳过", str(rejected))
            still = api.library_payload()
            check(len(group_by_title(still, "项目")["books"]) == 1,
                  "「项目」组没有被重复创建/塞入第二本")

            # 第二本：建议一个新分组
            again = json.dumps({"assignments": [
                {"id": "C0", "new_group": "数学复习"},
            ]})
            use_engine(FakeEngine(again))
            plan2 = api.ai_organize_plan("g-unplaced")
            applied2 = api.ai_organize_apply(
                "g-unplaced", assignments_from(plan2["items"]))
            check(applied2.get("created") == 1 and applied2.get("moved") == 1,
                  "新分组被创建并收走第二本", str(applied2))
            lib3 = api.library_payload()
            math = group_by_title(lib3, "数学复习")
            check(math is not None and len(math["books"]) == 1,
                  "「数学复习」组存在且有书")
            check(find_group(lib3, "g-unplaced") is None,
                  "「未归置」空了，不再显示")

            print("\n── 3b. 组内顺序：旧的在上、新的在下 ──────────────")
            reset_overrides()
            lib_ord = api.library_payload()
            u_ord = find_group(lib_ord, "g-unplaced")
            starts = [b["started_at"] for b in (u_ord or {}).get("books") or []]
            check(len(set(starts)) == 2 and starts == sorted(starts, reverse=True),
                  "未归置仍是新的在上（查找用）", str(starts))
            # 复核面板按「未归置」的顺序给出建议（新 → 旧），apply 也照这个
            # 顺序搬书；书架出口要把它翻回「旧 → 新」，分组才像一本合订本。
            assign = [{"id": b["id"], "kind": "unplaced", "group_id": "g-test"}
                      for b in u_ord["books"]]
            api.ai_organize_apply("g-unplaced", assign)
            grp_ord = find_group(api.library_payload(), "g-test")
            starts2 = [b["started_at"] for b in (grp_ord or {}).get("books") or []]
            check(len(starts2) == 2 and starts2 == sorted(starts2),
                  "普通分组：最上面最旧、最下面最新", str(starts2))

            print("\n── 4. 导入的对话：授权失败 ────────────────────────")
            reset_overrides()

            def deny():
                raise UserValueError("license.required", "需要授权码")

            api._get_engine = deny
            denied = api.ai_organize_plan("g-imported")
            check(denied.get("code") == "license.required",
                  "授权错误码原样透传", str(denied.get("code")))
            check(not overrides.load()["imported_groups"],
                  "授权失败没有写归属映射")

            print("\n── 5. 导入的对话：同名新组合并 ────────────────────")
            dup = json.dumps({"assignments": [
                {"id": "C0", "new_group": "论文"},
                {"id": "C1", "new_group": " 论文 "},
            ]})
            use_engine(FakeEngine(dup))
            plan3 = api.ai_organize_plan("g-imported")
            check(all(it["suggested"].get("type") == "new" for it in plan3["items"]),
                  "两本都被建议进新分组")
            applied3 = api.ai_organize_apply(
                "g-imported", assignments_from(plan3["items"]))
            check(applied3.get("created") == 1 and applied3.get("placed") == 2,
                  "同名新组只建一个，两本都归置", str(applied3))
            lib4 = api.library_payload()
            paper = group_by_title(lib4, "论文")
            check(paper is not None and len(paper["books"]) == 2,
                  "「论文」组里有两本")
            check(all(b.get("imported") is True for b in paper["books"]),
                  "两本仍标为 imported")
            check(find_group(lib4, "g-imported") is None,
                  "「导入的对话」空了，不再显示")
            all_import_books = [b for g in lib4["groups"] for b in g["books"]
                                if b.get("imported")]
            check(len(all_import_books) == 2, "导入书只出现一次，没有重复挂载")
            placed_book = api.book_payload(paper["books"][0]["id"])
            check(placed_book.get("imported") is True and placed_book.get("chapters"),
                  "归置后的导入书仍能正常打开",
                  str(placed_book.get("error", "")))

            print("\n── 6. 删除分组会清掉归属映射 ──────────────────────")
            gid = paper["id"]
            api.edit({"action": "delete_view_group", "group_id": gid})
            check(not overrides.load()["imported_groups"],
                  "删除分组后 imported_groups 清空")
            lib5 = api.library_payload()
            back = find_group(lib5, "g-imported")
            check(back is not None and len(back["books"]) == 2,
                  "两本导入书回落到「导入的对话」")

            print("\n── 7. 删除导入会清掉归属映射 ──────────────────────")
            sid0 = (find_group(lib5, "g-imported")["books"][0]["sources"] or [""])[0]
            data = overrides.load()
            data.setdefault("imported_groups", {})[sid0] = "g-test"
            overrides.save(data)
            api.delete_import(sid0, root=imports_root)
            check(sid0 not in overrides.load().get("imported_groups", {}),
                  "delete_import 清掉这条映射")

            print("\n── 8. 无候选：不拿引擎、不花钱 ────────────────────")
            api._source = SourceRegistry([StaticSource(make_sessions())])
            api._cache.clear()
            api._library_cache = None

            def boom():
                raise AssertionError("无候选时不应该拿引擎")

            api._get_engine = boom
            try:
                api.ai_organize_plan("g-imported")
                check(False, "应当抛 organize.no_candidates")
            except UserValueError as e:
                check(getattr(e, "err_code", "") == "organize.no_candidates",
                      "无候选返回 organize.no_candidates",
                      str(getattr(e, "err_code", "")))

            print("\n── 9. overrides 新字段往返 ────────────────────────")
            rt = root / "roundtrip"
            rt.mkdir()
            old_save({"parts": {}}, rt)
            fresh = old_load(rt)
            check(fresh.get("imported_groups") == {},
                  "旧文件缺字段时补成空字典")
            fresh["imported_groups"]["abc"] = "g-x"
            old_save(fresh, rt)
            check(old_load(rt)["imported_groups"].get("abc") == "g-x",
                  "新字段能保存并读回")
            check(fresh.get("organize")
                  == {"dimension": "", "allow_new": True},
                  "旧文件缺 organize 时给默认值",
                  str(fresh.get("organize")))
            fresh["organize"]["dimension"] = "按项目"
            fresh["organize"]["allow_new"] = False
            old_save(fresh, rt)
            back = old_load(rt).get("organize") or {}
            check(back.get("dimension") == "按项目"
                  and back.get("allow_new") is False,
                  "归置设置能保存并读回", str(back))
    finally:
        api._source = old_source
        overrides.load, overrides.save, overrides.mtime = (
            old_load, old_save, old_mtime)
        api.arrange.load = old_arrange_load
        api.chapterize.cached_for = old_cached
        api._get_engine = old_engine
        api._cache.clear()
        api._library_cache = None

    print()
    if failures:
        print(f"FAILED {len(failures)}:")
        for f in failures:
            print("  -", f)
        return 1
    print("所有 AI 归置测试通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
