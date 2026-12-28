"""当前服务商 / 模型能不能看图 —— 一张**保守**的能力表。

为什么需要这一层
----------------
「发图片」有两个完全不同的门槛：界面能不能把图传上来，和模型能不能读图。
界面这一侧是我们自己写死的，模型那一侧则随服务商和型号变化 ——
同一个 DeepSeek 账号，``deepseek-flash`` 能看图，``deepseek-v4-pro`` 只能读字。
如果不在发请求之前判断，用户只会看到上游返回的一串 400。

三种答案，不是两种
------------------
``yes`` / ``no`` / ``unknown``。**关键在 unknown**：模型名各家改得很快，
这张表一定会过时。所以只把「确定不支持」写成 no，把「确定支持」写成 yes，
其余一律 unknown —— 未知时**放行**，让上游错误说话。

宁可放行一个会 400 的新模型，也不要把一个其实支持图片的新模型拦死：
前者用户换回文字就能继续，后者用户会以为功能坏了。

匹配规则
--------
先看 ``_YES`` 有没有命中（前缀或子串），再看 ``_NO``。
顺序不能反：``moonshot-v1-8k-vision-preview`` 同时命中「no: moonshot-v1-8k」
和「yes: vision」，必须先认 yes。``glm-4.5v`` 与「no: glm-4.5」同理。
"""

from __future__ import annotations

STATUS_YES = "yes"
STATUS_NO = "no"
STATUS_UNKNOWN = "unknown"

#: 确定能读图的模型标记（前缀或子串）。
#: 命中任意一个就是 yes —— 所以这里只放**足够特征化**的片段，
#: 不要放 "v4"、"plus" 这种会误伤的词。
_YES: tuple[str, ...] = (
    # DeepSeek：2026-08 起 deepseek-flash 原生支持图片输入
    # （deepseek-v4-flash-vision-exp 是旧名，已被新 Flash 接管）。
    "deepseek-flash",
    "deepseek-v4-flash",
    "deepseek-v4.1-flash",
    # 通义
    "qwen-vl",
    "qwen2-vl",
    "qwen2.5-vl",
    "qwen3-vl",
    "qvq",
    "omni",
    # Kimi / 月之暗面
    "kimi-latest",
    "kimi-vl",
    "vision",
    # 智谱
    "glm-4v",
    "glm-4.1v",
    "glm-4.5v",
    "glm-4.6v",
    # OpenAI
    "gpt-4o",
    "gpt-4.1",
    "gpt-4.5",
    "gpt-5",
    "chatgpt-",
    "o3",
    "o4",
    # Anthropic：Claude 3 以后全部支持图片
    "claude-",
    # 自定义 / 本地方案里常见的视觉模型
    "llava",
    "gemini",
    "-vl",
)

#: 确定**只支持文本**的模型（前缀或子串）。
#: 这张表要尽量短：多写一个错误条目，就多一批"明明能用却被拦住"的用户。
_NO: tuple[str, ...] = (
    "deepseek-v4-pro",
    "deepseek-v4.1-pro",
    "deepseek-reasoner",
    "deepseek-chat",
    "deepseek-coder",
    "qwen-plus",
    "qwen-turbo",
    "qwen-max",
    "qwen-long",
    "qwen-coder",
    "moonshot-v1-8k",
    "moonshot-v1-32k",
    "moonshot-v1-128k",
    "moonshot-v1-auto",
    "glm-4-flash",
    "glm-4-plus",
    "glm-4-air",
    "glm-4-long",
    "glm-4.5",
    "glm-4.6",
    "gpt-3.5",
    "text-",
    "davinci",
)


def normalize_model(name: str | None) -> str:
    """``deepseek/deepseek-flash`` / ``deepseek-flash[1m]`` → ``deepseek-flash``。

    和 ``pricing._normalize_model`` 同一套规则；两边都各自保留一份，
    因为 pricing 是"认价格"，这里是"认能力"，将来完全可以分开演进。
    """
    n = str(name or "").strip().lower()
    if "/" in n:
        n = n.rsplit("/", 1)[-1]
    if "[" in n:
        n = n.split("[", 1)[0]
    return n.strip()


def model_status(model: str | None) -> str:
    """只看模型名，返回 yes / no / unknown。"""
    m = normalize_model(model)
    if not m:
        return STATUS_UNKNOWN
    if any(tag in m for tag in _YES):
        return STATUS_YES
    if any(tag in m for tag in _NO):
        return STATUS_NO
    return STATUS_UNKNOWN


def capability(provider: str | None, model: str | None) -> dict:
    """某个服务商 + 模型的能力。

    返回 ``{"status", "provider", "model"}`` —— 形状固定，前端直接读
    ``status``，不需要知道匹配细节。
    """
    return {
        "status": model_status(model),
        "provider": str(provider or "").strip(),
        "model": normalize_model(model),
    }


def settings_capability(cfg: dict) -> dict:
    """从完整的设置字典算出能力 —— 会补上预设里的默认模型名。

    引擎也参与判断：非 ``openai-compat`` 的引擎（Claude Code CLI）
    会把 messages 压成一段纯文本，图片内容数组根本送不出去。
    """
    from .engine import providers

    provider = str(cfg.get("provider") or "custom").strip()
    model = str(cfg.get("model") or "").strip()
    if not model:
        model = str(providers.preset(provider).get("model") or "")

    cap = capability(provider, model)
    engine = str(cfg.get("engine") or "openai-compat").strip()
    cap["engine"] = engine
    if engine != "openai-compat":
        cap["status"] = STATUS_NO
    return cap
