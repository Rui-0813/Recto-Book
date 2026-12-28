"""给内置教程拍界面截图 —— 无头 Edge，不碰真实书库、不出现私人数据。

为什么要一个专门的工具
----------------------
教程里的图必须是**当前版本**的界面。手动截图过两周就过期，而且会把
用户自己的书名、路径、API Key 拍进去。这里用一套纯虚构的示例会话
（``D:\\demo\\...``）搭出书架和阅读界面，每次都能重拍。

交互（翻页、右键菜单、点卡片、搜索、设置）靠一个同源的 ``__shot.html``
外壳页驱动 iframe 里的真实界面 —— 不修改产品代码。

    D:\\Myapps\\Python.3.14.6\\python.exe tools\\tutorial_shots.py
    # 只重拍某几张：
    D:\\Myapps\\Python.3.14.6\\python.exe tools\\tutorial_shots.py 01-shelf 05-pager
"""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

import run  # noqa: E402
from book import api  # noqa: E402
from book import license as license_mod  # noqa: E402
from book.sources.builtin import BuiltinSource  # noqa: E402
from book.sources.claude_code import ClaudeCodeSource  # noqa: E402
from book.sources.imported import ImportedSource  # noqa: E402
from book.sources.live import LiveSource  # noqa: E402
from book.sources.registry import SourceRegistry  # noqa: E402

EDGE_CANDIDATES = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)

OUT = ROOT / "web" / "tutorial"

#: 截图时假装的授权状态。**必须替换真实状态**：以前没替换，
#: 07-settings 里拍进了作者的真实邮箱和授权编号，商店包里也带着。
#: 这里用「试用还剩 4 天」，正好演示第 9 章要讲的样子。
DEMO_STATUS = {
    "active": False,
    "reason": "missing",
    "path": "",
    "purchase_url": license_mod.PURCHASE_URL,
    "trial_path": "",
    "trial": {
        "state": "active",
        "started": True,
        "started_at": "2026-10-22T09:00:00+08:00",
        "expires_at": "2026-10-29T09:00:00+08:00",
        "expires_date": "2026-10-29",
        "days_total": 7,
        "days_left": 4,
    },
    "ai_allowed": True,
}

#: 截图名 → (页面路径参数, 动作)。页面路径里的 ``{book}`` 会被替换成教程书 id。
SHOTS = {
    "01-shelf": ("/", ""),
    "03-import": ("/", "toolbar"),
    "03-preview": ("/", "import-preview"),
    "02-reading": ("/?book={book}", ""),
    "02-file-card": ("/?book={book}", "card"),
    "02-image-demo": ("/?book={book}", "image"),
    "03-menu": ("/", "menu"),
    "05-search": ("/?book={book}", "search"),
    "06-pager": ("/?book={book}", "page"),
    "07-settings": ("/?book={book}", "settings"),
    "09-license": ("/?book={book}", "license"),
    "04-annlist": ("/?book={book}", "catalog"),
    "04-highlight": ("/?book={book}", "highlight"),
    "04-ask-ai": ("/?book={book}", "ask-ai"),
    "08-rechapter": ("/", "rechapter"),
    "08-rechapter-confirm": ("/", "rechapter-confirm"),
    "08-live-chat": ("/", "live-chat"),
    "05-card": ("/?book={book}", "card5"),
    "11-import-image": ("/", "import-image"),
    "11-import-quiz": ("/", "import-quiz"),
    #: ⚠ 03-bookmark **故意不在这里**：那张图是用户手绘的
    #: 「按住拖到书签栏」红箭头版，工具只能拍出平铺的弹窗。
    #: 2026-10-26 重拍时不小心覆盖过一次，已从 git 恢复。
    #: 要改它只能手工标注，别加回自动列表。
}

