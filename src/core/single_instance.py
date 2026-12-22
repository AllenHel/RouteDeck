# -*- coding: utf-8 -*-
"""跨平台单实例进程锁工具（Windows 命名互斥体 / 类 Unix 文件锁，L0 纯底座）。"""

from pathlib import Path
import sys
from typing import Optional

_MUTEX_HANDLES: dict[str, object] = {}
_LOCK_FILE_FPS: dict[str, object] = {}


def acquire_single_instance_lock(
    mutex_name: str,
    lock_file: Path,
    is_windows: Optional[bool] = None,
) -> bool:
    """尝试获取单实例独占锁；已存在其他运行实例时返回 False。"""
    use_win = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    if use_win:
        try:
            import ctypes

            handle = ctypes.windll.kernel32.CreateMutexW(None, False, mutex_name)
            last_err = ctypes.windll.kernel32.GetLastError()
            _MUTEX_HANDLES[mutex_name] = handle
            return last_err != 183
        except Exception:
            return True
    try:
        import fcntl

        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fp = lock_file.open("w", encoding="utf-8")
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _LOCK_FILE_FPS[str(lock_file)] = fp
        return True
    except OSError:
        return False
    except Exception:
        return True
