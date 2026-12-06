import logging
from pathlib import Path
from logging.handlers import RotatingFileHandler


class SafeRotatingFileHandler(RotatingFileHandler):
    """轮转失败（如文件被其他进程/编辑器占用）时降级为继续写原文件，不影响主流程。"""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            # doRollover 在 rename 前已关闭 stream，这里重新打开，避免后续日志全部丢失
            if self.stream is None:
                self.stream = self._open()


def setup_logging(log_dir: str, max_bytes: int = 10 * 1024 * 1024, backup_count: int = 5) -> None:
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

    console = logging.StreamHandler()
    console.setLevel(logging.INFO)
    console.setFormatter(formatter)
    logging.getLogger("app").addHandler(console)
    root.addHandler(console)
    root.addHandler(error_handler)


def setup_symbol_mismatch_logging(log_dir: str, symbol: str, max_bytes: int = 10 * 1024 * 1024, backup_count: int = 5) -> logging.Logger:
    logger = logging.getLogger(f"mismatch.{symbol}")
    logger.setLevel(logging.ERROR)
    logger.propagate = False
    if not logger.handlers:
        handler = SafeRotatingFileHandler(Path(log_dir) / f"mismatch_{symbol}.log", maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
    return logger
