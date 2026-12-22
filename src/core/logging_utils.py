# -*- coding: utf-8 -*-
"""线程安全的运维日志追加与自动截断轮转工具（L0 纯底座）。"""

from datetime import datetime
from pathlib import Path
import threading

_LOG_LOCK = threading.Lock()


def append_log_to_file(
    log_file: Path,
    message: str,
    max_bytes: int = 1_000_000,
    keep_lines: int = 2000,
) -> None:
    """线程安全地追加一条脱敏运维日志，并在超过体积上限时保留末尾若干行。"""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {message}\n"
    with _LOG_LOCK:
        try:
            if log_file.exists() and log_file.stat().st_size > max_bytes:
                lines = log_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                log_file.write_text("\n".join(lines[-keep_lines:]) + "\n", encoding="utf-8")
            with log_file.open("a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass
