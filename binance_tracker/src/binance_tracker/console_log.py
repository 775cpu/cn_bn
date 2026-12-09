"""非阻塞控制台输出（替代已废弃的本地 rpc.py 里的 async_print）。

背景：Windows 控制台在「选中文本 / Ctrl+S 暂停输出」时，写操作会一直阻塞到用户
取消为止。任何在事件循环线程或 RPC 请求线程里同步 print 的代码，都会连带把行情
主流程冻死（线上出现过 tick_seconds=1277 的整段停摆）。这里统一改成
「有界队列 + 后台线程」：调用方只入队，队列满直接丢弃，永不阻塞调用方。
"""

import queue
import sys
import threading

_CONSOLE_QUEUE = queue.Queue(maxsize=2000)
_CONSOLE_THREAD = None
# 固定用导入时的 stdout：执行器会在执行期间把 sys.stdout 临时换成 StringIO，
# 后台线程若跟着用当前的 sys.stdout，日志就会混进别人的 RPC 响应里。
_REAL_STDOUT = sys.stdout


def _console_writer() -> None:
    while True:
        line = _CONSOLE_QUEUE.get()
        if line is None:
            return
        try:
            print(line, file=_REAL_STDOUT, flush=True)
        except Exception:
            pass


def async_print(line) -> None:
    """非阻塞地往控制台写一行；控制台卡住时只会阻塞后台线程。"""
    global _CONSOLE_THREAD
    try:
        if _CONSOLE_THREAD is None or not _CONSOLE_THREAD.is_alive():
            _CONSOLE_THREAD = threading.Thread(target=_console_writer, name="console-log", daemon=True)
            _CONSOLE_THREAD.start()
        _CONSOLE_QUEUE.put_nowait(line)
    except Exception:
        pass
