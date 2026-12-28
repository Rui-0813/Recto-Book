"""服务商预设表与本地设置。

一张表覆盖所有 OpenAI 兼容接口
------------------------------
DeepSeek、豆包（火山方舟）、通义千问、Kimi、智谱、硅基流动……
它们的 ``/chat/completions`` 形状是一样的，差异只在 base_url、模型名和 key。
所以「多接一家 AI」通常只是往 :data:`PROVIDERS` 里加一行，不用写新适配器。

⚠ 预设里的 base_url / 模型名是 2026-10 的写法，各家改得很快。
   它们只是**起点**，用户可以在设置里改 —— 不要当成硬编码的能力边界。

⚠ 为什么没有「网页版」
   豆包、DeepSeek 的网页版没有公开接口，自动化访问违反服务条款、随页面
   改动失效，还可能连累用户账号。这里只走官方 API。

隐私
----
key 只存在本地 ``library/settings.json``（已 gitignore），只发给用户自己
选定的 base_url。不进日志、不上传。:func:`redacted` 用于以后回显设置时遮蔽 key。
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import store

#: 设置文件名（放在 library/ 里，和用户数据一起，不进 git）
SETTINGS_NAME = "settings.json"

#: 服务商预设。
#:
#: ``model`` 为空的表示「各家命名不一，必须由用户自己填」——
#: 与其猜一个错的让用户困惑，不如明确要求填写。
#:
#: ``pricing_url`` 是官方价格页。**价格不写死在代码里** —— 各家改价很快，
#: 写死反而误导；界面上只给一个可点的链接，让用户自己比较。
#:
#: ``label_en`` / ``hint_en`` 是英文界面的文案。为什么两套放在一起、
#: 而不是塞进 web/locales：它们描述的是**这个服务商**，不是一句通用 UI
#: 文案；新增一家时要改的是同一行。前端按当前语言挑一套，缺英文时退回中文。
PROVIDERS: dict[str, dict] = {
    "deepseek": {
        "label": "DeepSeek",
        "label_en": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "hint": "platform.deepseek.com → API Keys。默认 deepseek-flash；"
                "需要更强推理可填 deepseek-v4-pro。",
        "hint_en": "platform.deepseek.com → API Keys. Default model: deepseek-flash; "
                   "use deepseek-v4-pro for stronger reasoning.",
        "pricing_url": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing",
    },
    "doubao": {
        "label": "豆包（火山方舟）",
        "label_en": "Doubao (Volcengine Ark)",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "",
        "hint": "console.volcengine.com/ark → API Key；模型名填推理接入点的 ID（ep- 开头）。",
        "hint_en": "console.volcengine.com/ark → API Key. The model is your inference endpoint ID (starts with ep-).",
        "pricing_url": "https://www.volcengine.com/product/ark/pricing",
    },
    "qwen": {
        "label": "通义千问",
        "label_en": "Qwen (Alibaba Cloud)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "hint": "bailian.console.aliyun.com → API-KEY。新用户通常有免费额度。",
        "hint_en": "bailian.console.aliyun.com → API-KEY. New accounts usually get free quota.",
        "pricing_url": "https://help.aliyun.com/zh/model-studio/models",
    },
    "kimi": {
        "label": "Kimi（月之暗面）",
        "label_en": "Kimi (Moonshot)",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "hint": "platform.moonshot.cn → API Key。长文本能力强，适合编书。",
        "hint_en": "platform.moonshot.cn → API Key. Strong at long context — a good fit for book-making.",
        "pricing_url": "https://platform.moonshot.cn/docs/pricing/chat",
    },
    "zhipu": {
        "label": "智谱 GLM",
        "label_en": "Zhipu GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "hint": "open.bigmodel.cn → API Keys。glm-4-flash 是免费档。",
        "hint_en": "open.bigmodel.cn → API Keys. glm-4-flash is the free tier.",
        "pricing_url": "https://open.bigmodel.cn/pricing",
    },
    "siliconflow": {
        "label": "硅基流动",
        "label_en": "SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "",
        "hint": "siliconflow.cn → API 密钥；模型名从控制台的模型广场复制。",
        "hint_en": "siliconflow.cn → API keys. Copy the model name from the model hub.",
        "pricing_url": "https://siliconflow.cn/pricing",
    },
    "openai": {
        "label": "OpenAI",
        "label_en": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        # 模型名只是起点：OpenAI 起名很快，控制台里的才作数。
        # 选 gpt-5.5 而不是最新旗舰，是因为它更常见、更便宜。
        "model": "gpt-5.5",
        "hint": "platform.openai.com → API keys。模型名以控制台为准，可直接改。",
        "hint_en": "platform.openai.com → API keys. Model names change often; "
                   "copy the current one from the console.",
        "pricing_url": "https://openai.com/api/pricing/",
    },
    "anthropic": {
        "label": "Anthropic（Claude）",
        "label_en": "Anthropic (Claude)",
        "base_url": "https://api.anthropic.com/v1",
        # 给一个当前常见型号做起点；控制台里换成你自己的完整 ID。
        "model": "claude-sonnet-5-5",
        "hint": "console.anthropic.com → API Keys。这里走 Anthropic 的 "
                "OpenAI 兼容端点，模型名填完整的 Claude 模型 ID。",
        "hint_en": "console.anthropic.com → API Keys. Uses Anthropic's "
                   "OpenAI-compatible endpoint; fill in the full Claude model ID.",
        "pricing_url": "https://www.anthropic.com/pricing",
    },
    "openrouter": {
        "label": "OpenRouter",
        "label_en": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "",
        # 模型名必须带厂商前缀，例：deepseek/deepseek-chat、openai/gpt-4o-mini
        "hint": "openrouter.ai/keys。模型名写完整路径，如 deepseek/deepseek-chat；"
                "模型页可直接比较各家价格。",
        "hint_en": "openrouter.ai/keys. Use the full model path, e.g. deepseek/deepseek-chat; "
                   "the model page compares prices across providers.",
        "pricing_url": "https://openrouter.ai/models",
    },
    "custom": {
        "label": "自定义（OpenAI 兼容）",
        "label_en": "Custom (OpenAI-compatible)",
        "base_url": "",
        "model": "",
        "hint": "任何兼容 /chat/completions 的服务：填完整 base_url、模型名和 key。"
                "本地 Ollama 可以填 http://127.0.0.1:11434/v1。",
        "hint_en": "Any service that speaks /chat/completions: fill in the full base URL, "
                   "model name and key. For local Ollama use http://127.0.0.1:11434/v1.",
        "pricing_url": "",
    },
}

#: 设置的默认值。
#:
#: v2 起默认走**直连 API**（DeepSeek）。本机 Claude Code 那条路每次调用
#: 自带约 2.2 万 token 的系统提示，同样模型下单次成本高一个数量级；
#: 旧配置仍被后端尊重，用户打开设置并保存时才会迁移。
DEFAULTS: dict = {
    "engine": "openai-compat",
    "provider": "deepseek",
    "base_url": "",
    "model": "",
    "api_key": "",
    "timeout": 180,
}


def settings_path(root: Path | str = store.DEFAULT_LIBRARY) -> Path:
    return Path(root) / SETTINGS_NAME


def preset(name: str) -> dict:
    """取一个服务商预设；不认识就返回自定义那一档。"""
    return PROVIDERS.get(str(name or "").strip(), PROVIDERS["custom"])


def load(root: Path | str = store.DEFAULT_LIBRARY) -> dict:
    """读设置。文件不存在、损坏、字段类型不对都不会抛异常 —— 退回默认值。"""
    cfg = dict(DEFAULTS)
    p = settings_path(root)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(data, dict):
        return cfg

    for k, default in DEFAULTS.items():
        if k not in data:
            continue
        v = data[k]
        if isinstance(default, int) and not isinstance(default, bool):
            try:
                cfg[k] = int(v)
            except (TypeError, ValueError):
                pass
        elif isinstance(v, str):
            cfg[k] = v.strip()
        else:
            cfg[k] = str(v)
    return cfg


def load_error_info(root: Path | str = store.DEFAULT_LIBRARY) -> dict | None:
    """设置文件存在但不可用时返回 ``{error, code, params}``；正常返回 None。

    和 :func:`load_error` 分开：旧调用方只要一句人话，界面还需要错误码
    才能翻译成英文。
    """
    p = settings_path(root)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        detail = f"{type(e).__name__}: {e}"
        return {
            "error": f"settings.json 不是合法 JSON（{detail}）",
            "code": "settings.file_json",
            "params": {"detail": detail},
        }
    if not isinstance(data, dict):
        return {
            "error": "settings.json 的顶层必须是一个 {...} 对象",
            "code": "settings.file_shape",
        }
    return None


def load_error(root: Path | str = store.DEFAULT_LIBRARY) -> str | None:
    """设置文件存在但不可用时返回一句人话；正常返回 None。

    :func:`load` 故意把坏文件当成「没有设置」，保证程序总能启动；
    但诊断脚本需要知道**是文件写坏了**，而不是用户没填 —— 否则
    手改 JSON 少个逗号，会被误报成「API key 未配置」，白找半天。
    """
    info = load_error_info(root)
    return info["error"] if info else None


def save(patch: dict, root: Path | str = store.DEFAULT_LIBRARY) -> dict:
    """只接受 DEFAULTS 里有的字段，其余一律忽略。

    为什么白名单而不是直接 update：这个文件以后可能被 HTTP 接口写入，
    不能让任意键名悄悄落盘。原子写，避免写一半把 key 弄丢。
    """
    cfg = load(root)
    for k in DEFAULTS:
        if k in patch:
            cfg[k] = patch[k]

    store.ensure_library(root)
    p = settings_path(root)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)
    return cfg


def redacted(cfg: dict) -> dict:
    """给界面回显用：key 只留尾巴，防截图/日志泄露。

    ⚠ 长度 ≤ 4 的 key 不能保留尾号 —— 否则等于原样返回。
    """
    out = dict(cfg)
    key = str(out.get("api_key") or "")
    if not key:
        out["api_key"] = ""
    elif len(key) <= 4:
        out["api_key"] = "*" * max(4, len(key))
    else:
        out["api_key"] = "*" * (len(key) - 4) + key[-4:]
    out["has_api_key"] = bool(key)
    return out
