"""后端用户可见文案的一张小表。

为什么后端也需要 i18n
---------------------
报错已经走「错误码 + 前端字典」，但**数据和布局里的字**不是错误：合成组名
（开始使用 / 我的对话 / 导入的对话）、书标题兜底、来源标签、内置教程的
``cwd`` —— 它们直接进书架和书页，前端没有 code 可以翻译。

这里只放"服务端才知道"的词。按钮、提示、菜单等界面文案仍留在
``web/locales/*.json``；两边不要重复维护同一句话。

语言由 ``run.py`` 从 ``acb.lang`` cookie 解析后一路显式传进来。
**默认 zh**：没有 cookie 的旧客户端、脚本和测试行为不变。
"""

from __future__ import annotations

LANGS = ("zh", "en")

#: key → {lang: 文案}。缺英文时退回中文，绝不让界面出现 key 名。
_STRINGS: dict[str, dict[str, str]] = {
    "tutorial.group": {"zh": "开始使用", "en": "Getting Started"},
    "tutorial.summary": {"zh": "第一次用，先读这一本",
                         "en": "Read this one first"},
    "tutorial.title": {"zh": "新手教程", "en": "Getting Started"},
    "tutorial.cwd": {"zh": "内置教程", "en": "Built-in tutorial"},

    "live.group": {"zh": "我的对话", "en": "My conversations"},
    "live.summary": {"zh": "在书里直接聊出来的书",
                     "en": "Books written by chatting inside the app"},
    "live.title": {"zh": "新对话", "en": "New conversation"},
    #: live 书没有工作目录，页眉那一格用这个占位（同 imported.cwd）。
    "live.cwd": {"zh": "我的对话", "en": "My conversations"},

    #: 动态「未归置」组。layout.py 里是写死的中文，这里是它唯一对外的出口。
    #: 没有布局时的目录兜底分组：主目录不是一个"项目"，是"没归到项目里的东西"。
    "home.group": {"zh": "主目录", "en": "Home"},

    "unplaced.group": {"zh": "未归置", "en": "Unplaced"},
    "unplaced.summary": {"zh": "没有被任何一本书收走的章节",
                         "en": "Chapters that no book has claimed"},

    "imported.group": {"zh": "导入的对话", "en": "Imported"},
    "imported.summary": {"zh": "从 ChatGPT / Claude 导出文件导入的书",
                         "en": "Books imported from ChatGPT / Claude exports"},
    "imported.title": {"zh": "导入的对话", "en": "Imported conversations"},
    #: 导入的书没有工作目录，来源适配器给的是占位词；页眉要跟着界面语言。
    "imported.cwd": {"zh": "导入", "en": "Imported"},

    "source.builtin": {"zh": "内置", "en": "Built-in"},
    "source.imported": {"zh": "导入", "en": "Imported"},
    "source.mixed": {"zh": "多来源", "en": "Mixed"},
    #: 书架上导入书的 AI 标签。只有豆包需要跟着界面语言换；
    #: ChatGPT / Claude / Kimi 是品牌名，两边一样（见 api._AI_SOURCE_LABELS）。
    "ai.doubao": {"zh": "豆包", "en": "Doubao"},

    "untitled": {"zh": "（未命名）", "en": "(untitled)"},
}


def normalize(lang: str | None) -> str:
    """只认 zh / en；其它一律当 zh。"""
    return lang if lang in LANGS else "zh"


def tr(lang: str | None, key: str) -> str:
    """取一条后端文案。缺键返回 key 本身 —— 和前端 t() 的约定一致。"""
    entry = _STRINGS.get(key)
    if not entry:
        return key
    return entry.get(normalize(lang)) or entry.get("zh") or key
