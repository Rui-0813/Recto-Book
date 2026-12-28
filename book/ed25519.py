"""纯 Python Ed25519（RFC 8032）—— 只为授权码签名 / 验签。

为什么不用 cryptography / PyNaCl
--------------------------------
项目从第一天起就是**零第三方依赖**，安装包只有 26 MB。为了「激活时验一次
签名」而引入一个 crypto 轮子，会把安装包、构建链路和杀软误报面都拖重。
这里实现的是 RFC 8032 的参考算法（扩展坐标版），只做 Ed25519：

- 不做别的曲线、算法或密钥交换；
- **不是常数时间**。授权码验签只在本机跑，输入是用户自己粘贴的文本，
  不存在网络旁路攻击面；将来若要做在线验签服务，应换成熟库。

接口
----
    public_key(seed)            -> 32 字节公钥
    sign(seed, message)         -> 64 字节签名
    verify(public_key, message, signature) -> bool

``seed`` 是 RFC 8032 的 32 字节私钥种子（不是 64 字节的扩展私钥）。
"""

from __future__ import annotations

import hashlib

#: 素域 2^255 - 19
_P = 2**255 - 19

#: 基点的阶（L）
_Q = 2**252 + 27742317777372353535851937790883648493

#: 曲线参数 -121665/121666
_D = -121665 * pow(121666, _P - 2, _P) % _P

#: 2*d 预先算好，点加里每轮都要用
_D2 = 2 * _D % _P

#: sqrt(-1)，用于从 y 恢复 x 时选对分支
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)

#: 扩展扭曲爱德华坐标 (X, Y, Z, T)，满足 x = X/Z、y = Y/Z、x*y = T/Z。
_Point = tuple[int, int, int, int]

#: 单位元 (0, 1)
_IDENTITY: _Point = (0, 1, 1, 0)


def _recover_x(y: int, sign: int) -> int:
    """由 y 和 x 的最低位恢复 x；不存在时抛 ValueError。"""
    if y >= _P:
        raise ValueError("y 超出域范围")
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        if sign:
            raise ValueError("x = 0 时符号位必须为 0")
        return 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        raise ValueError("该 y 不在曲线上")
    if (x & 1) != sign:
        x = _P - x
    return x


def _base_point() -> _Point:
    """基点 B：y = 4/5，x 取偶分支。"""
    y = 4 * pow(5, _P - 2, _P) % _P
    x = _recover_x(y, 0)
    return (x, y, 1, x * y % _P)


_BASE = _base_point()


def _add(p: _Point, q: _Point) -> _Point:
    """扩展坐标下的点加（a = -1 的 twisted Edwards 公式）。"""
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * _D2 * t2 % _P
    d = 2 * z1 * z2 % _P
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _double(p: _Point) -> _Point:
    x, y, z, _t = p
    a = x * x % _P
    b = y * y % _P
    c = 2 * z * z % _P
    d = -a
    e = ((x + y) * (x + y) - a - b) % _P
    g = (d + b) % _P
    f = (g - c) % _P
    h = (d - b) % _P
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(point: _Point, scalar: int) -> _Point:
    """标量乘：double-and-add，从低位往高位扫。"""
    result = _IDENTITY
    while scalar > 0:
        if scalar & 1:
            result = _add(result, point)
        point = _double(point)
        scalar >>= 1
    return result


def _encode(point: _Point) -> bytes:
    """点压缩：32 字节 little-endian y，最高位放 x 的最低位。"""
    x, y, z, _t = point
    zinv = pow(z, _P - 2, _P)
    x = x * zinv % _P
    y = y * zinv % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode(data: bytes) -> _Point:
    """点解压；非法输入抛 ValueError。"""
    if len(data) != 32:
        raise ValueError("点编码必须是 32 字节")
    value = int.from_bytes(data, "little")
    sign = value >> 255
    y = value & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    return (x, y, 1, x * y % _P)


def _clamp(seed: bytes) -> tuple[int, bytes]:
    """把种子展开成 (标量 a, 前缀)。"""
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


def public_key(seed: bytes) -> bytes:
    """由 32 字节种子算公钥。"""
    if len(seed) != 32:
        raise ValueError("seed 必须是 32 字节")
    a, _prefix = _clamp(seed)
    return _encode(_mul(_BASE, a))


def sign(seed: bytes, message: bytes) -> bytes:
    """对消息签名，返回 64 字节签名。"""
    if len(seed) != 32:
        raise ValueError("seed 必须是 32 字节")
    a, prefix = _clamp(seed)
    public = _encode(_mul(_BASE, a))

    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _Q
    r_point = _encode(_mul(_BASE, r))
    k = int.from_bytes(
        hashlib.sha512(r_point + public + message).digest(), "little") % _Q
    s = (r + k * a) % _Q
    return r_point + s.to_bytes(32, "little")


def verify(public: bytes, message: bytes, signature: bytes) -> bool:
    """验证签名。任何格式问题都返回 False，不抛异常。"""
    if len(public) != 32 or len(signature) != 64:
        return False
    try:
        a_point = _decode(public)
        r_point = _decode(signature[:32])
    except ValueError:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _Q:                     # 拒绝可塑性签名
        return False
    k = int.from_bytes(
        hashlib.sha512(signature[:32] + public + message).digest(), "little") % _Q
    # 比较前必须归一化：投影坐标的元组相等不代表同一个点。
    return _encode(_mul(_BASE, s)) == _encode(_add(r_point, _mul(a_point, k)))
