# -*- coding: utf-8 -*-
"""封面抓取与缓存：下载 -> 按需缩放 -> 供界面显示缩略图/大图。

实战要点（本机实测）：
- 搜索结果里的 ``cover`` 常指向 ``s3proxy-alp2-covers.cdn-zlib.sk``，该主机在国内网络
  会 **Read timeout**（同一路径在 ``covers.zlib.bz`` 上 200/24KB/1.9s 就回来了）。
  所以这里做「主机名回退」：原主机失败就换成 ``covers.<当前镜像域名>`` 再试，
  成功的主机记在进程内，后续直接复用，避免每次 20 秒超时。
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from urllib.parse import urlparse

from PIL import Image

CACHE_DIR = os.path.join(tempfile.gettempdir(), "zlib-covers")
_UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "image/avif,image/webp,image/png,image/jpeg,*/*",
}
# 已知可用的封面备用主机（会优先按当前镜像域名推导 covers.<domain>）
FALLBACK_HOSTS = ("covers.zlib.bz", "covers.z-lib.gs", "covers.z-library.sk")
_good_host: str | None = None
_bad_hosts: set[str] = set()


def _cache_path(url: str) -> str:
    os.makedirs(CACHE_DIR, exist_ok=True)
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()
    return os.path.join(CACHE_DIR, digest + ".img")


def host_candidates(url: str, domain: str = "") -> list[str]:
    """同一张封面的候选 URL，按“最可能通”排序。

    实测：结果里的 ``s3proxy-alp2-covers.cdn-zlib.sk`` 在本网络必超时，
    而 ``covers.<当前镜像域名>`` 立刻 200。所以把推导出来的主机放前面，
    原始主机放最后兜底（别的网络环境下原始主机才是对的）。
    """
    parsed = urlparse(url)
    path = parsed.path + (("?" + parsed.query) if parsed.query else "")
    scheme = parsed.scheme or "https"
    hosts: list[str] = []
    if _good_host:
        hosts.append(_good_host)
    if domain:
        hosts.append(f"covers.{domain.strip().strip('/')}")
    hosts.extend(FALLBACK_HOSTS)
    if parsed.netloc:
        hosts.append(parsed.netloc)
    seen, out = set(), []
    for h in hosts:
        h = (h or "").strip()
        if h and h not in seen and h not in _bad_hosts:
            seen.add(h)
            out.append(f"{scheme}://{h}{path}")
    return out


def fetch(url: str, session=None, domain: str = "", timeout: float = 5.0) -> str:
    """下载封面到本地缓存（命中缓存直接返回）。失败抛最后一层的异常。"""
    global _good_host
    if not url:
        raise ValueError("empty url")
    path = _cache_path(url)
    if os.path.exists(path) and os.path.getsize(path) > 512:
        return path

    last_err: Exception | None = None
    for candidate in host_candidates(url, domain):
        host = urlparse(candidate).netloc
        try:
            if session is not None:
                r = session.get(candidate, timeout=timeout, headers=_UA)
            else:
                import requests

                r = requests.get(candidate, timeout=timeout, headers=_UA)
            if r.status_code != 200 or not r.content:
                raise IOError(f"HTTP {r.status_code}")
            tmp = path + ".part"
            with open(tmp, "wb") as f:
                f.write(r.content)
            os.replace(tmp, path)
            _good_host = host
            return path
        except Exception as e:  # 换下一个主机
            last_err = e
            if isinstance(e, (TimeoutError,)) or "timed out" in str(e):
                _bad_hosts.add(host)   # 本次运行别再试它，省 5 秒/张
            continue
    raise last_err or IOError("封面下载失败")


def open_thumb(path: str, height: int = 46) -> Image.Image:
    """按高度等比缩放，返回 PIL Image（调用方在主线程转 ImageTk）。"""
    img = Image.open(path)
    img.load()
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")
    w, h = img.size
    if h <= 0:
        raise ValueError("bad image")
    width = max(1, int(w * height / h))
    return img.resize((width, height), Image.LANCZOS)


def open_poster(path: str, box: tuple[int, int] = (168, 232)) -> Image.Image:
    """详情区大图：等比缩进 box，不放大。"""
    img = Image.open(path)
    img.load()
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGB")
    img.thumbnail(box, Image.LANCZOS)
    return img
