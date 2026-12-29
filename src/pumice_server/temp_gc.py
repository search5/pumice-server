"""Sweeps expired temporary files: data_dir/tmp and the shared temp folder under data_dir/vaults/
(vault_paths.SHARED_TEMP_DIR). Fallback temp folders inside a vault are swept by its scan. Run
periodically by main.py (in a worker thread, see periodic_sweep)."""

import logging
import os
import time

from .vault_paths import SHARED_TEMP_DIR, TEMP_DIR_MARKER

logger = logging.getLogger(__name__)


def _temp_dirs(data_dir: str):
    yield os.path.join(data_dir, "tmp")  # nothing writes here now: leftovers of older versions only
    yield os.path.join(data_dir, "vaults", SHARED_TEMP_DIR)


def clean_temp_files(data_dir: str, max_age_seconds=3600):
    now = time.time()
    count = 0
    for tmp_dir in _temp_dirs(data_dir):
        if os.path.isdir(tmp_dir):
            count += _clean_dir(tmp_dir, now, max_age_seconds)
    if count > 0:
        logger.info(f"Garbage Collector: Cleaned up {count} expired temporary files.")


def _clean_dir(tmp_dir: str, now: float, max_age_seconds: int) -> int:
    count = 0
    for root, dirs, files in os.walk(tmp_dir):
        for file in files:
            if file == TEMP_DIR_MARKER:
                continue
            file_path = os.path.join(root, file)
            try:
                if now - os.stat(file_path).st_mtime > max_age_seconds:
                    os.remove(file_path)
                    count += 1
            except Exception:
                pass
    return count


def _defer_to_thread(fn, *args):
    from twisted.internet import threads
    return threads.deferToThread(fn, *args)


def periodic_sweep(data_dir: str):
    """The LoopingCall body: the sweep in a worker thread (never on the reactor thread, which
    would stall all traffic meanwhile)."""
    return lambda: _defer_to_thread(clean_temp_files, data_dir)
