"""离线授权码：格式、签发、验签、状态与存储。

为什么是离线签名
----------------
买断制软件最常见的做法是「激活时联网校验」。这个项目从第一天起就是
本地服务 + 零依赖，而且目标用户可能在没网的环境里用 —— 所以授权做成
**完全离线**：私钥签一段 JSON，程序内置公钥验签。没有服务器、没有账号、
没有到期回调。代价是挡不住有人反编译改程序，这一点在买断制里是可接受的：
目标是让正常买家顺利激活，不是和破解者打军备竞赛。

授权码长这样::

    RC1-<base64url(zlib(JSON 载荷))>.<base64url(Ed25519 签名)>

- 签名覆盖**解压后的 JSON 原始字节**，所以改邮箱、改签发日期都会失效；
- 前缀 ``RC1`` 是格式版本，将来换格式用 ``RC2``，新旧可以并存；
- 解析时容忍换行、空格、全角空白：授权码通常是手工复制粘贴的。

授权状态存在书库根下的 ``license.json``（和 settings.json 同级）。
**它属于用户数据**，不进安装包，也不会被升级覆盖。
"""

from __future__ import annotations

import base64
import json
import math
import re
import secrets
import threading
import time
import zlib
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import ed25519, store
from .errors import CodedError, UserValueError

#: 授权状态文件名。放在书库根下，与 settings.json 并列。
LICENSE_NAME = "license.json"

#: 试用记录文件名。和 license.json 并列，只存一个开始时间。
#:
#: **不加密、不做校验和**：离线产品里这些只会给愿意付钱的用户添堵。
#: 用户删掉它或改系统时间就能重来 —— 这是有意接受的，不是漏洞。
TRIAL_NAME = "trial.json"

#: 试用记录的格式版本。
TRIAL_VERSION = 1

#: 试用天数。按 7×24 小时算，不按自然日边界，避免 23:59 首次使用
#: 只拿到几分钟的尴尬。
TRIAL_DAYS = 7

#: 当前支持的格式版本。载荷里的 ``v`` 大于它就拒绝（客户端太旧）。
CURRENT_VERSION = 1

#: 产品标识，防止把别的软件的授权码拿来用。
PRODUCT = "recto"

PREFIX = "RC1-"

#: 粘贴文本的上限。正常授权码约 250 字符，留足换行和空白的余量。
MAX_TEXT = 8192

#: 解压后的 JSON 上限，防压缩炸弹。
MAX_PAYLOAD = 4096

#: 购买链接。落地页 / 收款平台确定后填；空字符串时界面只显示
#: 「购买通道即将开放」，不会给一个死链接。
#:
#: 2026-10-23：指向 Netlify 上的购买页（与隐私政策同一个站点）。
#: **价格写在网页上，不写在这里**——以后调价只需重新部署 store-site，
#: 不用重新打包、不用重新过商店审核。
PURCHASE_URL = "https://recto-privacy.netlify.app/buy.html"

#: 受信任的公钥列表：(key id, base64 公钥)。
#:
#: **是列表而不是单个常量**：将来私钥泄露或轮换时，把新公钥追加进来、
#: 发个新版本即可。旧公钥必须保留，否则已经卖出去的码会集体失效。
PUBLIC_KEYS: list[tuple[str, str]] = [
    ("rc1", "4emz4y+F3YyrjdUluKSITGYJPqNakkjd3ocE5+71WQ8="),
]

