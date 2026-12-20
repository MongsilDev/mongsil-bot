"""
서버별 설정과 변경 기록. 이모지 확대 켜고 끄기만 예전 settings.json에 남아 있음
"""
import json
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from utils.logging_config import get_logger
from utils.usage_db import db

logger = get_logger('서버설정')

db.executescript("""
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (guild_id, key)
);
CREATE TABLE IF NOT EXISTS settings_log (
    ts INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    user_id INTEGER,
    user_name TEXT,
    source TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS settings_log_guild ON settings_log (guild_id, ts);
CREATE TABLE IF NOT EXISTS bot_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
""")

DEFAULTS: Dict[str, Any] = {
    'zoom_mode': 'all',
    'zoom_channels': [],
    'command_mode': 'all',
    'command_channels': [],
    'invite_days': 0,
    'join_roles': [],
    'alert_news': 0,
    'alert_patch': 0,
    'alert_esports': 0,
    'alert_event': 0,
    'alert_broadcasts': 0,
    'alert_dev': 0,
    'alert_cut': 0,
    'alert_join': 0,
    'alert_leave': 0,
    'welcome_channel': 0,
    'welcome_text': '',
    'cut_hour': 9,
}
INVITE_DAYS = (0, 1, 3, 7, 30)

# 설정 키, 공식 소식 분류 path, 이름. 공식 사이트 탭 순서
NEWS = [
    ('alert_news', 'news', '새소식'),
    ('alert_patch', 'patchnote', '패치노트'),
    ('alert_esports', 'esports', 'E스포츠'),
    ('alert_event', 'event', '이벤트'),
    ('alert_broadcasts', 'broadcasts', '공식 방송'),
    ('alert_dev', 'dev', '개발 일지'),
]

# 설정 키, 이름, 설명
ALERTS = [(key, name, '') for key, _, name in NEWS] + [
    ('alert_cut', '매일 이터컷', '아시아1 이터니티와 데미갓 컷'),
    ('alert_join', '멤버 입장', ''),
    ('alert_leave', '멤버 퇴장', ''),
]
ALERT_NAMES = {key: name for key, name, _ in ALERTS}
# /설정 카드는 컴포넌트 40개 제한 때문에 입퇴장을 모달 하나로 묶음
MEMBER_KEYS = ('alert_join', 'alert_leave', 'welcome_channel')
CHANNEL_NAMES = {**ALERT_NAMES, 'welcome_channel': '환영 메시지'}


def off_text(key: str) -> str:
    return f"{ALERT_NAMES[key]} 알림: 끔" if key in ALERT_NAMES else f"{CHANNEL_NAMES[key]}: 끔"


def migrate() -> None:
    """점검 공지가 새소식 분류에 있어 점검 알림 채널을 새소식으로, 멤버 입퇴장 채널을 입장과 퇴장으로 나눠 옮김"""
    db.executescript("""
    BEGIN;
    INSERT OR IGNORE INTO guild_settings
        SELECT guild_id, 'alert_news', value FROM guild_settings WHERE key = 'alert_maintenance';
    DELETE FROM guild_settings WHERE key = 'alert_maintenance';
    INSERT OR IGNORE INTO guild_settings
        SELECT guild_id, 'alert_join', value FROM guild_settings WHERE key = 'alert_member';
    INSERT OR IGNORE INTO guild_settings
        SELECT guild_id, 'alert_leave', value FROM guild_settings WHERE key = 'alert_member';
    DELETE FROM guild_settings WHERE key = 'alert_member';
    COMMIT;
    """)


migrate()

# 메시지마다 읽는 값이 있어 전부 메모리에 올려 둠
_cache: Dict[int, Dict[str, Any]] = {}
for _row in db.execute("SELECT guild_id, key, value FROM guild_settings"):
    _cache.setdefault(_row['guild_id'], {})[_row['key']] = json.loads(_row['value'])


def get(guild_id: int, key: str) -> Any:
    return _cache.get(guild_id, {}).get(key, DEFAULTS[key])


def put(guild_id: int, key: str, value: Any) -> bool:
    try:
        if value == DEFAULTS[key]:
            db.execute("DELETE FROM guild_settings WHERE guild_id = ? AND key = ?", (guild_id, key))
            _cache.get(guild_id, {}).pop(key, None)
        else:
            db.execute("INSERT OR REPLACE INTO guild_settings VALUES (?, ?, ?)", (guild_id, key, json.dumps(value)))
            _cache.setdefault(guild_id, {})[key] = value
        return True
    except sqlite3.Error as e:
        logger.warning(f"서버 설정 저장 실패: {guild_id} {key} {e}")
        return False


def guilds_with(key: str) -> List[Tuple[int, Any]]:
    """기본값이 아닌 값을 둔 서버"""
    return [(gid, values[key]) for gid, values in _cache.items() if key in values]


def log(guild_id: int, text: str, user_id: Optional[int] = None, user_name: Optional[str] = None,
        source: str = 'dashboard') -> None:
    """source는 dashboard, discord, bot. bot은 권한이 없어 몽실봇이 스스로 끈 경우"""
    try:
        db.execute("INSERT INTO settings_log VALUES (?, ?, ?, ?, ?, ?)",
                   (int(time.time()), guild_id, user_id, user_name, source, text))
    except sqlite3.Error as e:
        logger.warning(f"설정 변경 기록 실패: {guild_id} {e}")


def history(guild_id: int, limit: int = 15) -> List[sqlite3.Row]:
    try:
        return db.execute("SELECT * FROM settings_log WHERE guild_id = ? ORDER BY ts DESC LIMIT ?",
                          (guild_id, limit)).fetchall()
    except sqlite3.Error:
        return []


def state(key: str, default: Any = None) -> Any:
    row = db.execute("SELECT value FROM bot_state WHERE key = ?", (key,)).fetchone()
    return json.loads(row['value']) if row else default


def set_state(key: str, value: Any) -> bool:
    """알림 중복 방지가 이 저장에 기대므로 실패하면 False를 반환해 전송하지 않게 함"""
    try:
        db.execute("INSERT OR REPLACE INTO bot_state VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))
        return True
    except sqlite3.Error as e:
        logger.error(f"상태 저장 실패: {key} {e}")
        return False


def zoom_allowed(guild_id: int, channel_id: int) -> bool:
    mode = get(guild_id, 'zoom_mode')
    if mode == 'all':
        return True
    return (channel_id in get(guild_id, 'zoom_channels')) == (mode == 'only')


def command_allowed(guild_id: int, channel_id: Optional[int]) -> bool:
    channels = get(guild_id, 'command_channels')
    return get(guild_id, 'command_mode') == 'all' or not channels or channel_id in channels