#: 英文教程用的截图名与中文版不同（章节号跟着 tutorial.en.json 走）。
SHOTS_EN = {
    "01-shelf": ("/", ""),
    "03-import": ("/", "toolbar"),
    "03-preview": ("/", "import-preview"),
    "02-reading": ("/?book={book}", ""),
    "05-search": ("/?book={book}", "search"),
    "06-pager": ("/?book={book}", "page"),
    "07-settings": ("/?book={book}", "settings"),
    "09-license": ("/?book={book}", "license"),
    "04-annlist": ("/?book={book}", "catalog"),
    "04-highlight": ("/?book={book}", "highlight"),
    "04-ask-ai": ("/?book={book}", "ask-ai"),
    "08-rechapter": ("/", "rechapter"),
    "08-rechapter-confirm": ("/", "rechapter-confirm"),
    "08-live-chat": ("/", "live-chat"),
    "05-card": ("/?book={book}", "card5"),
    "11-import-image": ("/", "import-image"),
    "11-import-quiz": ("/", "import-quiz"),
    #: 同中文版：03-bookmark 是手绘标注图，不进自动重拍列表。
}

#: 外壳页。iframe 里的界面照常启动，脚本只替用户点几下。
HARNESS = """<!doctype html><meta charset="utf-8">
<style>html,body{margin:0;height:100%;overflow:hidden;background:#f4f2ee}
iframe{display:block;width:100%;height:100%;border:0}</style>
<iframe id="f"></iframe>
<script>
const p = new URLSearchParams(location.search);

// 在 iframe 里画一个红框，套住选区（如果选了）和额外元素 extra。
function drawBox(d, w, extra) {
  let l = Infinity, t = Infinity, r = -Infinity, b = -Infinity;
  const add = (q) => {
    if (!q || (!q.width && !q.height)) return;
    l = Math.min(l, q.left); t = Math.min(t, q.top);
    r = Math.max(r, q.right); b = Math.max(b, q.bottom);
  };
  const sel = w.getSelection();
  if (sel && sel.rangeCount) {
    for (const q of sel.getRangeAt(0).getClientRects()) add(q);
  }
  if (extra) add(extra.getBoundingClientRect());
  if (!isFinite(l)) return;
  const div = d.createElement('div');
  div.style.cssText = 'position:fixed;pointer-events:none;z-index:9999;' +
    'border:3px solid #e5484d;border-radius:6px;' +
    'left:' + (l - 8) + 'px;top:' + (t - 8) + 'px;' +
    'width:' + (r - l + 16) + 'px;height:' + (b - t + 16) + 'px;';
  d.body.appendChild(div);
}
// 语言必须在 iframe 加载**之前**写进去：i18n.js 在模块顶层读 localStorage，
// 晚一步就会拍出中文界面。同源页面共享 localStorage。
const L = p.get('lang');
if (L) localStorage.setItem('acb.lang', L);
const f = document.getElementById('f');
f.src = p.get('u') || '/';
f.addEventListener('load', () => {
  const d = f.contentDocument, w = f.contentWindow;
  let n = 0;
  const tick = setInterval(() => {
    const ready = d.querySelector('.shelf__group, .chapter-start');
    if (!ready && n++ < 120) return;
    clearInterval(tick);
    const act = p.get('a') || '';
    if (act === 'page') {
      const b = d.querySelector('#mode-toggle');
      if (b) b.click();
    } else if (act === 'card') {
      const c = d.querySelector('.chip');
      if (c) { c.scrollIntoView({block: 'center'}); c.click(); }
    } else if (act === 'card5') {
      // 第 5 章的「命令输出卡」：全书最后一张卡片。
      const list = [...d.querySelectorAll('.chip')];
      const c = list[list.length - 1];
      if (c) { c.scrollIntoView({block: 'center'}); c.click(); }
    } else if (act === 'search') {
      const s = d.querySelector('#search');
      if (s) {
        s.value = p.get('q') || 'rail';
        s.dispatchEvent(new Event('input', {bubbles: true}));
      }
    } else if (act === 'menu') {
      const b = d.querySelector('.shelf__book:not([data-builtin="1"]):not([data-live="1"])');
      if (b) {
        const r = b.getBoundingClientRect();
        b.dispatchEvent(new w.MouseEvent('contextmenu', {
          bubbles: true, clientX: r.left + r.width / 2, clientY: r.top + 18,
        }));
      }
    } else if (act === 'settings') {
      const b = d.querySelector('#settings-btn');
      if (b) b.click();
    } else if (act === 'license') {
      // 授权区在设置面板中间；先打开设置，等面板长出来再滚过去。
      const b = d.querySelector('#settings-btn');
      if (b) b.click();
      setTimeout(() => {
        const box = d.querySelector('.settings__license');
        if (box) box.scrollIntoView({block: 'center'});
      }, 1200);
    } else if (act === 'import-preview') {
      // 造一个 Claude 格式的小导出（两段虚构对话），走真实的预览接口。
      const zh = (p.get('lang') || 'zh') !== 'en';
      const detail = zh ? [
        {uuid: 'demo-1', name: '为什么要做成一本书', chat_messages: [
          {sender: 'human', text: '为什么不能直接看聊天记录？'},
          {sender: 'assistant', text: '因为聊天记录是滚动的时间线，而书有目录、章节和标注。'},
          {sender: 'human', text: '那原来那段对话会被改掉吗？'},
          {sender: 'assistant', text: '不会。导入只是复制一份，原文一个字都不动。'},
        ]},
        {uuid: 'demo-2', name: '书架分组的想法', chat_messages: [
          {sender: 'human', text: '书架要不要按项目分组？'},
          {sender: 'assistant', text: '可以，而且分组只是视图，挪动一本书不会碰到内容。'},
        ]},
      ] : [
        {uuid: 'demo-1', name: 'Why turn a chat into a book', chat_messages: [
          {sender: 'human', text: 'Why not just read the chat log?'},
          {sender: 'assistant', text: 'Because a chat log is a scrolled timeline; a book has chapters, contents and notes.'},
          {sender: 'human', text: 'Does importing change the original conversation?'},
          {sender: 'assistant', text: 'No. It copies the file; the original is never touched.'},
        ]},
        {uuid: 'demo-2', name: 'Grouping the shelf', chat_messages: [
          {sender: 'human', text: 'Should the shelf be grouped by project?'},
          {sender: 'assistant', text: 'Yes, and grouping is only a view: moving a book never touches its content.'},
        ]},
      ];
      const file = new File([JSON.stringify(detail)], 'conversations.json',
                            {type: 'application/json'});
      const dt = new DataTransfer();
      dt.items.add(file);
      const input = d.querySelector('#import-file');
      if (input) {
        input.files = dt.files;
        input.dispatchEvent(new Event('change', {bubbles: true}));
      }
    } else if (act === 'catalog') {
      // 批注清单是全屏覆盖页；点一下就够，截图会等它渲染完。
      const b = d.querySelector('#ann-catalog');
      if (b) b.click();
    } else if (act === 'highlight' || act === 'ask-ai') {
      // 选中第 4 章里「想写批注」那一段，触发滑动工具条。
      // **全部用 50ms 轮询**，不用长 setTimeout：无头 Edge 的虚拟时间
      // 不保证跑 1500ms 以上的定时器，长等待会让截图拍在动作之前。
      const nodes = [...d.querySelectorAll('#paper p, #paper .md-p, #paper li')];
      const el = nodes.find((n) => n.textContent.includes('想写批注')) ||
                 nodes.find((n) => n.textContent.includes('To write a note'));
      if (!el) return;
      el.scrollIntoView({block: 'center'});
      const r = d.createRange();
      r.selectNodeContents(el);
      const sel = w.getSelection();
      sel.removeAllRanges(); sel.addRange(r);
      el.dispatchEvent(new w.MouseEvent('mouseup', {bubbles: true}));

      let n = 0;
      const waitBar = () => {
        const bar = d.querySelector('.markbar');
        if (!bar && n++ < 60) { setTimeout(waitBar, 50); return; }
        if (!bar) return;
        if (act === 'highlight') { drawBox(d, w, bar); return; }
        const ask = bar.querySelector('.markbar__ask');
        if (!ask) return;
        // 真实点击会先有 mousedown，按钮的 mousedown 监听会 preventDefault，
        // 保住选区。程序化 .click() 没有这一步，选区会被收起来。
        ask.dispatchEvent(new w.MouseEvent('mousedown',
          {bubbles: true, cancelable: true}));
        ask.click();
        let m = 0;
        const waitDrawer = () => {
          const ta = d.querySelector('.drawer__input');
          const send = d.querySelector('.drawer__send');
          if ((!ta || !send) && m++ < 60) { setTimeout(waitDrawer, 50); return; }
          if (!ta || !send) return;
          ta.value = (p.get('lang') === 'en')
            ? 'What does this passage mean?'
            : '这段话在说什么？';
          ta.dispatchEvent(new Event('input', {bubbles: true}));
          send.click();
        };
        waitDrawer();
      };
      waitBar();
    } else if (act === 'rechapter' || act === 'rechapter-confirm') {
      const b = d.querySelector('.shelf__book:not([data-builtin="1"]):not([data-live="1"])');
      if (!b) return;
      b.click();
      let n = 0, settle = 0;
      const waitBtn = () => {
        const btn = d.querySelector('#ai-rechapter');
        // 按钮是静态 DOM，书打开前就存在；要等正文真的渲染出来、
        // 按钮不再被 [hidden] 包着，payload 才拿到，点它才有反应。
        const ready = btn && !btn.disabled && !btn.closest('[hidden]') &&
                      d.querySelector('#paper .chapter-start');
        if (!ready && n++ < 100) { setTimeout(waitBtn, 50); return; }
        if (!ready) return;
        if (settle++ < 10) { setTimeout(waitBtn, 50); return; }
        btn.scrollIntoView({block: 'center'});
        if (act === 'rechapter') drawBox(d, w, btn);
        else btn.click();
      };
      waitBtn();
    } else if (act === 'live-chat') {
      const b = d.querySelector('.shelf__book[data-live="1"]');
      if (!b) return;
      b.click();
      let n = 0;
      const waitLive = () => {
        const c = d.querySelector('#composer');
        const ch = d.querySelector('#paper .chapter-start');
        if ((!c || c.hidden || !ch) && n++ < 80) { setTimeout(waitLive, 50); return; }
        if (!c || c.hidden || !ch) return;
        const paper = d.querySelector('#paper');
        if (paper) paper.scrollTop = paper.scrollHeight;
      };
      waitLive();
    } else if (act === 'import-image' || act === 'import-quiz') {
      // 打开临时造出来的「导入的对话」示例书，再分别拍图片提示和练习卡。
      const zh = (p.get('lang') || 'zh') !== 'en';
      const title = zh ? '学习顺序建议（示例）' : 'Learning order (demo)';
      const book = [...d.querySelectorAll('.shelf__book')]
        .find((x) => (x.textContent || '').includes(title));
      if (!book) return;
      book.click();
      let n = 0;
      const probe = act === 'import-image'
        ? '.w-image--fillable' : '.w-radio-group';
      const wait = () => {
        const hit = d.querySelector(probe);
        const ready = hit && d.querySelector('#paper .chapter-start');
        if (!ready && n++ < 160) { setTimeout(wait, 50); return; }
        if (!ready) return;
        if (act === 'import-image') {
          const ring = hit.closest('.w-image-wrap') || hit;
          ring.scrollIntoView({block: 'center'});
          drawBox(d, w, ring);
          return;
        }
        hit.scrollIntoView({block: 'center'});
        const radio = hit.querySelector('input[type="radio"]');
        if (radio) radio.click();
        const card = hit.closest('.w-box') || hit.closest('.md-widget')
          || hit.parentElement;
        const btn = card.querySelector('.w-btn');
        if (btn) btn.click();
        let m = 0;
        const waitResult = () => {
          const ok = card.textContent.includes(zh ? '答案：' : 'Answer:');
          if (!ok && m++ < 60) { setTimeout(waitResult, 50); return; }
          // 让 {#if} 把解析行插进来、布局稳定之后再画红框。
          setTimeout(() => {
            card.scrollIntoView({block: 'center'});
            setTimeout(() => drawBox(d, w, card), 120);
          }, 120);
        };
        waitResult();
      };
      wait();
    } else if (act === 'toolbar') {
      // 书架工具栏外面画一个红框（只画在截图页里，不改产品）。
      const t = d.querySelector('#shelf-tools');
      if (t) {
        const r = t.getBoundingClientRect();
        const box = d.createElement('div');
        box.style.cssText =
          'position:fixed;pointer-events:none;z-index:9999;' +
          'border:3px solid #e5484d;border-radius:8px;' +
          'left:' + (r.left - 7) + 'px;top:' + (r.top - 7) + 'px;' +
          'width:' + (r.width + 14) + 'px;height:' + (r.height + 14) + 'px;';
        d.body.appendChild(box);
      }
    } else if (act === 'bookmark') {
      // 弹窗要等一次 /api/app/status 的 fetch；动作点完就返回，
      // 截图是在虚拟时间跑完之后才拍的，所以它会等到弹窗出现。
      const b = d.querySelector('#bookmark-btn');
      if (b) b.click();
    } else if (act === 'image') {
      const fig = d.querySelector('.fig');
      if (fig) fig.scrollIntoView({block: 'center'});
    }
  }, 50);
});
</script>
"""


