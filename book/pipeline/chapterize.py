"""AI 分章 —— 把一场会话切成几章，每章起个标题、写一句导语。

替换掉 `api._naive_chapters` 那个临时方案（"每次真人开口就是新的一章"）。

两条硬约束
----------
① **边界只能落在段落上。** AI 返回的是"从第几段开始"，不是字符位置 ——
   字符位置在改字号、重排版之后毫无意义。这是"锚点用位置 ID 不用页码"
   那条铁律在 AI 这边的复刻。

② **只喂每段的头尾，不喂全文。** 每次调用自带约 2 万 token 的固定成本，
   再塞进一两万字的正文很不划算 —— 判断"话题在哪切换"看开头和结尾就够了。
   用户的话例外（通常很短，且转折点常常就在用户的话里），超过 2000 字才截断。

③ **只在消息开头切章。** 一条消息是一条不可分的渲染单元：在它中间切章
   会让「同一条消息的两半属于不同章」这种暧昧状态出现。所以提示词里
   每条消息只有第一段正文带 `*`，AI 只能从带 `*` 的行里挑章首。

缓存
----
结果存在 `library/chapters.json`，键是 session_id，另存一个内容指纹。
**指纹变了才重跑** —— 不然每次打开书都花一次钱。
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

from ..engine.base import Engine
from ..model import BLOCK_TEXT, SourceSession
from .. import manualimg, pricing, store
from .segment import human_turn_starts

#: 命令行和 /api/ai/rechapter 可能同时写 chapters.json。
SAVE_LOCK = threading.RLock()

#: 每段给 AI 看多少字（开头预览）
PREVIEW = 120
#: 长段落结尾再给多少字 —— 话题切换常常发生在段尾，只看开头会漏
TAIL = 40
#: 超过这个长度的段落才补结尾预览
LONG_MESSAGE = 240
#: 用户粘贴的超长文本最多全文给多少字（安全帽）
USER_FULL_LIMIT = 2000

#: 分章密度：大约每多少字一章
CHARS_PER_CHAPTER = 4500
MIN_CHAPTERS = 3
MAX_CHAPTERS = 20

#: 人民币换算（价目与真实花费的算法在 book/pricing.py）
CNY_PER_USD = pricing.CNY_PER_USD


def fingerprint(session: SourceSession) -> str:
    """内容指纹：会话正文变了就该重跑。"""
    h = hashlib.md5()
    for b in session.blocks:
        if b.kind == BLOCK_TEXT:
            # 补图注入的 data-occ / src 属于呈现层，不能算进正文指纹。
            h.update(manualimg.strip_injected(b.text).encode("utf-8"))
    return h.hexdigest()


def block_ids(session: SourceSession) -> list[str]:
    """每个块的稳定 ID —— 用来判断「缓存时的那段内容还是不是现在的前缀」。"""
    return [b.block_id for b in session.blocks]


def block_hashes(session: SourceSession) -> list[str]:
    """逐块指纹。

    只哈希影响「段」的字段（kind / role / tool_name / text）。
    工具结果变了不会改变段的位置，所以不参与 —— 参与反而会让缓存无谓作废。
    """
    out: list[str] = []
    for b in session.blocks:
        # 同 fingerprint：补图的显示属性不进指纹。
        payload = "\x00".join((b.kind, b.role, b.tool_name,
                               manualimg.strip_injected(b.text)))
        out.append(hashlib.md5(payload.encode("utf-8")).hexdigest())
    return out


def _message_id(block_id: str, fallback: int) -> str:
    """块 ID 所属的消息 id。

    ``"<消息uuid>:<块序号>"`` → 冒号前那一段。没有冒号时整个 ID 就是
    消息 id（这种块本身唯一）；空 ID 用下标兜底，**不能**把一批空 ID
    折叠成同一条消息，否则它们会被误判成"同一段的后半截"。

    拼装书里的带前缀块 ID（``<sid8>:<uuid>:<i>``）不要传进来 ——
    ``rebuild`` 只接收源会话的 ``as_reading_units``。
    """
    bid = str(block_id or "")
    if not bid:
        return f"__unit_{fallback}"
    return bid.split(":", 1)[0]


def valid_starts(units: list[dict]) -> list[int]:
    """允许作章首的单元下标。

    规则：**只在消息开头切章** —— 每条消息只有它的第一段正文可以当章首。
    消息前面的 thinking / 工具卡片不影响：第一段正文照样合法。
    """
    seen: set[str] = set()
    out: list[int] = []
    for i, u in enumerate(units):
        if u.get("placement") != "prose":
            continue
        if not (u.get("text") or "").strip():
            continue
        mid = _message_id(u.get("block_id", ""), i)
        if mid in seen:
            continue
        seen.add(mid)
        out.append(i)
    return out


def valid_start_count(session: SourceSession) -> int:
    """``valid_starts(as_reading_units(session))`` 的轻量版。

    CLI 估算不需要先构造整份 units —— 只数块即可。两条路径必须一致，
    测试里专门断言过这一点。
    """
    seen: set[str] = set()
    n = 0
    for i, b in enumerate(session.blocks):
        if b.kind != BLOCK_TEXT or not (b.text or "").strip():
            continue
        mid = _message_id(b.block_id, i)
        if mid in seen:
            continue
        seen.add(mid)
        n += 1
    return n


def _naive_tail(units: list[dict], start: int, start_no: int) -> list[dict]:
    """给「分章之后新增的内容」补上低配章节：每次真人开口算一章。

    ``start`` 是缓存时的单元数（新内容从这里开始），``start_no`` 是接着排的章号。
    这里同样遵守「不在消息中间切章」：只认合法章首里的真人发言。

    不用 ``valid_starts``：它只认带文字的正文段，**纯图消息永远开不了章**。
    ``human_turn_starts`` 同时接受文字段和图片块，且仍然「一条消息只切一次」。
    """
    allowed = set(human_turn_starts(units))
    out: list[dict] = []
    for i in range(max(0, start), len(units)):
        u = units[i]
        if i not in allowed:
            continue
        if u.get("role") != "human":
            continue
        text = " ".join((u.get("text") or "").split())
        out.append({
            "index": start_no + len(out),
            "title": text[:24] + ("…" if len(text) > 24 else ""),
            "start_index": i,
            "block_id": u.get("block_id", ""),
        })
    return out


def _snippet(u: dict, lang: str = "zh") -> str:
    """给 AI 看的一段正文 —— 用户全文、AI 看头尾。"""
    text = " ".join((u.get("text") or "").split())
    cut = " ……(truncated)…… " if lang == "en" else "……（已截断）……"
    tail = " …(tail)… " if lang == "en" else "…（末尾）…"
    if u.get("role") == "human":
        if len(text) <= USER_FULL_LIMIT:
            return text
        return text[:USER_FULL_LIMIT] + cut + text[-TAIL:]

    if len(text) <= PREVIEW:
        return text
    return text[:PREVIEW] + tail + text[-TAIL:]


def _lines(session: SourceSession, units: list[dict],
           lang: str = "zh") -> tuple[str, list[int], int]:
    """把正文段写成提示词行。

    返回 ``(prompt 行, 合法章首编号, 全部正文总字数)``。

    每行格式：``[编号*] 角色 · N字: 内容``。``*`` 表示这一行允许当章首 ——
    AI 不必自己推断"哪一行是消息开头"，标记直接摆在眼前。

    ``lang`` 只影响角色标签和单位；结构（编号、星号）两种语言一致。
    """
    en = lang == "en"
    allowed = set(valid_starts(units))
    out: list[str] = []
    valid: list[int] = []
    total = 0
    for i, u in enumerate(units):
        if u.get("placement") != "prose":
            continue
        raw = u.get("text") or ""
        if not raw.strip():
            continue
        total += len(raw)
        star = "*" if i in allowed else ""
        if i in allowed:
            valid.append(i)
        if en:
            who = "Reader" if u.get("role") == "human" else "AI"
            out.append(f"[{i}{star}] {who} · {len(raw)} chars: {_snippet(u, lang)}")
        else:
            who = "用户" if u.get("role") == "human" else "AI"
            out.append(f"[{i}{star}] {who} · {len(raw)}字: {_snippet(u, lang)}")
    return "\n".join(out), valid, total


def target_chapters(total_chars: int, valid_count: int) -> int:
    """按字数定目标章数，并夹在「合法章首数」以内。"""
    if valid_count < MIN_CHAPTERS:
        return 0
    n = round(total_chars / CHARS_PER_CHAPTER)
    return max(MIN_CHAPTERS, min(MAX_CHAPTERS, n, valid_count))


PROMPT = """下面是一场对话，按顺序列出了每一段。每段前面是它的编号，
编号后面带 * 的行是**允许的章首**。