#: 错误码 → 中文兜底句（英文在 web/locales/en.json 的 err.license.*）。
#: 后端永远同时给 code 和这句话：code 给前端翻译，句子给日志和旧客户端。
_MESSAGES = {
    "license.required": "需要授权码才能使用 AI 功能。请在「设置 → 授权」中激活。",
    "license.empty": "请先粘贴授权码。",
    "license.bad_format": "授权码格式不正确，请重新复制完整的授权码。",
    "license.invalid": "授权码无效：签名校验失败。请确认复制了完整的授权码。",
    "license.expired": "授权码已过期。",
    "license.wrong_product": "这不是 Recto 的授权码。",
    "license.unsupported_version": "授权码版本过新，请更新 Recto 后再试。",
    "license.payload_too_big": "授权码内容过大，无法识别。",
    "license.file_invalid": "授权文件已损坏，请重新激活。",
    "license.write_failed": "无法保存授权文件：{detail}",
    "license.trial_expired": "7 天试用已结束。AI 功能需要授权码；阅读、导入、划线、批注和搜索仍然免费。",
}

_LOCK = threading.RLock()

#: path -> ((mtime_ns, size) | None, status dict)。
#: 授权文件几乎不变，缓存能避免每次 AI 调用都读盘 + 验签。
_CACHE: dict[str, tuple[tuple[int, int] | None, dict]] = {}


def _err(code: str, **params: Any) -> UserValueError:
    template = _MESSAGES.get(code, _MESSAGES["license.bad_format"])
    try:
        message = template.format(**params)
    except (KeyError, IndexError):
        message = template
    return UserValueError(code, message, **params)


def clear_cache() -> None:
    """测试和激活后调用：丢弃所有已缓存的状态。"""
    with _LOCK:
        _CACHE.clear()


def license_path(root: str | Path | None = None) -> Path:
    """授权文件路径。``root`` 为空时用默认书库根。"""
    base = store.DEFAULT_LIBRARY if root is None else Path(root)
    return Path(base) / LICENSE_NAME


def trial_path(root: str | Path | None = None) -> Path:
    """试用记录路径。和 license.json 在同一个目录。"""
    base = store.DEFAULT_LIBRARY if root is None else Path(root)
    return Path(base) / TRIAL_NAME


# ── 编码小工具 ────────────────────────────────────────────────────────


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _clean(text: str) -> str:
    """去掉所有空白（含换行、全角空格）和零宽字符。"""
    return re.sub(r"\s+", "", text.replace("\u200b", "").replace("\ufeff", ""))


def _valid_email(email: Any) -> bool:
    if not isinstance(email, str):
        return False
    email = email.strip()
    if not (3 <= len(email) <= 254) or email.count("@") != 1:
        return False
    if any(ch.isspace() or ord(ch) < 32 for ch in email):
        return False
    local, domain = email.split("@")
    return bool(local) and "." in domain and not domain.startswith(".")


def _parse_date(value: Any) -> date:
    if not isinstance(value, str):
        raise _err("license.bad_format")
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise _err("license.bad_format") from None


def _new_license_id() -> str:
    # 去掉 0/O/1/I 这类肉眼容易混的字符，售后报号时少一次沟通。
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "RC-" + "".join(secrets.choice(alphabet) for _ in range(6))


# ── 载荷校验 / 解包 ───────────────────────────────────────────────────


def _validate(payload: Any) -> None:
    """校验载荷的字段与取值范围。不验签名。"""
    if not isinstance(payload, dict):
        raise _err("license.bad_format")

    version = payload.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise _err("license.bad_format")
    if version > CURRENT_VERSION:
        raise _err("license.unsupported_version", version=version)

    if payload.get("p") != PRODUCT:
        raise _err("license.wrong_product")

    if not _valid_email(payload.get("email")):
        raise _err("license.bad_format", field="email")

    edition = payload.get("edition", "pro")
    if not isinstance(edition, str) or not (1 <= len(edition) <= 40):
        raise _err("license.bad_format", field="edition")

    _parse_date(payload.get("issued"))

    license_id = payload.get("id")
    if not isinstance(license_id, str) or not (1 <= len(license_id) <= 64):
        raise _err("license.bad_format", field="id")

    # exp 是可选的：本轮发的是永久码，但验签逻辑先把「会过期」支持上，
    # 将来卖订阅或限期版不用改格式。
    if payload.get("exp") is not None:
        exp = _parse_date(payload.get("exp"))
        if date.today() > exp:
            raise _err("license.expired", date=exp.isoformat())