class _DemoEngine:
    """截图用的假引擎：返回一句固定回答，不联网、不花钱。"""

    model = "demo"
    last_meta = {"cost_known": True}

    def __init__(self, answer: str) -> None:
        self.answer = answer

    def ask(self, prompt: str) -> str:
        return self.answer

    def ask_with_cost(self, prompt: str) -> tuple[str, float]:
        return self.answer, 0.0023


def find_edge() -> Path:
    for p in EDGE_CANDIDATES:
        if p.is_file():
            return p
    raise SystemExit("找不到 Edge")


def _rec(role: str, text: str, cwd: str, ts: str, human: bool = False) -> dict:
    rtype = "assistant" if role == "assistant" else "user"
    if rtype == "assistant":
        content = [{"type": "text", "text": text}]
    else:
        content = text
    rec = {"type": rtype, "uuid": str(uuid.uuid4()), "timestamp": ts,
           "cwd": cwd, "message": {"content": content}}
    if human:
        rec["origin"] = {"kind": "human"}
    return rec


def _demo_turns_en() -> list[tuple]:
    """英文截图用的虚构书架。内容和中文版一一对应，只是换了语言。"""
    return [
        ("ai-chat-book", "Four layers behind a conversation book",
         "2026-10-18T09:10:00Z", [
            ("human", "Why not just treat chat logs as books?", True),
            ("assistant", "Because storage boundaries are not content boundaries. "
                          "One session often spans several topics, and one book can "
                          "be stitched from several sessions. Content, structure, "
                          "annotations and presentation have to stay apart.", False),
            ("human", "Does restructuring break my highlights?", True),
            ("assistant", "No. Highlights are anchored to stable content-block IDs, "
                          "not to page numbers or chapters. Re-chaptering only "
                          "changes the view.", False),
        ]),
        ("ai-chat-book", "Three iterations of the shelf", "2026-10-17T14:20:00Z", [
            ("human", "How were books grouped at first?", True),
            ("assistant", "By working directory. Zero cost, but the folder name "
                          "means nothing to a reader.", False),
            ("human", "And later?", True),
            ("assistant", "Later the AI arranged them once, merging sessions on the "
                          "same topic into one book. Then chapters could be moved "
                          "between books by hand.", False),
        ]),
        ("packaging", "Windows installer notes", "2026-10-16T20:05:00Z", [
            ("human", "How do PyInstaller and Inno Setup split the work?", True),
            ("assistant", "PyInstaller bundles the Python program and its resources "
                          "into one directory; Inno Setup wraps that directory into "
                          "an installer with shortcuts and registry entries.", False),
        ]),
        ("packaging", "Testing the UI with headless Edge", "2026-10-15T11:30:00Z", [
            ("human", "Why not use Selenium?", True),
            ("assistant", "The project only needs to open a page, wait for render "
                          "and dump the DOM. Edge's --dump-dom is enough, and it "
                          "saves a dependency.", False),
        ]),
    ]