请分成大约 {target} 章。正文共 {total} 字，按每章约 3000–6000 字；
至少 {min_chapters} 章、至多 {max_chapters} 章，且不能超过带 * 的行数（共 {valid_count} 行）。

规则：
- 每章的起点必须是**带 * 的编号之一**（消息中间不能切章 —— 带 * 的是每条消息的第一段正文）
- 只在话题真正切换处分章；同一话题内的连续问答不要拆开
- 标题不超过 12 个字，概括这一章在说什么，别用"关于……"这种空话
- 每章写一句导语，不超过 40 个字，说这一章解决了什么
- 另外给整场对话起一个书名：不超过 20 个字，说清这场对话在讲什么，别用"关于……"这种空话{taken_line}
- 只输出 JSON，不要任何解释

格式：
{{"title": "书名", "chapters": [{{"start": <编号>, "title": "标题", "intro": "导语"}}]}}

段落：
{lines}
"""

#: 英文界面的分章提示词。章名和导语是**直接显示在目录里的内容**，
#: 不是日志 —— 中文提示词会让英文书出现中文章名。
PROMPT_EN = """Below is a conversation, with each passage listed in order.
The number before each line is its index; lines marked with * are allowed chapter starts.

Split it into about {target} chapters. The text is {total} characters; aim for
3,000–6,000 characters per chapter; at least {min_chapters} and at most
{max_chapters} chapters, and no more than the {valid_count} starred lines.

