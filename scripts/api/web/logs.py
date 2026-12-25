"""Журнал API: настройка и чтение хвоста."""

import logging
import os
import sys
import logging.handlers
from typing import List

import config


# Absolute path of the log file, derived from the configurable log directory.
LOG_FILE = os.path.join(config.LOG_DIR, "redpen-api.log")

#: Предел на файл лога и число хранимых предыдущих файлов. Итого не больше
#: LOG_MAX_BYTES * (LOG_BACKUP_COUNT + 1).
LOG_MAX_BYTES = 20 * 1024 * 1024
LOG_BACKUP_COUNT = 3


def setup_logger() -> logging.Logger:
    logger = logging.getLogger("redpen.api")
    if not logger.handlers:
        # Ensure logs directory exists (configurable so the service runs and can
        # be tested outside the container where /app is read-only)
        logs_dir = config.LOG_DIR
        os.makedirs(logs_dir, exist_ok=True)
        
        # Console handler (stdout)
        console_handler = logging.StreamHandler(sys.stdout)
        console_fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", "%Y-%m-%dT%H:%M:%S%z")
        console_handler.setFormatter(console_fmt)
        logger.addHandler(console_handler)
        
        # File handler (logs/redpen-api.log).
        #
        # Ротация обязательна, и по причине из этой же работы: лог лежит не в
        # томе, а в слое контейнера, то есть занимает диск хоста, и ничто его
        # не чистит. Обычный FileHandler рос вечно — а под заливом растёт
        # ровно так же быстро, как идёт залив.
        file_handler = logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8")
        file_fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s", "%Y-%m-%dT%H:%M:%S%z")
        file_handler.setFormatter(file_fmt)
        logger.addHandler(file_handler)
        
        logger.propagate = False
    
    # Set level from config
    level = getattr(logging, (config.LOG_LEVEL or "INFO").upper(), logging.INFO)
    logger.setLevel(level)
    return logger


def parse_log_line(line: str) -> dict:
    """Parse log line into structured data"""
    try:
        parts = line.strip().split(" | ")
        if len(parts) >= 3:
            return {
                "timestamp": parts[0],
                "level": parts[1],
                "message": " | ".join(parts[2:])
            }
        elif len(parts) >= 2:
            return {
                "timestamp": parts[0],
                "level": "INFO",
                "message": " | ".join(parts[1:])
            }
        else:
            return {
                "timestamp": "",
                "level": "UNKNOWN",
                "message": line.strip()
            }
    except Exception:
        return {
            "timestamp": "",
            "level": "ERROR",
            "message": line.strip()
        }


def tail_lines(path: str, count: int) -> List[str]:
    """Последние `count` строк файла, не читая его целиком.

    Файл читается с конца кусками, пока не наберётся нужное число переводов
    строки. Прежняя версия делала `readlines()` ради последней сотни строк —
    то есть держала в памяти весь лог."""
    if not os.path.exists(path) or count <= 0:
        return []
    chunk = 64 * 1024
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        data = b""
        while end > 0 and data.count(b"\n") <= count:
            step = min(chunk, end)
            end -= step
            f.seek(end)
            data = f.read(step) + data
    text = data.decode("utf-8", errors="replace")
    return text.splitlines()[-count:]
