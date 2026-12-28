"""远程图片下载的 SSRF 防护测试。

只测纯函数和 DNS 判定，不联网：
· 字面量内网 / 回环 / 链路本地必须拒绝；
· 域名解析结果里只要有一个内网地址就拒绝（防止域名指向 127.0.0.1）；
· 非 http/https、带用户名密码的 URL 一律拒绝。

直接跑：

    D:\\Myapps\\Python.3.14.6\\python.exe tests\\test_remoteimg.py
"""

from __future__ import annotations

import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from book import remoteimg as ri  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "  OK  " if cond else " FAIL "
    print(f"[{mark}] {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        failures.append(label)


_FAKE_DNS = {
    "good.test": ["93.184.216.34"],
    "bad.test": ["127.0.0.1"],
    "mixed.test": ["93.184.216.34", "10.0.0.7"],
    "meta.test": ["169.254.169.254"],
    "v6bad.test": ["::1"],
    "v6good.test": ["2001:4860:4860::8888"],
}


def _install_fake_dns():
    original = ri.socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        ips = _FAKE_DNS.get(host)
        if ips is None:
            raise socket.gaierror("unknown host")
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET,
             socket.SOCK_STREAM, 6, "", (ip, port or 0))
            for ip in ips
        ]

    ri.socket.getaddrinfo = fake
    return original


def test_literal_ips() -> None:
    print("\n-- 1. IP 字面量 --")
    for host, ok in [
        ("127.0.0.1", False), ("10.0.0.1", False), ("192.168.1.5", False),
        ("172.16.0.1", False), ("169.254.169.254", False),
        ("::1", False), ("fe80::1", False),
        ("8.8.8.8", True), ("93.184.216.34", True),
        ("2001:4860:4860::8888", True),
        ("::ffff:127.0.0.1", False),
    ]:
        got = ri._is_public_host(host)
        check(got is ok, f"{host} → {'公网' if ok else '拒绝'}", str(got))


def test_dns_resolution() -> None:
    print("\n-- 2. 域名解析结果（防 DNS 指向内网） --")
    original = _install_fake_dns()
    try:
        check(ri._is_public_host("good.test"), "解析到公网 → 允许")
        check(not ri._is_public_host("bad.test"), "解析到 127.0.0.1 → 拒绝")
        check(not ri._is_public_host("meta.test"),
              "解析到 169.254.169.254 → 拒绝")
        check(not ri._is_public_host("mixed.test"),
              "公网 + 内网混合 → 整体拒绝")
        check(not ri._is_public_host("v6bad.test"), "解析到 ::1 → 拒绝")
        check(ri._is_public_host("v6good.test"), "解析到公网 IPv6 → 允许")
        check(not ri._is_public_host("missing.test"), "解析失败 → 拒绝")
    finally:
        ri.socket.getaddrinfo = original


def test_urls() -> None:
    print("\n-- 3. URL 形状 --")
    original = _install_fake_dns()
    try:
        check(ri._is_public_url("https://good.test/a.png"), "https 公网 → 允许")
        check(ri._is_public_url("http://good.test:8080/a.png"),
              "http 自定义端口公网 → 允许")
        for url in [
            "http://127.0.0.1/a.png",
            "http://bad.test/a.png",
            "ftp://good.test/a.png",
            "file:///etc/passwd",
            "http://user:pass@good.test/a.png",
            "http:///a.png",
        ]:
            check(not ri._is_public_url(url), f"{url} → 拒绝")
    finally:
        ri.socket.getaddrinfo = original


def main() -> int:
    test_literal_ips()
    test_dns_resolution()
    test_urls()

    print("\n" + ("[ OK ] 全部通过" if not failures
                  else f"[FAIL] {len(failures)} 项失败"))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
