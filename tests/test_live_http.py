"""书内对话的 HTTP 端到端测试 —— 真 ThreadingHTTPServer + 假引擎。

覆盖第 6 步：
    - POST /api/live/new、/message 的返回结构
    - NDJSON 逐行到达
    - 发头之前失败 → 普通 JSON 502
    - 发头之后失败 → error 事件
    - 同会话并发 → 409
    - 客户端断开 → 不崩、不落盘、busy 释放

不联网、不碰真实书库。

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_live_http.py
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

import run  # noqa: E402
from book import api, chat, plan as plan_mod  # noqa: E402
from book.engine.base import Engine  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


class ScriptEngine(Engine):
    name = "script"

    def __init__(self, events_factory):
        self.events_factory = events_factory

    def ask(self, prompt, *, timeout=180):
        return ""

    def stream_events(self, messages, *, include_usage=True, timeout=180):
        yield from self.events_factory()


def done_event(text):
    return {
        "type": "done",
        "text": text,
        "finish_reason": "stop",
        "meta": {"model": "fake", "usage": {"input_tokens": 1,
                                            "output_tokens": 1,
                                            "cache_read_input_tokens": 0},
                 "usd": 0.0, "cost_known": True},
    }


class CaptureEngine(ScriptEngine):
    """把收到的 messages 记下来，然后正常结束。"""

    def __init__(self, box):
        super().__init__(lambda: [done_event("好的")])
        self.box = box

    def stream_events(self, messages, *, include_usage=True, timeout=180):
        self.box["messages"] = messages
        return super().stream_events(messages, include_usage=include_usage,
                                     timeout=timeout)


class QuietHandler(run.Handler):
    def log_message(self, *args):
        pass


class Server:
    def __init__(self):
        handler = partial(QuietHandler, directory=str(run.WEB))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.host, self.port = self.httpd.server_address[:2]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    def get_json(self, path: str):
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def post_json(self, path: str, payload: dict):
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def reply(self, sid: str, *, read_lines: int | None = None,
              payload: dict | None = None):
        """POST reply，返回 (status, headers, 已经读到的行, 连接)。"""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        conn.request("POST", f"/api/live/{sid}/reply",
                     body=json.dumps(payload or {}).encode("utf-8"),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        lines = []
        if read_lines is not None:
            for _ in range(read_lines):
                raw = resp.readline()
                if not raw:
                    break
                lines.append(json.loads(raw.decode("utf-8")))
            return resp.status, dict(resp.getheaders()), lines, (conn, resp)
        while True:
            raw = resp.readline()
            if not raw:
                break
            lines.append(json.loads(raw.decode("utf-8")))
        conn.close()
        return resp.status, dict(resp.getheaders()), lines, None

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def main() -> int:
    old_source = api._source
    old_get_engine = api._get_engine
    engine_box = {"engine": ScriptEngine(lambda: [])}
    api._get_engine = lambda: engine_box["engine"]

    with tempfile.TemporaryDirectory(prefix="live-http-test-") as tmp:
        live = LiveSource(Path(tmp) / "live")
        api._source = SourceRegistry([live])
        api._cache.clear()
        api._library_cache = None
        srv = Server()
        try:
            print("── 1. /api/live/new ───────────────────────────────")
            status, data = srv.post_json("/api/live/new", {"text": "第一问"})
            check(status == 200, "新建对话返回 200", str(status))
            sid = data.get("session_id", "")
            check(len(sid) == 32, "返回 32 位 session_id", sid)
            check(data.get("book_id", "").startswith("b-"),
                  "返回合成的书 id", data.get("book_id", ""))
            msg = data.get("message") or {}
            check(msg.get("block_id", "").endswith(":0"), "块 id 形状正确")
            check(msg.get("view_block_id", "").startswith(sid[:8] + ":"),
                  "视图 id 带会话前缀", msg.get("view_block_id", ""))
            ch = data.get("chapter") or {}
            check(ch.get("index") == 0 and ch.get("start_index") == 0,
                  "第一章从 0 开始", str(ch))
            check(ch.get("title") == "第一问", "章名取消息内容", ch.get("title", ""))
            check((Path(tmp) / "live" / f"{sid}.jsonl").is_file(),
                  "第一条消息立刻落盘")

            print("\n── 2. /message ─────────────────────────────────────")
            status, data = srv.post_json(f"/api/live/{sid}/message",
                                         {"text": "第二问"})
            check(status == 200, "追加消息返回 200", str(status))
            check(data["chapter"]["index"] == 1, "章号递增")
            check(data["chapter"]["start_index"] == 1, "单元位置递增")
            check(len(live.read_session(sid).blocks) == 2, "盘上多了一条")

            status, data = srv.post_json("/api/live/" + "f" * 32 + "/message",
                                         {"text": "给不存在的会话"})
            check(status == 404, "不存在的会话不会凭空创建", str(status))
            check(not (Path(tmp) / "live" / ("f" * 32 + ".jsonl")).exists(),
                  "拼错的 sid 没有造出文件")

            print("\n── 3. 正常流式回答 ─────────────────────────────────")
            engine_box["engine"] = ScriptEngine(lambda: [
                {"type": "delta", "text": "这是"},
                {"type": "delta", "text": "回答。"},
                done_event("这是回答。"),
            ])
            status, headers, lines, _ = srv.reply(sid)
            check(status == 200, "流式响应 200", str(status))
            check("ndjson" in headers.get("Content-Type", ""),
                  "Content-Type 是 NDJSON", headers.get("Content-Type", ""))
            check([x["type"] for x in lines] == ["start", "delta", "delta", "done"],
                  "事件逐行到达且顺序正确", str([x["type"] for x in lines]))
            check(lines[-1]["text"] == "这是回答。", "done 带完整文本")
            check(live.read_session(sid).blocks[-1].role == "assistant",
                  "完成之后才落盘助手消息")

            print("\n── 3b. 辅导模式 ───────────────────────────────────")
            seen_t: dict = {}
            engine_box["engine"] = CaptureEngine(seen_t)
            status, data = srv.post_json(
                "/api/live/new", {"text": "我想三周学会 Python",
                                  "mode": "tutor"})
            check(status == 200, "辅导模式新建返回 200", str(status))
            tsid = data.get("session_id", "")
            tplan = Path(tmp) / "live" / f"{tsid}.plan.json"
            check(tplan.is_file(), "创建了 plan.json")
            saved = json.loads(tplan.read_text(encoding="utf-8"))
            check(saved.get("mode") == "tutor", "计划文件标记为 tutor")
            check(saved.get("intake") == ["我想三周学会 Python"],
                  "首条消息进了 intake", str(saved.get("intake")))

            srv.post_json(f"/api/live/{tsid}/message", {"text": "零基础"})
            saved = json.loads(tplan.read_text(encoding="utf-8"))
            check(len(saved.get("intake") or []) == 2,
                  "第二条消息也进 intake", str(saved.get("intake")))

            status, _h, lines, _c = srv.reply(tsid)
            check(status == 200 and lines[-1]["type"] == "done",
                  "辅导模式能正常回答", str(status))
            system = (seen_t.get("messages") or [{}])[0].get("content", "")
            check("私人教师" in system, "辅导提示词生效")
            check("我想三周学会 Python" in system, "开场信息注入提示词")
            check("零基础" in system, "第二条开场信息注入提示词")
            check("这是第一轮" in system,
                  "还没有助手回复 → 注入第一轮规则")

            # 第一轮回答之后（假引擎只回「好的」，不含任务列表），
            # 下一轮应该提醒「计划还没制定」，而不是继续当第一轮。
            srv.post_json(f"/api/live/{tsid}/message", {"text": "继续"})
            seen_t2: dict = {}
            engine_box["engine"] = CaptureEngine(seen_t2)
            srv.reply(tsid)
            system2 = (seen_t2.get("messages") or [{}])[0].get("content", "")
            check("还没有制定" in system2, "助手回复过 → 提醒给出计划")
            check("这是第一轮" not in system2, "第二轮不再注入第一轮规则")

            check(not (Path(tmp) / "live" / f"{sid}.plan.json").exists(),
                  "普通会话没有计划文件")

            print("\n── 3c. 计划接口 ───────────────────────────────────")
            plan_mod.set_items(tsid, [
                {"id": "p1", "title": "变量", "done": False},
                {"id": "p2", "title": "循环", "done": False},
            ], root=live.root)

            status, data = srv.get_json(f"/api/live/{tsid}/plan")
            check(status == 200 and data["plan"]["items"][0]["title"] == "变量",
                  "GET 计划返回条目", f"{status} {data}")

            blocks_before = len(live.read_session(tsid).blocks)
            status, data = srv.post_json(
                f"/api/live/{tsid}/plan", {"item_id": "p1", "done": True})
            check(status == 200
                  and data["plan"]["items"][0]["done"] is True,
                  "POST 勾选第一步", f"{status} {data}")
            saved = json.loads(tplan.read_text(encoding="utf-8"))
            check(saved["items"][0]["done"] is True, "勾选写进了 plan.json")
            check(len(live.read_session(tsid).blocks) == blocks_before,
                  "勾选不改写书的内容层")

            status, data = srv.get_json(f"/api/live/{sid}/plan")
            check(status == 200 and data.get("plan") is None,
                  "普通会话 GET 计划返回 null")

            status, err = srv.post_json(
                f"/api/live/{sid}/plan", {"item_id": "p1", "done": True})
            check(status == 404 and err.get("code") == "live.not_tutor",
                  "普通会话勾选 → 404 live.not_tutor",
                  f"{status} {err.get('code')}")

            status, err = srv.post_json(
                f"/api/live/{tsid}/plan", {"item_id": "nope", "done": True})
            check(status == 404 and err.get("code") == "live.plan_item_missing",
                  "不存在的步骤 → 404", f"{status} {err.get('code')}")

            status, err = srv.post_json(
                f"/api/live/{tsid}/plan", {"item_id": "p1", "done": "yes"})
            check(status == 400 and err.get("code") == "live.bad_plan_done",
                  "done 不是布尔 → 400", f"{status} {err.get('code')}")

            status, err = srv.get_json("/api/live/" + "f" * 32 + "/plan")
            check(status == 404 and err.get("code") == "live.not_found",
                  "不存在的会话 GET 计划 → 404",
                  f"{status} {err.get('code')}")

            status, err = srv.get_json("/api/live/not-a-sid/plan")
            check(status == 400 and err.get("code") == "live.bad_sid",
                  "非法 sid → 400", f"{status} {err.get('code')}")

            status, err = srv.post_json(
                "/api/live/new", {"text": "x", "mode": "nope"})
            check(status == 400 and err.get("code") == "live.bad_mode",
                  "未知模式 → 400 live.bad_mode",
                  f"{status} {err.get('code')}")

            print("\n── 3d. 重新规划 ───────────────────────────────────")
            calls = {"n": 0}
            new_text = "新的计划：\n- [ ] 1. 变量\n- [ ] 2. 函数\n- [ ] 3. 循环"

            def new_plan_events():
                calls["n"] += 1
                return [{"type": "delta", "text": new_text},
                        done_event(new_text)]

            # 上一节把 p1「变量」勾上了；重新规划要保住这个勾。
            engine_box["engine"] = ScriptEngine(new_plan_events)
            status, _h, lines, _c = srv.reply(tsid, payload={"replan": True})
            done = lines[-1] if lines else {}
            check(status == 200 and done.get("plan_replan") == "ok",
                  "重新规划成功 → done.plan_replan = ok",
                  f"{status} {done.get('plan_replan')}")
            check(calls["n"] == 1, "重新规划只调用一次模型", str(calls["n"]))
            saved = json.loads(tplan.read_text(encoding="utf-8"))
            titles = [x["title"] for x in saved["items"]]
            check(titles == ["变量", "函数", "循环"],
                  "计划换成新顺序并保留未匹配旧步骤", str(titles))
            check(saved["items"][0]["done"] is True,
                  "同名步骤的勾选被继承", str(saved["items"][0]))
            check(saved["source_block_id"],
                  "记录新计划的来源回答块", saved["source_block_id"])

            before = tplan.read_bytes()
            engine_box["engine"] = ScriptEngine(
                lambda: [done_event(new_text)])
            status, _h, lines, _c = srv.reply(tsid)
            check(lines and "plan_replan" not in lines[-1],
                  "普通回答不带 plan_replan")
            check(tplan.read_bytes() == before,
                  "普通回答里的任务列表不覆盖已有计划")

            engine_box["engine"] = ScriptEngine(
                lambda: [done_event("这次没有任务列表")])
            status, _h, lines, _c = srv.reply(tsid, payload={"replan": True})
            check(lines[-1].get("plan_replan") == "failed",
                  "解析失败 → done.plan_replan = failed")
            check(tplan.read_bytes() == before, "解析失败保留旧计划")

            real_replan = plan_mod.replan

            def broken_replan(*_a, **_k):
                raise OSError("磁盘满了")

            plan_mod.replan = broken_replan
            try:
                engine_box["engine"] = ScriptEngine(
                    lambda: [done_event(new_text)])
                status, _h, lines, _c = srv.reply(tsid,
                                                  payload={"replan": True})
            finally:
                plan_mod.replan = real_replan
            check(lines[-1].get("plan_replan") == "failed",
                  "写盘失败 → done.plan_replan = failed")
            check(tplan.read_bytes() == before, "写盘失败不动旧计划")

            engine_box["engine"] = ScriptEngine(lambda: [done_event("x")])
            status, _h, lines, _c = srv.reply(sid, payload={"replan": True})
            check(status == 400 and lines and
                  lines[0].get("code") == "live.not_tutor",
                  "普通会话重新规划 → 400 live.not_tutor",
                  f"{status} {lines[:1]}")

            _st, empty = srv.post_json(
                "/api/live/new", {"text": "还没有计划", "mode": "tutor"})
            empty_sid = empty.get("session_id", "")
            status, _h, lines, _c = srv.reply(empty_sid,
                                              payload={"replan": True})
            check(status == 400 and lines and
                  lines[0].get("code") == "live.replan_empty",
                  "空计划重新规划 → 400 live.replan_empty",
                  f"{status} {lines[:1]}")

            status, err = srv.post_json(f"/api/live/{tsid}/reply",
                                        {"replan": "yes"})
            check(status == 400 and err.get("code") == "live.bad_replan",
                  "replan 不是布尔 → 400 live.bad_replan",
                  f"{status} {err.get('code')}")

            print("\n── 4. 发头前失败 → 502 ─────────────────────────────")
            sid2 = srv.post_json("/api/live/new", {"text": "再开一本"})[1]["session_id"]

            def explode():
                raise RuntimeError("连接「测试服务」失败")
                yield

            engine_box["engine"] = ScriptEngine(explode)
            status, data = srv.post_json(f"/api/live/{sid2}/reply", {})
            check(status == 502, "上游失败 → 502", str(status))
            check("连接" in data.get("error", ""), "错误原文可见",
                  data.get("error", "")[:40])
            check(not chat.is_busy(sid2), "失败后释放 busy")

            print("\n── 5. 发头后失败 → error 事件 ──────────────────────")

            def broken():
                yield {"type": "delta", "text": "半截"}
                raise RuntimeError("上游断了")

            engine_box["engine"] = ScriptEngine(broken)
            status, _h, lines, _c = srv.reply(sid2)
            check(status == 200, "已经开始的头不能改状态码", str(status))
            check([x["type"] for x in lines] == ["start", "delta", "error"],
                  "以 error 事件收场", str([x["type"] for x in lines]))
            check("上游断了" in lines[-1]["error"], "错误信息透传")
            roles = [b.role for b in live.read_session(sid2).blocks]
            check(roles == ["human"], "中断不留半截助手消息", str(roles))

            print("\n── 6. 并发 → 409 ───────────────────────────────────")
            with chat.busy(sid2):
                status, data = srv.post_json(f"/api/live/{sid2}/message",
                                             {"text": "并发"})
                check(status == 409, "消息接口忙时 409", str(status))
                status, data = srv.post_json(f"/api/live/{sid2}/reply", {})
                check(status == 409, "回复接口忙时 409", str(status))

            print("\n── 7. 客户端断开 ───────────────────────────────────")

            def slow():
                yield {"type": "delta", "text": "第一段"}
                time.sleep(0.8)
                yield {"type": "delta", "text": "第二段"}
                yield done_event("第一段第二段")

            engine_box["engine"] = ScriptEngine(slow)
            before = len(live.read_session(sid2).blocks)
            _s, _h, _lines, conns = srv.reply(sid2, read_lines=2)  # start + 一段
            conn, resp = conns
            # 先把 response 持有的读缓冲关掉，再关 socket —— 否则 IO 引用
            # 还在，Python 不会真正 close(fd)，服务端也就收不到 FIN。
            resp.close()
            conn.close()                                         # 客户端断开

            deadline = time.time() + 4
            while time.time() < deadline and chat.is_busy(sid2):
                time.sleep(0.05)
            check(not chat.is_busy(sid2), "断开后 busy 释放")
            time.sleep(0.2)
            saved = [(b.role, b.text) for b in live.read_session(sid2).blocks]
            check(len(saved) == before,
                  "断开后不落盘半截回答", f"{before} → {saved}")

            print("\n── 8. 发图片 ───────────────────────────────────────")
            old_media = run.MEDIA
            old_vision = api.vision_status
            old_limit = run.live_media.MAX_REQUEST_BYTES
            old_file_limit = run.live_files.MAX_FILES_REQUEST_BYTES
            run.MEDIA = Path(tmp) / "media"
            api.vision_status = lambda root=None: {
                "status": "yes", "provider": "deepseek",
                "model": "deepseek-flash"}
            png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
            shot = {"mime": "image/png", "name": "shot.png",
                    "data": base64.b64encode(png).decode("ascii"),
                    "w": 800, "h": 600}
            try:
                status, data = srv.post_json(
                    "/api/live/new", {"text": "看图", "images": [shot]})
                check(status == 200, "带图新建对话 200", str(status))
                sid3 = data.get("session_id", "")
                blocks = data.get("blocks") or []
                check([b["kind"] for b in blocks] == ["text", "image"],
                      "返回文字 + 图片两个块", str([b["kind"] for b in blocks]))
                check(data["chapter"]["start_index"] == 0,
                      "章首从第一个块开始", str(data["chapter"]))
                img_url = blocks[-1]["image_url"]
                check(img_url.startswith("/media/"), "图片 URL 指向 /media", img_url)

                with urllib.request.urlopen(
                        f"http://{srv.host}:{srv.port}{img_url}", timeout=5) as r:
                    served = r.read()
                    ctype = r.headers.get("Content-Type", "")
                check(served == png and ctype == "image/png",
                      "GET /media 能取回同一张图", ctype)

                # 纯图消息：start_index 必须等于追加前的块数
                before = len(live.read_session(sid3).blocks)
                status, data = srv.post_json(
                    f"/api/live/{sid3}/message",
                    {"text": "", "images": [shot]})
                check(status == 200, "纯图消息 200", str(status))
                check(data["chapter"]["start_index"] == before,
                      "纯图消息的章首 = 追加前块数",
                      f"{before} → {data['chapter']['start_index']}")
                check(data["message"]["block_id"].endswith(":1"),
                      "纯图消息的第一个块是 :1", data["message"]["block_id"])

                # 超张数
                status, data = srv.post_json(
                    f"/api/live/{sid3}/message",
                    {"text": "x", "images": [shot] * 5})
                check(status == 400 and data.get("code") == "live.image_too_many",
                      "超过 4 张 → 400 live.image_too_many",
                      f"{status} {data.get('code')}")

                # 请求体上限（临时调小，不真的传 24MB）。
                # 守卫取两个上限的较大值，所以两边都要调。
                run.live_media.MAX_REQUEST_BYTES = 100
                run.live_files.MAX_FILES_REQUEST_BYTES = 100
                status, data = srv.post_json(
                    f"/api/live/{sid3}/message",
                    {"text": "x" * 500})
                check(status == 413 and data.get("code") == "live.body_too_big",
                      "Content-Length 超限 → 413", f"{status} {data.get('code')}")

                # 模型不支持图片：直接拦，不落盘
                run.live_media.MAX_REQUEST_BYTES = old_limit
                run.live_files.MAX_FILES_REQUEST_BYTES = old_file_limit
                api.vision_status = lambda root=None: {
                    "status": "no", "provider": "deepseek",
                    "model": "deepseek-v4-pro"}
                before = len(live.read_session(sid3).blocks)
                status, data = srv.post_json(
                    f"/api/live/{sid3}/message",
                    {"text": "再看", "images": [shot]})
                check(status == 400
                      and data.get("code") == "live.vision_unsupported",
                      "文本模型 + 图片 → 400 live.vision_unsupported",
                      f"{status} {data.get('code')}")
                check(len(live.read_session(sid3).blocks) == before,
                      "被拦下的消息没有落盘")

                # 回答生成时，带图历史要以多模态数组送进引擎
                api.vision_status = lambda root=None: {
                    "status": "yes", "provider": "deepseek",
                    "model": "deepseek-flash"}
                seen = {}
                engine_box["engine"] = CaptureEngine(seen)
                status, _h, lines, _c = srv.reply(sid3)
                check(status == 200 and lines[-1]["type"] == "done",
                      "带图会话能正常回答", str(status))
                user_turns = [m for m in seen.get("messages") or []
                              if m.get("role") == "user"]
                check(any(isinstance(m.get("content"), list) for m in user_turns),
                      "引擎收到多模态 content 数组")

                print("\n── 9. 发文件 ───────────────────────────────────")
                doc = b"Hello attachment"
                item = {"name": "note.txt",
                        "data": base64.b64encode(doc).decode("ascii")}
                status, data = srv.post_json(
                    "/api/live/new", {"text": "读一下", "files": [item]})
                check(status == 200, "带文件新建对话 200", str(status))
                sid4 = data.get("session_id", "")
                blocks = data.get("blocks") or []
                kinds = [b["kind"] for b in blocks]
                check(kinds == ["text", "file"], "返回文字 + 文件两个块",
                      str(kinds))
                fblock = blocks[-1]
                check(fblock.get("card") == "attachment",
                      "文件块走 attachment 卡片")
                check(fblock.get("file_chars") == len(doc),
                      "字数来自解析结果", str(fblock.get("file_chars")))
                check(str(fblock.get("file_text_id", "")).endswith(".text.txt"),
                      "带抽取文字的文件名")

                with urllib.request.urlopen(
                        f"http://{srv.host}:{srv.port}{fblock['file_url']}",
                        timeout=5) as r:
                    served = r.read()
                    disp = r.headers.get("Content-Disposition", "")
                check(served == doc, "GET /media 能取回原件")
                check(disp.startswith("attachment"),
                      "非图片一律当下载（防页面执行）", disp)

                text_url = (fblock["file_url"].rsplit("/", 1)[0] + "/"
                            + fblock["file_text_id"])
                with urllib.request.urlopen(
                        f"http://{srv.host}:{srv.port}{text_url}",
                        timeout=5) as r:
                    got = r.read().decode("utf-8")
                check(got == doc.decode("utf-8"), "抽取文字能单独取回", got[:20])

                # 回答时，附件正文要进提示词
                seen2: dict = {}
                engine_box["engine"] = CaptureEngine(seen2)
                status, _h, lines, _c = srv.reply(sid4)
                check(status == 200 and lines[-1]["type"] == "done",
                      "带文件会话能正常回答", str(status))
                joined = "\n".join(
                    m["content"] for m in seen2.get("messages") or []
                    if m.get("role") == "user"
                    and isinstance(m.get("content"), str))
                check("【附件 1：note.txt" in joined, "附件头进了提示词")
                check("Hello attachment" in joined, "附件正文进了提示词")

                status, err = srv.post_json("/api/live/new", {
                    "text": "x", "files": [{
                        "name": "evil.exe",
                        "data": base64.b64encode(b"MZ").decode("ascii")}]})
                check(status == 400 and err.get("code") == "live.file_bad_type",
                      "exe 被拒 → live.file_bad_type",
                      f"{status} {err.get('code')}")
            finally:
                run.MEDIA = old_media
                api.vision_status = old_vision
                run.live_media.MAX_REQUEST_BYTES = old_limit
                run.live_files.MAX_FILES_REQUEST_BYTES = old_file_limit

        finally:
            srv.close()
            api._source = old_source
            api._get_engine = old_get_engine
            api._cache.clear()
            api._library_cache = None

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