def demo_library(root: Path, lang: str = "zh") -> None:
    """写几场虚构的 Claude Code 会话，让书架看起来像正常使用中的样子。

    英文截图必须配英文书架 —— 否则图里全是中文书名，英文教程的图文对不上。
    """
    demos = _demo_turns_en() if lang == "en" else [
        ("ai-chat-book", "把对话整理成书的四层结构", "2026-10-18T09:10:00Z", [
            ("human", "为什么不直接把聊天记录当书？", True),
            ("assistant", "因为存储边界不等于内容边界。一场会话常常横跨好几个主题，"
                          "而一本书可能由好几场会话拼成。所以内容层、结构层、"
                          "标注层、呈现层必须分开。", False),
            ("human", "那结构调整会破坏标注吗？", True),
            ("assistant", "不会。标注锚在内容块的稳定 ID 上，不锚在页码或章节上。"
                          "重新分章只改视图，不动内容。", False),
        ]),
        ("ai-chat-book", "书架布局的三次演进", "2026-10-17T14:20:00Z", [
            ("human", "最初的书架是怎么分组的？", True),
            ("assistant", "按工作目录临时分组。零成本，但目录名对读者没有意义。", False),
            ("human", "后来呢？", True),
            ("assistant", "后来让 AI 归置一次，把同主题的会话并成一本。"
                          "再后来允许手动把章节移到另一本书里。", False),
        ]),
        ("packaging", "Windows 安装包打包笔记", "2026-10-16T20:05:00Z", [
            ("human", "PyInstaller 和 Inno Setup 的分工？", True),
            ("assistant", "PyInstaller 负责把 Python 程序和资源打成一个目录，"
                          "Inno Setup 负责把那个目录包成安装程序、写注册表和快捷方式。", False),
        ]),
        ("packaging", "用无头 Edge 做前端自测", "2026-10-15T11:30:00Z", [
            ("human", "为什么不用 Selenium？", True),
            ("assistant", "这个项目只需要「打开页面、等渲染、导出 DOM」，"
                          "Edge 自带的 --dump-dom 就够了，少一个依赖。", False),
        ]),
    ]

    for proj, title, ts, turns in demos:
        sid = str(uuid.uuid4())
        folder = root / proj
        folder.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"type": "ai-title", "aiTitle": title},
                            ensure_ascii=False)]
        for i, (role, text, human) in enumerate(turns):
            lines.append(json.dumps(
                _rec(role, text, f"D:\\demo\\{proj}",
                     ts.replace(":00Z", f":{i:02d}Z"), human),
                ensure_ascii=False))
        (folder / f"{sid}.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")


