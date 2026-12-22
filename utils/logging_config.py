"""
로깅 설정 모듈
"""
import logging
import sys
from pathlib import Path
from typing import Optional
from logging.handlers import RotatingFileHandler

APP_LOGGER = "mongsil-bot"
LOG_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

def setup_logging(log_file: Optional[str]) -> None:
    """콘솔과, log_file이 있으면 파일에도 INFO 이상을 남깁니다."""
    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(log_path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding='utf-8')
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    # urllib3는 sentry-sdk 전송에서 사용
    for name in ('discord', 'aiohttp', 'urllib3'):
        logging.getLogger(name).setLevel(logging.WARNING)

def get_logger(name: Optional[str] = None) -> logging.Logger:
    """mongsil-bot 하위 로거를 반환합니다. 이름이 없으면 최상위 로거입니다."""
    return logging.getLogger(f"{APP_LOGGER}.{name}" if name else APP_LOGGER)
