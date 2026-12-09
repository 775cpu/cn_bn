"""保证 Ctrl+C 一定生效的看门狗（Windows）。

背景：Python 的 SIGINT 只能由主线程在字节码边界抛出 KeyboardInterrupt。一旦主线程
卡在 C 调用里（socket.sendall、控制台写入、锁等待…），Ctrl+C 只会置一个待抛标志，进程
表现为「按了完全没反应」——线上就出现过事件循环卡在 chart WS 的 sendall 里 14 分钟、
Ctrl+C 无效只能杀进程的情况。

做法：用 ctypes 注册 SetConsoleCtrlHandler。该系统回调**由系统另起线程执行**，完全不
依赖主线程是否卡死。收到 Ctrl+C 时：
  1) 返回 False，让 Python 自己的 handler 照常抛 KeyboardInterrupt（主线程没卡就能走
     正常的 finally: await tracker.stop() 优雅退出）；
  2) 同时启动看门狗线程，grace 秒后 os._exit()，主线程卡死也一定会退出。
再次按 Ctrl+C 立即退出；关闭控制台窗口 / 注销 / 关机事件直接立即退出。

注意：若控制台开启了 QuickEdit 且当前有文字被选中，Ctrl+C 会被控制台当成「复制」吞掉，
根本不会产生控制事件，此时请用 Ctrl+Break（本模块同样处理）。
"""

import ctypes
import logging
import os
import sys
import threading
import time

if os.name == "nt":
    from ctypes import wintypes

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _HANDLER_TYPE = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    _CTRL_C_EVENT = 0
    _CTRL_BREAK_EVENT = 1
    _CTRL_CLOSE_EVENT = 2
    _CTRL_LOGOFF_EVENT = 5
    _CTRL_SHUTDOWN_EVENT = 6
else:  # 非 Windows：POSIX 下信号会正确打断阻塞调用，无需额外处理
    _HANDLER_TYPE = None

_installed = False
_seen = False
_grace = 3.0
# ctypes 回调必须由 Python 侧持引用，否则会被 GC 回收、系统再回调就崩
_handler_ref = None


def _flush_and_exit(code: int) -> None:
    for stream in (sys.stderr, sys.stdout):
        try:
            stream.flush()
        except Exception:
            pass
    try:
        logging.shutdown()
    except Exception:
        pass
    os._exit(code)


def _watchdog(code: int, grace: float) -> None:
    time.sleep(max(0.0, grace))
    _flush_and_exit(code)


def _on_ctrl_event(event: int) -> bool:
    """系统控制事件回调（运行在系统新建的线程里，与主线程状态无关）。"""
    global _seen
    if event in (_CTRL_CLOSE_EVENT, _CTRL_LOGOFF_EVENT, _CTRL_SHUTDOWN_EVENT) or _seen:
        # 关窗口/注销/关机，或第二次 Ctrl+C：不再等，立即退出
        threading.Thread(target=_flush_and_exit, args=(130,), daemon=True).start()
        return True
    _seen = True
    threading.Thread(target=_watchdog, args=(130, _grace), daemon=True).start()
    return False  # 返回 False，Python 自己的 handler 继续抛 KeyboardInterrupt


def install_hard_interrupt(grace: float = 3.0) -> bool:
    """安装 Ctrl+C 看门狗；grace 秒内进程仍未退出就强制 os._exit(130)。"""
    global _installed, _grace, _handler_ref
    if os.name != "nt" or _installed:
        return False
    _grace = float(grace)
    _handler_ref = _HANDLER_TYPE(_on_ctrl_event)
    # 没有控制台（detached 启动）时注册会失败，此时退回 Python 默认行为
    if not _KERNEL32.SetConsoleCtrlHandler(_handler_ref, True):
        _handler_ref = None
        return False
    _installed = True
    return True