def demo_imported(root: Path, lang: str = "zh") -> None:
    """造一本虚构的 ChatGPT 导入书：带 AsyncImage 占位和 GenUI 练习。"""
    root.mkdir(parents=True, exist_ok=True)
    sid = "d" * 32
    mid = "m" + "d" * 12
    human_id = "m" + "h" * 12

    if lang == "en":
        title = "Learning order (demo)"
        human = "I have three textbooks. Where should I start?"
        image_q = "Zhou Zhihua Machine Learning watermelon book cover"
        quiz = """{@body const [answers,setAnswers]=DIL.useState(["",""])}
{@body const [show,setShow]=DIL.useState(false)}
<box border radius="lg" padding={3} gap={3}>
  <badge color="info">Quick check</badge>
  <title size="xl">Which comes first?</title>
  <text size="sm" color="secondary">Pick the order you think is correct.</text>
  <radio-group direction="col" value={answers[0]} onChange={v=>{setAnswers(old=>old.map((x,j)=>j===0?v:x));setShow(false)}}>
    <radio value="0">Machine learning, then deep learning</radio>
    <radio value="1">Large models first, basics later</radio>
  </radio-group>
  <button block onClick={()=>setShow(true)}>Submit and see the answer</button>
  {#if show}
    <text color={answers[0]==="0"?"success":"danger"} weight="semibold">Answer: machine learning, then deep learning.</text>
    <text size="sm">Later topics build on earlier ones; reversing the order keeps you stuck.</text>
  {/if}
</box>"""
        lead = "Let's start from the textbooks you uploaded."
        tail = ("First build the overall order, then go chapter by chapter. "
                "Here is one question you can try now:")
    else:
        title = "学习顺序建议（示例）"
        human = "我有三本教材，应该先学哪一本？"
        image_q = "周志华 机器学习 西瓜书 封面"
        quiz = """{@body const [answers,setAnswers]=DIL.useState(["",""])}
{@body const [show,setShow]=DIL.useState(false)}
<box border radius="lg" padding={3} gap={3}>
  <badge color="info">课堂检测</badge>
  <title size="xl">先学哪一块？</title>
  <text size="sm" color="secondary">选出你认为正确的顺序。</text>
  <radio-group direction="col" value={answers[0]} onChange={v=>{setAnswers(old=>old.map((x,j)=>j===0?v:x));setShow(false)}}>
    <radio value="0">先学机器学习，再学深度学习</radio>
    <radio value="1">先学大模型，再补基础</radio>
  </radio-group>
  <button block onClick={()=>setShow(true)}>提交并查看解析</button>
  {#if show}
    <text color={answers[0]==="0"?"success":"danger"} weight="semibold">答案：先学机器学习，再学深度学习。</text>
    <text size="sm">后面的知识建立在前面之上，顺序反了会一直卡住。</text>
  {/if}
</box>"""
        lead = "我从你上传的教材开始安排："
        tail = "先建立整体顺序，再逐章推进。下面这道题可以现在做："

    assistant = (
        lead + "\n\n"
        "<box gap={2}>\n"
        f'  <AsyncImage query="{image_q}" aspectRatio="3:4" maxWidth="160px"/>\n'
        "</box>\n\n"
        + tail + "\n\n" + quiz
    )

    meta = {
        "type": "meta", "version": 1, "sid": sid,
        "source": "chatgpt", "format": "chatgpt", "title": title,
        "file": "demo-chatgpt.zip", "imported_at": "2026-11-04T09:00:00Z",
        "bytes": len((human + assistant).encode("utf-8")),
        "conversations": [{
            "index": 0, "title": title, "source_id": "demo-conv-1",
            "first_block_id": f"{human_id}:0",
        }],
        "message_count": 2, "chars": len(human) + len(assistant),
    }
    rows = [
        meta,
        {"role": "human", "text": human, "ts": "2026-11-01T07:16:54Z",
         "id": human_id},
        {"role": "assistant", "text": assistant, "ts": "2026-11-01T07:16:58Z",
         "id": mid},
    ]
    (root / f"{sid}.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8")


