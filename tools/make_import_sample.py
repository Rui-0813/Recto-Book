"""造「形状真实」的 ChatGPT 导出样本，用来手工验证导入器。

背景
----
仓库里没有真实的 ChatGPT 导出样本（仓库根那份被同学压平过，
``mapping`` 树已经没了），所以分片 / 嵌套 zip 的逻辑平时只有测试里的
合成数据覆盖。这个工具把同样的数据写成**磁盘上能双击导入的文件**，
方便在界面上走一遍：书架 → 导入… → 选文件 → 打开。

    D:\\Myapps\\Python.3.14.6\\python.exe -X utf8 tools\\make_import_sample.py
    D:\\Myapps\\Python.3.14.6\\python.exe -X utf8 tools\\make_import_sample.py --out D:\\tmp\\samples

产物（默认写到仓库的 ``_samples/``，已在 .gitignore 里）：

    conversations.json     裸 JSON 数组（直接选它）
    chatgpt-single.zip     老格式：zip 里一个 conversations.json
    chatgpt-sharded.zip    分片 conversations-000/001.json + manifest
    chatgpt-portal.zip     外层 zip → Conversations__….zip → 分片
                           （旁边还有 Ads__….zip 和 user.json 当干扰项）

每份样本包含 4 段对话；四份文件导入后应看到同样的 4 章 ——
对不上就说明容器解析又把内容漏掉了。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "_samples"

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass


def _message(role: str, parts: list, ts: float, *,
             content_type: str = "text", hidden: bool = False) -> dict:
    """一条 ChatGPT 消息。形状按官方导出抄，字段宁可多不可少。"""
    return {
        "id": None,                      # 官方这里是 uuid，解析器不用它
        "author": {"role": role, "name": None, "metadata": {}},
        "create_time": ts,
        "update_time": None,
        "content": {"content_type": content_type, "parts": parts},
        "status": "finished_successfully",
        "end_turn": True,
        "weight": 1.0,
        "metadata": {
            "is_visually_hidden_from_conversation": hidden,
            "model_slug": "gpt-4o",
        },
        "recipient": "all",
    }


def conversation(cid: str, title: str, exchanges: list[tuple[str, str]], *,
                 branch: bool = False, start: float = 1_700_000_000.0) -> dict:
    """把问答序列串成 mapping 链。

    ``branch=True`` 时在最后一条用户消息下再挂一个「旧回答」，
    ``current_node`` 指向新回答 —— 导入器必须只取当前分支。
    """
    mapping: dict[str, dict] = {}
    prev: str | None = None
    ts = start
    for i, (question, answer) in enumerate(exchanges):
        for role, text in (("user", question), ("assistant", answer)):
            nid = f"{cid}-n{i}{role[0]}"
            mapping[nid] = {"id": nid, "parent": prev, "children": [],
                            "message": _message(role, [text], ts)}
            if prev is None:
                mapping["client-created-root"] = {
                    "id": "client-created-root", "parent": None,
                    "children": [nid], "message": None,
                }
            else:
                mapping[prev]["children"].append(nid)
            prev, ts = nid, ts + 60

    assert prev is not None
    current = prev

    if branch:
        # 从最后一条用户消息分叉：旧的回答还留在树里，但 current_node
        # 仍指向最后那条助手消息 —— 导入器应当只读当前分支。
        user_node = mapping[prev]["parent"]
        alt = f"{cid}-alt"
        mapping[alt] = {
            "id": alt, "parent": user_node, "children": [],
            "message": _message("assistant", ["（这是一条被编辑掉的旧回答）"],
                                ts + 1),
        }
        mapping[user_node]["children"].append(alt)
        ts += 2

    # 真实导出末尾常有一条隐藏的系统消息 / 内部推理，导入时应当跳过。
    hidden = f"{cid}-hidden"
    mapping[hidden] = {
        "id": hidden, "parent": current, "children": [],
        "message": _message("system", ["你是一个乐于助人的助手。"], ts,
                            hidden=True),
    }
    mapping[current]["children"].append(hidden)

    return {
        "title": title,
        "create_time": start,
        "update_time": ts,
        "mapping": mapping,
        "current_node": current,
        "conversation_id": cid,
        "id": cid,
    }


def sample_conversations() -> list[dict]:
    return [
        conversation("s-0001", "分片导入是什么", [
            ("什么是分片导出？",
             "ChatGPT 在账号数据变多以后，会把 conversations.json 切成 "
             "conversations-000.json、conversations-001.json 等几片。"),
            ("那导入器怎么处理？",
             "按编号顺序把每一片都读进来，合并成同一本书的章节。"),
        ]),
        conversation("s-0002", "公式与代码", [
            ("写一个质能方程。",
             "$$E = mc^2$$\n\n行内的写法是 $a^2 + b^2 = c^2$。"),
            ("给一段 Python。",
             "```python\nprint('hello')\n```"),
        ], branch=True),
        conversation("s-0003", "被隐藏的消息", [
            ("这条对话里有隐藏消息吗？",
             "有：导出数据末尾挂着一条 is_visually_hidden_from_conversation "
             "的系统消息，导入时会被跳过。"),
        ]),
        conversation("s-0004", "最后一段", [
            ("这是第四段对话。", "收到，它应该成为这本书的第四章。"),
        ], start=1_700_100_000.0),
    ]


def _payload(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")


def _zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser(description="生成导入器测试样本")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT,
                    help=f"输出目录（默认 {DEFAULT_OUT}）")
    args = ap.parse_args()
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)

    convs = sample_conversations()
    full = _payload(convs)
    half = len(convs) // 2

    single_zip = _zip_bytes({"conversations.json": full})

    sharded_zip = _zip_bytes({
        "manifest.json": _payload({"version": 1,
                                   "total_conversations": len(convs)}),
        "conversations-000.json": _payload(convs[:half]),
        "conversations-001.json": _payload(convs[half:]),
    })

    portal_zip = _zip_bytes({
        "user.json": _payload({"email": "sample@example.com"}),
        "Ads__sample-chatgpt-0001.zip": _zip_bytes({
            "ads.json": _payload({"ads": []}),
        }),
        "Conversations__sample-chatgpt-0001.zip": sharded_zip,
    })

    files = {
        "conversations.json": full,
        "chatgpt-single.zip": single_zip,
        "chatgpt-sharded.zip": sharded_zip,
        "chatgpt-portal.zip": portal_zip,
    }
    for name, data in files.items():
        (out / name).write_bytes(data)
        print(f"  {name:<24} {len(data):>8} 字节")

    print(f"\n写到 {out}")
    print(f"每份应导入 4 段对话 / "
          f"{sum(len(c['mapping']) for c in convs)} 个树节点；"
          "打开后应看到 4 章。")
    print("提示：改完 book/ 下的 Python 记得重启服务再导入。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
