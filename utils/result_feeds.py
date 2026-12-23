"""
/결과알림을 켠 멤버. 게임 계정은 등록 계정(accounts)을 씀
"""
import sqlite3
import time
from typing import Dict, List, NamedTuple, Optional

from utils import guild_settings
from utils.logging_config import get_logger
from utils.usage_db import db

logger = get_logger('경기 결과')

# 한 사람이 켤 수 있는 채널 수. 모든 서버의 결과를 한 계정씩 차례로 올리므로 필요
MAX_CHANNELS = 20
MODES = {'all': '모든 게임', 'top3': '3위 이내일 때만'}

db.executescript("""
CREATE TABLE IF NOT EXISTS result_feeds (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    mode TEXT NOT NULL,
    since REAL NOT NULL,
    last_game INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (channel_id, user_id)
);
""")


class Feed(NamedTuple):
    guild_id: int
    channel_id: int
    user_id: int
    mode: str
    since: float
    last_game: int
    uid: str
    nickname: str


def get(channel_id: int, user_id: int) -> Optional[str]:
    """올릴 결과의 종류. 꺼져 있으면 None"""
    row = db.execute("SELECT mode FROM result_feeds WHERE channel_id = ? AND user_id = ?", (channel_id, user_id)).fetchone()
    return row['mode'] if row else None


def full(channel_id: int, user_id: int) -> bool:
    """다른 채널에서 이미 한도까지 켠 유저"""
    return db.execute("SELECT COUNT(*) FROM result_feeds WHERE user_id = ? AND channel_id != ?",
                      (user_id, channel_id)).fetchone()[0] >= MAX_CHANNELS


def of_user(user_id: int) -> List[sqlite3.Row]:
    """켜 둔 결과 알림. 관리자가 끈 채널은 뺌"""
    return [r for r in db.execute("SELECT guild_id, channel_id, mode FROM result_feeds WHERE user_id = ? ORDER BY since", (user_id,))
            if r['channel_id'] in guild_settings.result_channels(r['guild_id'])]


def put(guild_id: int, channel_id: int, user_id: int, mode: str) -> bool:
    """켠 뒤에 끝난 게임부터 올림. 종류만 바꾸면 기준 시각은 그대로 둠"""
    try:
        db.execute("INSERT INTO result_feeds (guild_id, channel_id, user_id, mode, since) VALUES (?, ?, ?, ?, ?)"
                   " ON CONFLICT (channel_id, user_id) DO UPDATE SET mode = excluded.mode", (guild_id, channel_id, user_id, mode, time.time()))
        return True
    except sqlite3.Error as e:
        logger.warning(f"결과 알림 저장 실패: {e}")
        return False


def _delete(where: str, *args) -> bool:
    try:
        db.execute(f"DELETE FROM result_feeds WHERE {where}", args)
        return True
    except sqlite3.Error as e:
        logger.warning(f"결과 알림 삭제 실패: {e}")
        return False


def remove(channel_id: int, user_id: int) -> bool:
    return _delete("channel_id = ? AND user_id = ?", channel_id, user_id)


def remove_member(guild_id: int, user_id: int) -> bool:
    return _delete("guild_id = ? AND user_id = ?", guild_id, user_id)


def remove_user(user_id: int) -> bool:
    return _delete("user_id = ?", user_id)


def remove_guild(guild_id: int) -> bool:
    return _delete("guild_id = ?", guild_id)


def prune(guild_id: int) -> bool:
    """관리자가 끈 채널의 등록을 지움"""
    channels = guild_settings.result_channels(guild_id)
    return _delete(f"guild_id = ? AND channel_id NOT IN ({','.join('?' * len(channels))})", guild_id, *channels)


def restart(user_id: int) -> None:
    """등록 계정을 바꾼 경우. 새 계정의 지난 게임을 올리지 않음"""
    try:
        db.execute("UPDATE result_feeds SET since = ? WHERE user_id = ?", (time.time(), user_id))
    except sqlite3.Error as e:
        logger.warning(f"결과 알림 기준 시각 갱신 실패: {e}")


def active() -> Dict[str, List[Feed]]:
    """관리자가 켠 채널에 등록한 멤버. 게임 계정별"""
    found: Dict[str, List[Feed]] = {}
    for row in db.execute("SELECT f.*, a.uid, a.nickname FROM result_feeds f JOIN accounts a USING (user_id)"):
        if row['channel_id'] in guild_settings.result_channels(row['guild_id']):
            found.setdefault(row['uid'], []).append(Feed(**{k: row[k] for k in Feed._fields}))
    return found


def mark(channel_id: int, feeds: List[Feed], game_id: int) -> bool:
    """전송 전에 저장해 재시작해도 같은 결과를 두 번 올리지 않음"""
    try:
        db.executemany("UPDATE result_feeds SET last_game = MAX(last_game, ?) WHERE channel_id = ? AND user_id = ?",
                       [(game_id, channel_id, f.user_id) for f in feeds])
        return True
    except sqlite3.Error as e:
        logger.warning(f"결과 알림 기록 실패: {e}")
        return False


def unmark(channel_id: int, feeds: List[Feed], game_id: int) -> None:
    """전송하지 못한 게임을 다시 올리도록 직전 게임으로 되돌림"""
    try:
        db.executemany("UPDATE result_feeds SET last_game = ? WHERE channel_id = ? AND user_id = ?",
                       [(game_id, channel_id, f.user_id) for f in feeds])
    except sqlite3.Error as e:
        logger.warning(f"결과 알림 되돌리기 실패: {e}")