def shoot(edge: Path, base: str, book_id: str, name: str,
          path: str, action: str, out_dir: Path, lang: str = "zh",
          query: str = "") -> Path:
    url = base + "/__shot.html?u=" + path.format(book=book_id)
    url += "&lang=" + lang
    if action:
        url += "&a=" + action
    if query:
        url += "&q=" + urllib.parse.quote(query)
    out = out_dir / f"{name}.png"
    with tempfile.TemporaryDirectory(prefix="edge-shot-") as profile:
        proc = subprocess.run(
            [str(edge), "--headless=new", "--disable-gpu",
             "--no-first-run", "--no-default-browser-check",
             "--hide-scrollbars", "--force-device-scale-factor=2",
             "--window-size=1600,1000",
             f"--user-data-dir={profile}",
             "--virtual-time-budget=20000",
             f"--screenshot={out}", url],
            capture_output=True, timeout=120)
    if proc.returncode != 0 or not out.is_file():
        raise SystemExit(f"截图失败 {name}: {proc.stderr.decode('utf-8', 'replace')[-800:]}")
    print(f"  {out.name}  {out.stat().st_size // 1024} KB")
    return out


def parse_args(argv: list[str]) -> tuple[str, list[str]]:
    """``--lang en`` + 可选的截图名。默认 zh，和以前完全一样。"""
    lang = "zh"
    rest: list[str] = []
    i = 1
    while i < len(argv):
        if argv[i] == "--lang" and i + 1 < len(argv):
            lang = argv[i + 1] if argv[i + 1] in ("zh", "en") else "zh"
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    return lang, rest


