import logging
import queue
from pathlib import Path
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler

# 控制台 handler 只在后台线程里写；事件循环线程写日志时只入队，永远不会被控制台阻塞。
_console_listener = None


class SafeRotatingFileHandler(RotatingFileHandler):
    """轮转失败（如文件被其他进程/编辑器占用）时降级为继续写原文件，不影响主流程。"""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            # doRollover 在 rename 前已关闭 stream，这里重新打开，避免后续日志全部丢失
            if self.stream is None:
                self.stream = self._open()


class DropQueueHandler(QueueHandler):
    """队列满时丢弃记录，保证 enqueue 永不阻塞（控制台被暂停时不能反压业务线程）。"""

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass


def setup_logging(log_dir: str, max_bytes: int = 10 * 1024 * 1024, backup_count: int = 5) -> None:
    global _console_listener
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def file_handler(name: str, level: int = logging.INFO) -> SafeRotatingFileHandler:
        handler = SafeRotatingFileHandler(Path(log_dir) / f"{name}.log", maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        handler.setLevel(level)
        handler.setFormatter(formatter)
        return handler

    # 每个日志文件只允许一个 handler：error.log 由 error logger 与 root 共用同一个实例
    error_handler = file_handler("error", logging.ERROR)
    for name in ("app", "network", "mismatch", "error"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(error_handler if name == "error" else file_handler(name))

    # 控制台输出走“有界队列 + 后台线程”：Windows 控制台在选中文本/暂停输出(Ctrl+S)时
    # 写操作会永久阻塞，之前就在事件循环线程里同步写，直接冻住行情主流程(tick_seconds=1277)。
    # 现在业务线程只入队，队列满则丢弃，绝不反压到事件循环。
    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(formatter)
    console_queue = queue.Queue(maxsize=10000)
    console_router = DropQueueHandler(console_queue)
    console_router.setFormatter(logging.Formatter("%(message)s"))
    if _console_listener is None:
        _console_listener = QueueListener(console_queue, console, respect_handler_level=True)
        _console_listener.start()
    logging.getLogger("app").addHandler(console_router)
    # 文件 handler 先于 QueueHandler：QueueHandler.prepare() 会就地改写 record。
    root.addHandler(error_handler)
    root.addHandler(console_router)


def setup_symbol_mismatch_logging(log_dir: str, symbol: str, max_bytes: int = 10 * 1024 * 1024, backup_count: int = 5) -> logging.Logger:
    logger = logging.getLogger(f"mismatch.{symbol}")
    logger.setLevel(logging.ERROR)
    logger.propagate = False
    if not logger.handlers:
        handler = SafeRotatingFileHandler(Path(log_dir) / f"mismatch_{symbol}.log", maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
    return logger
