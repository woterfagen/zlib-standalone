# -*- coding: utf-8 -*-
"""Z-Library 独立客户端 —— 命令行版（与 GUI 共用 zlib_core）。

用法：
  python cli.py status   --email you@x.com --password ***
  python cli.py search   --email you@x.com --password *** "Dante" --limit 10 --ext pdf
  python cli.py download --email you@x.com --password *** "Dante" --index 0 --dir ./books

也可用 Cookie 凭证（很少被风控）：
  python cli.py status --id 12345678 --key <remix_userkey>
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from zlib_core import ZlibError, connect, domain_candidates

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def _client(a):
    return connect(
        email=a.email or "",
        password=a.password or "",
        remix_userid=a.rid or "",
        remix_userkey=a.key or "",
        domain=a.domain or "",
        proxy=a.proxy or "",
        log=lambda m: print("·", m, file=sys.stderr),
    )


def main(argv=None):
    p = argparse.ArgumentParser(description="Z-Library 独立客户端 CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--email", default="")
        sp.add_argument("--password", default="")
        sp.add_argument("--id", dest="rid", default="", help="remix_userid")
        sp.add_argument("--key", dest="key", default="", help="remix_userkey")
        sp.add_argument("--domain", default="", help="留空自动探测，例如 lexlib.tw")
        sp.add_argument("--proxy", default="", help="例如 http://127.0.0.1:7897")

    sp = sub.add_parser("status", help="登录并查看今日额度")
    common(sp)

    sp = sub.add_parser("search", help="搜索图书")
    common(sp)
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--lang", default="")
    sp.add_argument("--ext", default="")

    sp = sub.add_parser("download", help="搜索并下载指定序号的书")
    common(sp)
    sp.add_argument("query")
    sp.add_argument("--index", type=int, default=0, help="0-based 结果序号")
    sp.add_argument("--dir", dest="save_dir", default="books")
    sp.add_argument("--lang", default="")
    sp.add_argument("--ext", default="")

    sp = sub.add_parser("domains", help="探测镜像存活")
    sp.add_argument("--proxy", default="")

    a = p.parse_args(argv)
    try:
        if a.cmd == "domains":
            for d in domain_candidates():
                from zlib_core import probe_domain

                print(f"{'✓' if probe_domain(d, a.proxy) else '✗'} {d}")
            return 0

        client = _client(a)
        try:
            if a.cmd == "status":
                print(json.dumps(client.get_status(), ensure_ascii=False, indent=2))
                return 0

            if a.cmd == "search":
                books = client.search(a.query, limit=a.limit,
                                      language=a.lang, extension=a.ext)
                for i, b in enumerate(books):
                    print(f"[{i}] {b.get('title')} — {b.get('author')} "
                          f"({b.get('year')}, {b.get('extension')}, "
                          f"{b.get('filesizeString')})  id={b.get('id')}")
                return 0

            if a.cmd == "download":
                books = client.search(a.query, limit=max(a.index + 1, 1),
                                      language=a.lang, extension=a.ext)
                if a.index >= len(books):
                    print(f"结果不足：只有 {len(books)} 本", file=sys.stderr)
                    return 2

                def cb(done, total):
                    pct = f"{done*100/total:5.1f}%" if total else "  ..."
                    print(f"\r  {pct} {done/1048576:.1f}MB", end="", file=sys.stderr)

                info = client.download_to(books[a.index], a.save_dir, progress=cb)
                print("\r" + json.dumps(info, ensure_ascii=False, indent=2))
                return 0
        finally:
            client.close()
    except ZlibError as e:
        print(f"错误：{e}", file=sys.stderr)
        if e.detail:
            print(f"详情：{e.detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