def _inflate(data: bytes) -> bytes:
    try:
        engine = zlib.decompressobj()
        raw = engine.decompress(data, MAX_PAYLOAD + 1)
        if len(raw) > MAX_PAYLOAD or engine.unconsumed_tail:
            raise _err("license.payload_too_big")
        raw += engine.flush()
    except zlib.error:
        raise _err("license.bad_format") from None
    if len(raw) > MAX_PAYLOAD:
        raise _err("license.payload_too_big")
    return raw


def _decode(code: Any) -> tuple[bytes, dict, bytes]:
    """拆码：返回 (原始 JSON 字节, 载荷 dict, 签名)。不验签。"""
    if not isinstance(code, str):
        raise _err("license.bad_format")
    text = _clean(code)
    if not text:
        raise _err("license.empty")
    if len(text) > MAX_TEXT:
        raise _err("license.payload_too_big")
    # 先只认前缀里的版本号：RC2-… 要报「版本太新」，而不是「格式错误」，
    # 否则用户会被提示去检查复制，实际却应该升级软件。
    match = re.match(r"^RC(\d+)-", text, re.IGNORECASE)
    if not match:
        raise _err("license.bad_format")
    version = int(match.group(1))
    if version > CURRENT_VERSION:
        raise _err("license.unsupported_version", version=version)
    if version < 1:
        raise _err("license.bad_format")
    body = text[match.end():]
    if body.count(".") != 1:
        raise _err("license.bad_format")
    payload_b64, signature_b64 = body.split(".")
    if not payload_b64 or not signature_b64:
        raise _err("license.bad_format")
    try:
        compressed = _b64d(payload_b64)
        signature = _b64d(signature_b64)
    except (ValueError, TypeError):
        raise _err("license.bad_format") from None
    if len(signature) != 64:
        raise _err("license.bad_format")

    raw = _inflate(compressed)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _err("license.bad_format") from None
    _validate(payload)
    return raw, payload, signature


# ── 签发（只给本地发码工具用）────────────────────────────────────────


def issue(email: str, private_key: bytes, *, edition: str = "pro",
          issued: str | None = None, version: int = CURRENT_VERSION,
          license_id: str | None = None, exp: str | None = None) -> str:
    """签一张授权码。``private_key`` 是 32 字节种子。

    ``exp`` 为空 = 永久码（当前默认）；给了日期就是限期码，客户端到那天
    之后报 ``license.expired``。校验逻辑早就在 :func:`_validate` 里，这里
    只是让签发侧也能写进去。
    """
    if not isinstance(private_key, (bytes, bytearray)) or len(private_key) != 32:
        raise ValueError("私钥种子必须是 32 字节")
    payload = {
        "v": version,
        "p": PRODUCT,
        "email": email.strip() if isinstance(email, str) else email,
        "edition": edition,
        "issued": issued or date.today().isoformat(),
        "id": license_id or _new_license_id(),
    }
    if exp is not None:
        payload["exp"] = exp.strip() if isinstance(exp, str) else exp
    _validate(payload)               # 发码侧先自己校验一遍，别发出去才报错
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    signature = ed25519.sign(bytes(private_key), raw)
    return PREFIX + _b64e(zlib.compress(raw, 9)) + "." + _b64e(signature)


def load_private_key(path: str | Path) -> bytes:
    """读 ``make_license_key.py`` 生成的私钥文件。"""
    raw = Path(path).read_text(encoding="utf-8")
    obj = json.loads(raw)
    seed = base64.b64decode(str(obj.get("seed") or ""), validate=True)
    if len(seed) != 32:
        raise ValueError("私钥文件里的 seed 不是 32 字节")
    expected = obj.get("public_key")
    if expected:
        actual = base64.b64encode(ed25519.public_key(seed)).decode("ascii")
        if actual != expected:
            raise ValueError("私钥文件损坏：公钥与 seed 不匹配")
    return seed


