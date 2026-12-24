import io
import sqlite3
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest import mock

import helpers  # noqa: F401
from PIL import Image

from commands import info
from utils import cards, guild_settings, visual

GUILD = 77
FACTS = [(name, value) for name, value in zip('가나다라마바사아자', ['1,234개'] * 9)]


def guild(days):
    return NS(id=GUILD, name='새벽반', member_count=12, icon=None, me=NS(joined_at=datetime.now(timezone.utc) - timedelta(days=days)))


class InfoTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE command_log (ts INTEGER, guild_id INTEGER, command TEXT)")
        for patcher in (mock.patch.object(info.usage_db, 'db', self.db), mock.patch.dict(guild_settings._cache, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.db.close)

    def use(self, days_ago, command='랭크', times=1, guild_id=GUILD):
        self.db.executemany("INSERT INTO command_log VALUES (?, ?, ?)",
                            [(int(time.time()) - days_ago * 86400, guild_id, command)] * times)

    def test_thirty_days_include_quiet_days(self):
        self.use(29, times=2)
        self.use(0, '플탐', 3)
        self.use(30, times=9)
        self.use(0, times=9, guild_id=1)
        usage = info.guild_usage(guild(200))
        self.assertEqual(list(usage.days), [2] + [0] * 28 + [3])
        self.assertEqual(list(usage.top), [('플탐', 3), ('랭크', 2)])

    def test_recent_guild_starts_at_join(self):
        self.use(0)
        self.assertEqual(len(info.guild_usage(guild(12)).days), 13)
        self.assertEqual(len(info.guild_usage(guild(1)).days), 7)
        # 다시 추가한 서버는 전에 남은 기록부터
        self.use(20)
        self.assertEqual(len(info.guild_usage(guild(1)).days), 21)

    def test_today_separates_total_and_top_command(self):
        self.assertEqual(info.today_usage(), '0회')
        self.use(0, times=80)
        self.assertEqual(info.today_usage(), '/랭크 80회')
        self.use(0, '동접', 19)
        self.assertEqual(info.today_usage(), '99회 중 /랭크 80회')

    def test_no_usage_has_no_graph(self):
        self.assertEqual(list(info.guild_usage(guild(200)).days), [])

    def test_member_logs_are_not_listed(self):
        guild_settings._cache[GUILD] = {'alert_join': 1, 'alert_leave': 1, 'invite_days': 7, 'alert_patch': 1, 'zoom_on': False}
        self.assertEqual(info.enabled_features(GUILD), ['패치노트'])

    def test_card_fits_desktop_gallery(self):
        features = [name for _, name in guild_settings.ALERTS] + ['경기 결과', '이모지 확대 12,345회', '환영 메시지', '입장 역할']
        usage = cards.Usage([0] * 29 + [1200], '11/25', [('이터컷', 9999)] * 5, features)
        for picked in (usage, usage._replace(days=[1] * 7, top=[('랭크', 7)], features=[]), usage._replace(days=[], top=[]), None):
            image = Image.open(io.BytesIO(cards.info_card('이터널리턴 새벽에만 모이는 아주 긴 이름의 서버', '멤버 1명', None, FACTS, picked)))
            self.assertEqual(image.width, 2160)
            self.assertLessEqual(image.height, 1374)

    async def test_text_when_drawing_fails(self):
        self.use(0)
        client = NS(latency=float('nan'), uptime=None, guilds=[], user=None)
        with mock.patch.object(cards, 'render', mock.AsyncMock(return_value=None)):
            view = await info.create_bot_info_layout(client, guild(200))
        text = view.children[0].children[0].content
        self.assertEqual(visual.attached(view), {})
        for part in ('새벽반', '명령어 **1**회', '/랭크 1회', '이모지 확대', '핑 0ms'):
            self.assertIn(part, text)