def main(argv: list[str]) -> int:
    lang, rest = parse_args(argv)
    shots = SHOTS_EN if lang == "en" else SHOTS
    wanted = [a for a in rest if a in shots] or list(shots)
    out_dir = OUT / "en" if lang == "en" else OUT
    out_dir.mkdir(parents=True, exist_ok=True)
    query = "rail" if lang == "en" else "页边栏"

    old_source = api._source
    old_ov, old_arr = api.overrides.load, api.arrange.load
    old_anns = api.store.load_annotations
    old_save_anns = api.store.save_annotations
    old_anns_ver = api.store.annotations_version
    old_root = api._settings_root
    old_first = api.paths.FIRST_RUN
    old_status = license_mod.status
    old_lib_root = run.paths.library_root

    with tempfile.TemporaryDirectory(prefix="tutorial-shots-") as tmp:
        tmp = Path(tmp)
        demo = tmp / "claude"
        demo_library(demo, lang)
        # 导入示例书只给第 11 章的两张图用，别让它混进书架截图。
        if any(n in wanted for n in ("11-import-image", "11-import-quiz")):
            demo_imported(tmp / "imports", lang)

        # 造一本「书内对话」：live 存储就是一行一条消息的 JSONL。
        live_root = tmp / "live"
        live_root.mkdir(parents=True, exist_ok=True)
        if lang == "en":
            live = [
                ("human", "Let's use this book for a balcony herb garden."),
                ("assistant", "Good. Let's start with what actually grows on a "
                              "north-facing balcony. Light, wind and watering all "
                              "matter, so start with herbs that tolerate partial shade."),
            ]
        else:
            live = [
                ("human", "这本书想聊聊阳台种香草。"),
                ("assistant", "好，我们就从北向阳台能种什么开始。日照、风和浇水"
                              "都会影响选择，先挑耐半阴的香草最稳。"),
            ]
        rows = []
        for role, text in live:
            rows.append(json.dumps({
                "id": uuid.uuid4().hex, "role": role, "text": text,
                "ts": "2026-10-20T09:00:00Z",
            }, ensure_ascii=False))
        (live_root / ("a" * 32 + ".jsonl")).write_text(
            "\n".join(rows) + "\n", encoding="utf-8")

        # ImportedSource / LiveSource 都指向临时目录：只读，不碰真实书库。
        api._source = SourceRegistry([
            ClaudeCodeSource(demo), BuiltinSource(),
            ImportedSource(tmp / "imports"), LiveSource(live_root),
        ])
        demo_answer = (
            "这一段在说明：批注不是独立存在的，它挂在划线上。"
            "所以要先划线，再点那条划线写批注；换档也是右键同一条划线。"
            if lang != "en" else
            "This passage is about how a note attaches to a highlight. "
            "Highlight the text first, then click the highlight to write a note; "
            "to change its kind, right-click the same highlight."
        )
        api._get_engine = lambda: _DemoEngine(demo_answer)
        api.overrides.load = lambda: {}
        # 空 dict → 走「按工作目录」的兜底布局；`{"books": []}` 会被当成
        # 空的 v1 书架，所有会话反而都掉进「未归置」。
        api.arrange.load = lambda: {}
        api.store.load_annotations = lambda root=None: []
        # 前端打开书/问 AI 时会保存标注 —— 写进临时目录，绝不碰真实书库。
        ann_root = tmp / "annotations"
        api.store.save_annotations = (
            lambda items, root=None: old_save_anns(items, ann_root))
        api.store.annotations_version = (
            lambda root=None: old_anns_ver(ann_root))
        # 导入预览的上传临时文件落在 library_root/imports 下 —— 指到临时目录。
        run.paths.library_root = lambda: tmp / "library"
        api._settings_root = lambda root=None: tmp / "settings"
        api.paths.FIRST_RUN = False
        # /api/license 走 run 里导入的同一个模块对象，替换属性即可。
        license_mod.status = lambda root=None: dict(DEMO_STATUS)
        api._cache.clear()
        api._library_cache = None

        web = tmp / "web"
        shutil.copytree(run.WEB, web)
        (web / "__shot.html").write_text(HARNESS, encoding="utf-8")
        # 截图**必须先写进这份临时副本**：静态服务只认它。以前直接写仓库
        # 目录，第一张新图在后续截图里是破图 —— 服务端那份副本里没有它。
        shot_dir = web / ("tutorial/en" if lang == "en" else "tutorial")
        shot_dir.mkdir(parents=True, exist_ok=True)

        handler = functools.partial(run.Handler, directory=str(web))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        try:
            book_id = api.tutorial_book_id(lang)
            edge = find_edge()
            print(f"教程书 id ({lang}): {book_id}")
            for name in wanted:
                path, action = shots[name]
                print(f"拍 {name} …")
                shoot(edge, f"http://127.0.0.1:{port}", book_id,
                      name, path, action, shot_dir, lang, query)

            # 拍完再搬回仓库：下次运行 copytree 就会带上它们。
            for png in sorted(shot_dir.glob("*.png")):
                target = out_dir / png.name
                shutil.copy2(png, target)
                print(f"  -> {target.relative_to(ROOT)}")
        finally:
            httpd.shutdown()
            httpd.server_close()
            api._source = old_source
            api.overrides.load, api.arrange.load = old_ov, old_arr
            api.store.load_annotations = old_anns
            api.store.save_annotations = old_save_anns
            api.store.annotations_version = old_anns_ver
            run.paths.library_root = old_lib_root
            api._settings_root = old_root
            api.paths.FIRST_RUN = old_first
            license_mod.status = old_status
            api._cache.clear()
            api._library_cache = None

    print("完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