def verify(code: Any, keys: list[tuple[str, str]] | None = None) -> dict:
    """验签并返回载荷；任何问题都抛带 code 的 UserValueError。"""
    raw, payload, signature = _decode(code)
    key_list = PUBLIC_KEYS if keys is None else keys
    for _key_id, encoded in key_list:
        try:
            public = base64.b64decode(str(encoded), validate=True)
        except (ValueError, TypeError):
            continue
        if ed25519.verify(public, raw, signature):
            return payload
    raise _err("license.invalid")


def parse(code: Any) -> dict:
    """只检查格式并解出载荷，**不验签**。测试和排障用。"""
    _raw, payload, _signature = _decode(code)
    return payload


# ── 试用 ──────────────────────────────────────────────────────────────


def _now() -> float:
    """当前时间戳。单独包一层，测试可以替换它而不动全局 time。"""
    return time.time()


def _read_trial(path: Path) -> dict | None:
    """读试用开始时间。任何问题都当作「没用过」，绝不抛异常。

    未来的时间戳（用户把时钟往回拨）照样接受，由 ``_trial_status``
    做夹取；这里只负责解析。
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        started = datetime.fromisoformat(str(data.get("started_at") or ""))
        if started.tzinfo is None:          # 老格式 / 手写文件：按本地时间
            started = started.astimezone()
        return {"started_ts": started.timestamp(),
                "started_at": str(data.get("started_at"))}
    except (OSError, ValueError, TypeError, AttributeError):
        # 文件不存在、坏 JSON、日期写错 —— 一律视为「还没开始试用」。
        # 宁可多给一次试用，也不因为一个坏文件把用户锁在外面。
        return None


def _trial_status(path: Path, now: float | None = None) -> dict:
    """试用状态。**每次调用都现算**，不放进缓存（天数跨午夜会变）。"""
    moment = _now() if now is None else float(now)
    data = _read_trial(path)
    if data is None:
        return {
            "state": "unused", "started": False, "started_at": "",
            "expires_at": "", "expires_date": "",
            "days_total": TRIAL_DAYS, "days_left": TRIAL_DAYS,
        }

    started = float(data["started_ts"])
    expires = started + TRIAL_DAYS * 86400
    # 时钟往回拨时 elapsed 会是负数：夹到 0，最多也就是「还剩 7 天」。
    # 这不是防篡改，是为了时区、换电脑、系统校时这类正常误差不出负数。
    elapsed = max(0.0, moment - started)
    days_left = max(0, min(TRIAL_DAYS, math.ceil((TRIAL_DAYS * 86400 - elapsed) / 86400)))
    return {
        "state": "active" if days_left > 0 else "expired",
        "started": True,
        "started_at": data.get("started_at") or "",
        "expires_at": datetime.fromtimestamp(expires).astimezone().isoformat(timespec="seconds"),
        "expires_date": time.strftime("%Y-%m-%d", time.localtime(expires)),
        "days_total": TRIAL_DAYS,
        "days_left": days_left,
    }


def note_ai_success(root: str | Path | None = None) -> None:
    """记录「第一次成功用上 AI」——试用从这一刻开始计时。

    **绝不抛异常**：写盘失败时 AI 调用照常成功，只是这次没记上。
    试用文件只写一次；已经有文件（或已授权）时什么都不做。

    放在真正的成功点调用，而不是引擎构造处：第一次填错 Key、没余额、
    断网都不该扣掉试用。
    """
    try:
        current = status(root)
        if current.get("active"):
            return
        if (current.get("trial") or {}).get("state") != "unused":
            return
        path = trial_path(root)
        with _LOCK:
            if path.exists():
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "v": TRIAL_VERSION,
                "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            store._write_json(path, record)     # 同包私有工具：tmp + replace
    except OSError:
        return                                  # 只读目录 / 磁盘满：不阻断调用


# ── 状态与存储 ────────────────────────────────────────────────────────


def _inactive(path: Path, reason: str, **extra: Any) -> dict:
    out: dict[str, Any] = {
        "active": False,
        "reason": reason,
        "path": str(path),
        "purchase_url": PURCHASE_URL,
    }
    out.update(extra)
    return out


def _read_status(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _inactive(path, "missing")
    except OSError as e:
        return _inactive(path, "unreadable", code="license.file_invalid",
                         params={"detail": str(e)},
                         error=_MESSAGES["license.file_invalid"])

    try:
        stored = json.loads(raw)
    except (ValueError, TypeError):
        stored = None
    if not isinstance(stored, dict) or not isinstance(stored.get("code"), str):
        return _inactive(path, "corrupt", code="license.file_invalid",
                         error=_MESSAGES["license.file_invalid"])

    try:
        payload = verify(stored["code"])
    except CodedError as e:
        reason = "expired" if e.err_code == "license.expired" else "invalid"
        return _inactive(path, reason, **e.as_payload())

    return {
        "active": True,
        "email": payload["email"],
        "edition": payload.get("edition", "pro"),
        "issued": payload["issued"],
        "license_id": payload["id"],
        "code_version": payload["v"],
        "activated_at": str(stored.get("activated_at") or ""),
        "path": str(path),
        "purchase_url": PURCHASE_URL,
    }


def status(root: str | Path | None = None) -> dict:
    """当前授权状态。**不抛异常**：文件坏了也只是「未激活」。

    缓存只覆盖「读授权文件 + 验签」这半段（贵且几乎不变）。
    试用状态每次现算：它随**时间**变化，文件却不动，进缓存就必然说谎。
    """
    path = license_path(root)
    try:
        st = path.stat()
        key: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = None

    cache_key = str(path)
    with _LOCK:
        cached = _CACHE.get(cache_key)
        license_part = dict(cached[1]) if cached is not None and cached[0] == key else None

    if license_part is None:
        license_part = _read_status(path)
        with _LOCK:
            _CACHE[cache_key] = (key, license_part)

    licensed = bool(license_part.get("active"))
    trial = _trial_status(trial_path(root))
    if licensed:
        # 已购买的人不显示试用天数；移除授权后这里会重新算回剩余天数。
        trial = dict(trial, state="licensed", days_left=0)

    out = dict(license_part)
    out["trial"] = trial
    out["trial_path"] = str(trial_path(root))
    out["ai_allowed"] = licensed or trial["state"] in ("unused", "active")
    return out


def activate(code: str, root: str | Path | None = None) -> dict:
    """验签通过后写盘并返回新状态。失败抛 UserValueError。"""
    verify(code)                     # 先验签，绝不把无效码落盘
    normalized = _clean(code)
    path = license_path(root)
    record = {
        "code": normalized,
        "activated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with _LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                store.backup_file(path)
            store._write_json(path, record)     # 同包私有工具：tmp + replace
        except OSError as e:
            raise _err("license.write_failed", detail=str(e)) from e
        clear_cache()
    return status(root)


def deactivate(root: str | Path | None = None) -> dict:
    """移除本机授权。文件不存在也算成功。"""
    path = license_path(root)
    with _LOCK:
        try:
            if path.exists():
                store.backup_file(path)
                path.unlink()
        except OSError as e:
            raise _err("license.write_failed", detail=str(e)) from e
        clear_cache()
    return status(root)


def require(root: str | Path | None = None) -> dict:
    """AI 功能前置检查：授权有效或试用未到期就放行，否则抛错。

    授权文件本身有问题（损坏 / 码无效 / 码过期）时优先报那个错误 ——
    它比「试用结束」更可操作：用户手上明明有一张码，该去重新激活。
    """
    current = status(root)
    if current.get("ai_allowed"):
        return current
    code = str(current.get("code") or "")
    if code:
        raise _err(code, **(current.get("params") or {}))
    trial = current.get("trial") or {}
    raise _err("license.trial_expired", date=str(trial.get("expires_date") or ""))
