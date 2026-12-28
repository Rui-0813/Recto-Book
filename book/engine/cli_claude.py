"""方案 A —— 复用本机已经装好、已经登录的 Claude Code。

    claude -p --output-format json   ← 提示词从 stdin 进，结果是一坨 JSON

为什么走 stdin 而不是把提示词塞进命令行参数：命令行有长度上限，
而"编书"的提示词动辄几千字。

⚠ 这是**子进程调用**，每次都会重新启动 Claude Code（自带约 2 万 token 的系统提示）。
   所以再短的问题也有固定输入费，批量处理前先算一下账。

⚠ ``total_cost_usd`` 是 Claude Code 客户端按内置 Anthropic 价目表算的**估值**，
   不是账单。走 DeepSeek 网关时它会按 Opus 兜底，严重高估 —— 真实花费见
   ``book/pricing.py``。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .. import pricing
from ..errors import UserRuntimeError
from .base import Engine

#: 本机的默认位置（PATH 上不一定有，所以写死一个兜底）
DEFAULT_EXE = Path("D:/Myapps/Claude_Code/claude.exe")


def find_claude() -> str:
    """先找 PATH，再退回常用的安装位置。"""
    found = shutil.which("claude")
    if found:
        return found
    if DEFAULT_EXE.exists():
        return str(DEFAULT_EXE)
    raise UserRuntimeError(
        "engine.cli_missing",
        "找不到 claude 命令行。装好 Claude Code 后重试，"
        "或者在创建 CliClaudeEngine 时用 exe=... 指定路径。"
    )


class CliClaudeEngine(Engine):
    """把问题交给本机 claude 命令行。"""

    name = "claude-cli"

    def __init__(self, exe: str | os.PathLike | None = None, cwd: str | None = None):
        self.exe = str(exe) if exe else find_claude()
        # 在哪个目录下跑。默认用一个中立的临时目录，避免它读到某个项目的
        # CLAUDE.md，把无关的上下文也算进 token 里。
        self.cwd = cwd
        #: 上一次 ``ask_with_cost`` 的原始账目：模型、token 用量、CLI 报的价。
        #: 分章那边会把 token 用量写进用量样本，用来校准下一次的预估。
        self.last_meta: dict | None = None

    def ask(self, prompt: str, *, timeout: float = 180) -> str:
        cmd = [self.exe, "-p", "--output-format", "json"]

        # Windows 上如果宿主进程没有控制台，子进程会自己弹一个黑窗口 ——
        # 这个标志让它别弹。
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        proc = subprocess.run(
            cmd,
            input=prompt.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            cwd=self.cwd,
            creationflags=flags,
        )

        out = proc.stdout.decode("utf-8", "replace").strip()
        err = proc.stderr.decode("utf-8", "replace").strip()

        if not out:
            raise UserRuntimeError("engine.cli_no_output",
                                   f"claude 没有输出。stderr: {err[:400]}",
                                   detail=err[:400])

        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            # 万一它没按 JSON 输出，就把原文当结果 —— 总比丢掉好
            return out

        if data.get("is_error"):
            detail = data.get("result") or err or "claude 报错"
            raise UserRuntimeError("engine.cli_failed", detail, detail=detail)

        return data.get("result") or ""

    # 小工具：把上一次调用的花费记下来，方便算账
    def ask_with_cost(self, prompt: str, *, timeout: float = 180):
        """跟 ask 一样，但额外返回这次花了多少钱（美元）。

        **不再直接信 ``total_cost_usd``**：Claude Code 不认识 DeepSeek 的
        模型名，会按内置的 Opus 价目兜底，报出来的钱可能是真实花费的几十倍。
        认得出模型时按接口返回的 token 用量自己算；认不出才退回 CLI 的数。
        """
        cmd = [self.exe, "-p", "--output-format", "json"]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(cmd, input=prompt.encode("utf-8"),
                              capture_output=True, timeout=timeout,
                              cwd=self.cwd, creationflags=flags)
        data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
        result = data.get("result") or ""

        reported = float(data.get("total_cost_usd") or 0.0)
        usage = data.get("usage") or {}
        model = pricing.response_model(data)
        real = pricing.cost_from_usage(usage, model)
        usd = real if real is not None else reported
        self.last_meta = {
            "model": model,
            "usage": usage,
            "usd": usd,
            "reported_usd": reported,
            # 认得出模型（或客户端至少报了非零花费）才算「知道花了多少」。
            # 与 OpenAICompatEngine 的形状保持一致，分章层才能统一取用。
            "cost_known": bool(real is not None or reported > 0),
        }
        return result, usd