Rules:
- Each chapter must start at one of the starred indices (you cannot split inside
  a message — starred lines are the first prose paragraph of each message).
- Only split where the topic really changes; keep consecutive Q&A on the same
  topic together.
- Titles: at most 60 characters, saying what the chapter covers; avoid empty
  phrasing such as "About ...".
- Add a one-sentence intro per chapter, at most 120 characters, saying what the
  chapter resolves.
- Also give the whole conversation a book title: at most 60 characters, saying
  what the conversation is about; avoid empty phrasing such as "About ..."{taken_line}
- Output JSON only, no explanation.
- **Write titles and intros in English.**

Format:
{{"title": "book title", "chapters": [{{"start": <index>, "title": "title", "intro": "intro"}}]}}

Passages:
{lines}
"""


def _prepare(session: SourceSession, units: list[dict],
             lang: str = "zh",
             existing_titles: list[str] | None = None) -> dict | None:
    """免费地把提示词拼好 —— 预估和真正调用走同一份文本。

    这样预估里的字数、目标章数、段落数跟实际发出去的一模一样，
    不会出现「预估按 A 算、调用按 B 算」的两套数字。
    ``existing_titles`` 是书架上**别的**书名：写进提示词让 AI 起名时
    自动避开（最多列 200 个，控制提示词长度）。
    """
    lines, valid, total = _lines(session, units, lang)
    if len(valid) < MIN_CHAPTERS:
        return None
    target = target_chapters(total, len(valid))
    template = PROMPT_EN if lang == "en" else PROMPT
    taken = [" ".join(str(x).split())[:60]
             for x in (existing_titles or []) if str(x).strip()][:200]
    if taken:
        taken_line = (
            ("; do not duplicate any of these existing book titles: "
             + ", ".join(taken)) if lang == "en"
            else ("；不要和这些已有书名重复：" + "、".join(taken)))
    else:
        taken_line = ""
    prompt = template.format(
        target=target, total=total, valid_count=len(valid),
        min_chapters=MIN_CHAPTERS, max_chapters=MAX_CHAPTERS, lines=lines,
        taken_line=taken_line,
    )
    return {"prompt": prompt, "valid": valid, "total": total, "target": target}


def prompt_chars(session: SourceSession, units: list[dict],
                 lang: str = "zh",
                 existing_titles: list[str] | None = None) -> int:
    """实际会发出去的提示词长度（字符）。"""
    prep = _prepare(session, units, lang, existing_titles)
    return len(prep["prompt"]) if prep else 0


def estimate_usd(session: SourceSession, units: list[dict],
                 root: Path | str = store.DEFAULT_LIBRARY,
                 lang: str = "zh",
                 existing_titles: list[str] | None = None) -> float:
    """调用前预估这一场要花多少钱（美元）。

    认得出模型（DeepSeek）时按 token 用量和官方价目算；认不出时退回
    保守的旧启发式。**空闲时段只会更便宜**，所以这里按高峰价估。
    """
    prep = _prepare(session, units, lang, existing_titles)
    if prep is None:
        return 0.0
    usd = pricing.estimate_cost(
        len(prep["prompt"]), prep["target"], pricing.configured_model(), root)
    if usd is None:
        return pricing.fallback_estimate(session.char_count)
    return usd


def build(engine: Engine, session: SourceSession, units: list[dict],
          lang: str = "zh",
          existing_titles: list[str] | None = None) -> dict:
    """让 AI 分章。返回 {chapters, title, cost, prompt_chars, target}。

    ``title`` 是 AI 给整场对话起的书名（空串表示模型没给）。
    ``lang="en"`` 时提示词、章名和导语都用英文 —— 目录是读者直接看到的
    内容，不能因为界面是英文就冒出中文章名。
    """
    prep = _prepare(session, units, lang, existing_titles)
    if prep is None:
        return {"chapters": [], "title": "", "cost": 0.0,
                "cost_known": True, "prompt_chars": 0, "target": 0}

    prompt = prep["prompt"]
    valid = prep["valid"]
    cost = 0.0
    if hasattr(engine, "ask_with_cost"):
        raw, cost = engine.ask_with_cost(prompt)
    else:
        raw = engine.ask(prompt)

    # 价目表认不出模型时，接口引擎给 cost_known=False。界面要据此显示
    # 「费用未知」，而不是把 0.0 当成免费。
    meta = getattr(engine, "last_meta", None) or {}
    cost_known = bool(meta.get("cost_known", True))

    from ..engine.base import extract_json
    data = extract_json(raw)
    if not isinstance(data, dict):
        # 模型可能直接吐了一个数组/字符串。保留已经产生的花费。
        return {"chapters": [], "title": "", "cost": cost,
                "cost_known": cost_known,
                "prompt_chars": len(prompt), "target": prep["target"]}
    book_title = " ".join(str(data.get("title") or "").split())[:60]
    got = data.get("chapters") or []
    if not isinstance(got, list):       # {"chapters": "..."} 这类形状也当空处理
        got = []

    valid_set = set(valid)
    chapters: list[dict] = []
    for c in got:
        if not isinstance(c, dict):
            continue
        raw_start = c.get("start")
        if isinstance(raw_start, bool):     # True 会被 int() 当成 1
            continue
        try:
            # 模型有时会把星号一起抄下来：`"3*"` / `3*`
            start = int(str(raw_start).strip().rstrip("*"))
        except (TypeError, ValueError):
            continue
        if start not in valid_set:          # 边界必须落在合法章首上
            continue
        chapters.append({
            "start_index": start,
            # 模型偶尔把标题写成数字 —— str() 兜一下，别让 .strip() 抛异常
            "title": str(c.get("title") or "").strip()[:24],
            "intro": str(c.get("intro") or "").strip()[:80],
        })

    if not chapters:
        return {"chapters": [], "title": book_title, "cost": cost,
                "cost_known": cost_known,
                "prompt_chars": len(prompt), "target": prep["target"]}

    chapters.sort(key=lambda c: c["start_index"])
    # 第一章必须从第一段正文开始，否则前面那段就"无主"了
    if chapters[0]["start_index"] != valid[0]:
        chapters.insert(0, {"start_index": valid[0], "title": "开头", "intro": ""})

    # 去掉重复起点
    seen: set[int] = set()
    chapters = [c for c in chapters if not (c["start_index"] in seen or seen.add(c["start_index"]))]

    # 模型有时会超额给章，硬性封顶
    chapters = chapters[:MAX_CHAPTERS]

    # 补齐 index / block_id，跟 api 那边的形状对齐
    for n, c in enumerate(chapters):
        c["index"] = n
        u = units[c["start_index"]]
        c["block_id"] = u["block_id"]

    return {"chapters": chapters, "title": book_title, "cost": cost,
            "cost_known": cost_known,
            "prompt_chars": len(prompt), "target": prep["target"]}


# ── 缓存 ──────────────────────────────────────────────────────────


def _path(root: Path | str = store.DEFAULT_LIBRARY) -> Path:
    return Path(root) / "chapters.json"


#: 读缓存：path -> ((mtime_ns, size), data)。冷启动书架要为每本书查一次
#: `cached_for` → `load`，每次重读 600KB JSON 总共 0.5 秒；文件没变就复用。
_LOAD_CACHE: dict[str, tuple[tuple[int, int], dict]] = {}


def load(root: Path | str = store.DEFAULT_LIBRARY) -> dict:
    p = _path(root)
    try:
        st = p.stat()
    except OSError:
        _LOAD_CACHE.pop(str(p), None)
        return {}
    key = (st.st_mtime_ns, st.st_size)
    hit = _LOAD_CACHE.get(str(p))
    if hit is not None and hit[0] == key:
        return hit[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    _LOAD_CACHE[str(p)] = (key, data)
    return data


def save(cache: dict, root: Path | str = store.DEFAULT_LIBRARY) -> None:
    with SAVE_LOCK:
        store.ensure_library(root)
        p = _path(root)
        store.backup_file(p)          # 分章也要花钱，覆盖前留旧版本
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)


def cached_for(session_id: str, session: SourceSession,
               units: list[dict] | None = None,
               root: Path | str = store.DEFAULT_LIBRARY):
    """有可用缓存就返回它，否则返回 None。

    分章是**某一刻的快照**，而会话会继续变长。所以这里不是要求「整场完全一致」
    （那样续聊一句就全盘作废），而是要求**缓存时的内容仍是现在的前缀**：

    - 缓存里存了当时的 ``block_ids`` / ``block_hashes`` / ``unit_count``
    - 现在只要这些块还在开头、内容没变，旧章节就继续有效
    - 新追加的内容用低配分章（每次真人开口一章）挂在后面

    最后一个缓存块允许变化 —— 它可能在分章时还没写完（流式输出）。
    """
    entry = load(root).get(session_id)
    if not entry:
        return None

    saved_ids = entry.get("block_ids")
    if saved_ids is not None:
        cur_ids = block_ids(session)
        n = len(saved_ids)
        # 除了最后一块，前面每一块都必须原样还在
        k = max(0, n - 1)
        if len(cur_ids) < k or cur_ids[:k] != saved_ids[:k]:
            return None

        saved_h = entry.get("block_hashes") or []
        if saved_h:
            cur_h = block_hashes(session)
            if len(cur_h) < k or cur_h[:k] != saved_h[:k]:
                return None

        chapters = entry.get("chapters") or []
        if units is None:
            return chapters

        used = entry.get("unit_count")
        if not isinstance(used, int):
            used = n
        used = max(0, min(used, len(units)))
        return chapters + _naive_tail(units, used, len(chapters))

    # 老格式缓存（只有整场 hash）：仍然要求完全一致
    if entry.get("hash") != fingerprint(session):
        return None
    return entry.get("chapters")


# ── 共享入口（CLI / HTTP 都用这一套） ─────────────────────────────


def cache_entry(session: SourceSession, units: list[dict],
                chapters: list[dict]) -> dict:
    """组装 chapters.json 里的单场条目（新格式）。"""
    return {
        "hash": fingerprint(session),
        "block_ids": block_ids(session),
        "block_hashes": block_hashes(session),
        "unit_count": len(units),
        "chapters": chapters,
    }


def rebuild(engine: Engine, session: SourceSession, units: list[dict],
            root: Path | str = store.DEFAULT_LIBRARY,
            lang: str = "zh",
            existing_titles: list[str] | None = None) -> dict:
    """重新分章并写缓存 —— CLI 和 HTTP 的唯一入口。

    AI 调用刻意放在锁外（最长 180 秒，不能占着锁）。写回时在锁内
    **重新 load**：如果两个线程各拿一份旧缓存、各改一处再写回，
    后写的会抹掉先写的更新（2026-10-17 标注事故就是同一个模式）。
    """
    result = build(engine, session, units, lang=lang,
                   existing_titles=existing_titles)

    # 记一条真实用量样本：下一次预估就不用再猜「1 个字 ≈ 多少 token」。
    # 放在写缓存之前 —— 哪怕解析失败、章节没写成，这次钱也已经花了。
    meta = getattr(engine, "last_meta", None) or {}
    usage = meta.get("usage") or {}
    if usage and result.get("cost"):
        input_tokens, output_tokens = pricing.usage_tokens(usage)
        pricing.record_sample({
            "ts": pricing.now_iso(),
            "session_id": session.session_id,
            "model": meta.get("model") or pricing.configured_model(),
            "prompt_chars": result.get("prompt_chars", 0),
            "target": result.get("target", 0),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "usd": result["cost"],
            "reported_usd": meta.get("reported_usd", 0.0),
        }, root)

    if not result["chapters"]:
        return result

    entry = cache_entry(session, units, result["chapters"])
    with SAVE_LOCK:
        cache = dict(load(root))           # 锁内重新读，避免丢更新；复制一份，别改缓存里的原字典
        cache[session.session_id] = entry  # 只改本会话，保留别人的条目
        save(cache, root)                  # RLock 可重入；内部备份 + 原子写
    return result


def backup_targets(root: Path | str = store.DEFAULT_LIBRARY) -> None:
    """AI 重新分章前，把可能受影响的四个文件各留一份备份。

    分章结果会改变「哪些书包含哪些章」的视图，但**用户数据一个字都不改**。
    备份是保险，不是迁移。
    """
    for name in ("shelf.json", "overrides.json", "chapters.json", "annotations.json"):
        p = Path(root) / name
        if p.exists():
            store.backup_file(p)
