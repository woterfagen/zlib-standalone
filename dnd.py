# -*- coding: utf-8 -*-
"""Windows 拖放支持（稳妥版）。

为什么不用 windnd：它用 SetWindowLongPtr 直接替换窗口过程，且在 ctypes 回调里
抛出的任何 Python 异常都会直接终止进程——拖一张图就闪退，正是这个原因。

这里改用 comctl32 的 **SetWindowSubclass**：
- 子类化是「叠加」而不是「替换」，原窗口过程由 DefSubclassProc 自动续接，Tk 不受影响；
- 回调里所有异常就地吞掉并写日志，绝不向进程外抛；
- 全程显式声明 argtypes/restype，避免 64 位下指针被截断。

用法：
    import dnd
    dnd.enable_drop(toplevel, files_callback, log=print)
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

WM_DROPFILES = 0x0233

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
try:
    comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)
except OSError:  # pragma: no cover
    comctl32 = None

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)
SUBCLASSPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                                  wintypes.WPARAM, wintypes.LPARAM,
                                  ctypes.c_size_t, ctypes.c_size_t)

shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT,
                                   wintypes.LPWSTR, wintypes.UINT]
shell32.DragQueryFileW.restype = wintypes.UINT
shell32.DragFinish.argtypes = [wintypes.HANDLE]

# 注意：DefSubclassProc 在 comctl32，不在 user32
if comctl32 is not None:
    comctl32.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT,
                                         wintypes.WPARAM, wintypes.LPARAM]
    comctl32.DefSubclassProc.restype = LRESULT

_subclass_procs: list = []      # 保住回调对象，防止被 GC 后窗口过程变野指针
_hooked: set = set()


def _query_files(hdrop) -> list[str]:
    count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
    names = []
    buf = ctypes.create_unicode_buffer(1024)
    for i in range(count):
        if shell32.DragQueryFileW(hdrop, i, buf, len(buf)):
            names.append(buf.value)
    shell32.DragFinish(hdrop)
    return names


def enable_drop(window, callback, log=None) -> bool:
    """给 Tk 窗口挂上拖放。callback(files: list[str])，在主线程消息循环里被调用。"""
    say = log or (lambda _m: None)
    if os.name != "nt" or comctl32 is None:
        say("拖放仅支持 Windows，且需要 comctl32")
        return False

    try:
        hwnd = int(window.wm_frame(), 16)
    except Exception:
        hwnd = int(window.winfo_id())
    if hwnd in _hooked:
        return True

    shell32.DragAcceptFiles(hwnd, True)

    def _proc(h, msg, wp, lp, _uid, _ref):
        if msg == WM_DROPFILES:
            try:
                files = _query_files(wp)
                if files:
                    try:
                        callback(files)
                    except Exception as exc:      # 回调出错只记录，不杀进程
                        say(f"拖放处理失败：{type(exc).__name__}: {exc}")
            except Exception as exc:
                say(f"取拖放文件失败：{type(exc).__name__}: {exc}")
            return 0
        try:
            return comctl32.DefSubclassProc(h, msg, wp, lp)
        except Exception:
            return 0

    proc = SUBCLASSPROC(_proc)
    comctl32.SetWindowSubclass.argtypes = [wintypes.HWND, SUBCLASSPROC,
                                           ctypes.c_size_t, ctypes.c_size_t]
    comctl32.SetWindowSubclass.restype = wintypes.BOOL
    ok = comctl32.SetWindowSubclass(hwnd, proc, 0x5A4C, 0)
    if not ok:
        say(f"SetWindowSubclass 失败（err={ctypes.get_last_error()}），拖放不可用")
        return False

    _subclass_procs.append(proc)
    _hooked.add(hwnd)
    say("已启用拖放（子类化方式）")
    return True


def disable_drop(window):
    try:
        hwnd = int(window.wm_frame(), 16)
        comctl32.RemoveWindowSubclass(hwnd, _subclass_procs[-1], 0x5A4C)
        _hooked.discard(hwnd)
    except Exception:
        pass
