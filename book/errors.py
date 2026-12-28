"""用户可见错误的「双语」表示 —— 一句中文兜底 + 一个机器可读的错误码。

为什么需要这一层
----------------
界面已经支持中 / 英两套文案，但后端的报错是直接拼好的中文句子。
前端只会把 ``data.error`` 原样显示，于是英文界面里一遇到校验失败
（比如「接口地址必须以 http:// 开头」）就突然冒出中文。

最直接的修法当然是「让 Python 也写英文」，但后端不知道用户选了哪种语言，
而且把两套文案写进同一个 ``raise`` 会很快失控。所以这里采用**错误码 +
参数**的方式：

    raise UserValueError("settings.base_url_scheme",
                         "接口地址必须以 http:// 或 https:// 开头……")

前端按 ``code`` 去 ``locales/*.json`` 里找 ``err.settings.base_url_scheme``，
用 ``params`` 做插值。找不到这个键时**退回 ``error`` 字段里的中文句子** ——
旧客户端、日志、命令行脚本和测试都不受任何影响。

约定
----
* ``err_code`` 用点分命名：``模块.具体原因``；locale 里的键是 ``err.`` + 它。
* ``params`` 只放能安全序列化成 JSON 的值（字符串、数字、布尔）。
* 中文句子保持**改造前的原文** —— 测试断言的是这些句子，而且它们也是
  前端缺键时的兜底。翻译只在前端新增，不要顺手改掉这里的中文。
"""

from __future__ import annotations


class CodedError(Exception):
    """带错误码的异常。``str(e)`` 仍是给人看的中文兜底句。"""

    def __init__(self, err_code: str, message: str, **params) -> None:
        super().__init__(message)
        self.err_code = str(err_code or "")
        self.params: dict = dict(params)

    def as_payload(self) -> dict:
        out: dict = {"error": str(self)}
        if self.err_code:
            out["code"] = self.err_code
        if self.params:
            out["params"] = dict(self.params)
        return out


#: 需要保持 ``isinstance(e, ValueError)`` 的老调用方（测试、run.py 的分支）
#: 用这两个子类；纯展示错误用 UserError 就够了。
class UserError(CodedError):
    pass


class UserValueError(CodedError, ValueError):
    pass


class UserRuntimeError(CodedError, RuntimeError):
    pass


def payload(exc: BaseException, fallback_code: str = "") -> dict:
    """把任意异常转成 ``{error, code?, params?}``。

    ``fallback_code`` 给那些还没改造成 CodedError 的异常用 —— 这样
    接口层至少能稳定地标出「这是哪一类失败」，前端也有机会翻译。
    """
    out: dict = {"error": str(exc)}
    code = str(getattr(exc, "err_code", "") or fallback_code or "")
    if code:
        out["code"] = code
    params = getattr(exc, "params", None)
    if isinstance(params, dict) and params:
        out["params"] = dict(params)
    return out
