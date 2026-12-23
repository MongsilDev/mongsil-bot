"""
조회에 성공한 닉네임. 본인의 자동 완성에만 씀
"""
import sqlite3
import time
from typing import List

from utils.logging_config import get_logger
from utils.suggest import fold
from utils.usage_db import db

logger = get_logger('조회 닉네임')

KEEP = 20

db.executescript("""
CREATE TABLE IF NOT EXISTS lookups (
    user_id INTEGER NOT NULL,
    nickname TEXT NOT NULL COLLATE NOCASE,
    ts REAL NOT NULL,
    PRIMARY KEY (user_id, nickname)
);
""")


def add(user_id: int, nickname: str) -> None:
    try:
        db.execute("INSERT OR REPLACE INTO lookups VALUES (?, ?, ?)", (user_id, nickname, time.time()))
        db.execute("DELETE FROM lookups WHERE user_id = ? AND nickname NOT IN"
                   " (SELECT nickname FROM lookups WHERE user_id = ? ORDER BY ts DESC LIMIT ?)", (user_id, user_id, KEEP))
    except sqlite3.Error as e:
        logger.warning(f"조회 닉네임 저장 실패: {e}")


def names(user_id: int) -> List[str]:
    """최근에 조회한 순서"""
    try:
        return [r['nickname'] for r in db.execute("SELECT nickname FROM lookups WHERE user_id = ? ORDER BY ts DESC", (user_id,))]
    except sqlite3.Error as e:
        logger.warning(f"조회 닉네임 읽기 실패: {e}")
        return []


def search(user_id: int, text: str) -> List[str]:
    """앞부분이 맞는 닉네임, 중간이 맞는 닉네임 순서"""
    query = fold(text)
    found = [(fold(n).find(query), n) for n in names(user_id)]
    return [n for at, n in sorted(found, key=lambda f: f[0] > 0) if at >= 0]


def forget(user_id: int, nickname: str) -> None:
    try:
        db.execute("DELETE FROM lookups WHERE user_id = ? AND nickname = ?", (user_id, nickname))
    except sqlite3.Error as e:
        logger.warning(f"조회 닉네임 삭제 실패: {e}")


def clear(user_id: int) -> bool:
    try:
        db.execute("DELETE FROM lookups WHERE user_id = ?", (user_id,))
        return True
    except sqlite3.Error as e:
        logger.warning(f"조회 닉네임 지우기 실패: {e}")
        return False
