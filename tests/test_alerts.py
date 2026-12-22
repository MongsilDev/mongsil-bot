import asyncio
import json
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import helpers  # noqa: F401

import discord

from commands import alerts, settings
from utils import guild_settings
from utils.usage_db import db

GUILD = 1


def article(aid, title='새 글', created=None):
    created = created or datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    return {'id': aid, 'category_id': 27, 'thumbnail_url': f'https://example.com/{aid}.png', 'created_at': created,
            'i18ns': {'ko_KR': {'title': title}}, 'url': f'https://example.com/posts/{aid}'}


def make_alerts():
    cog = alerts.Alerts.__new__(alerts.Alerts)
    cog.client, cog._failures = None, {}
    cog._cut_view = cog._cut_key = None
    cog._cut_tries = {}
    cog.deliver = mock.AsyncMock(return_value=0)
    return cog


def clear():
    db.execute("DELETE FROM guild_settings")
    db.execute("DELETE FROM bot_state")
    db.execute("DELETE FROM command_log")
    guild_settings._cache.clear()


class MigrateTest(unittest.TestCase):
    def setUp(self):
        clear()

    def test_moves_maintenance_to_news(self):
        db.execute("INSERT INTO guild_settings VALUES (?, 'alert_maintenance', ?)", (GUILD, json.dumps(11)))
        db.execute("INSERT INTO guild_settings VALUES (?, 'alert_maintenance', ?)", (2, json.dumps(21)))
        db.execute("INSERT INTO guild_settings VALUES (?, 'alert_news', ?)", (2, json.dumps(22)))
        guild_settings.migrate()
        rows = {(r['guild_id'], r['key']): json.loads(r['value']) for r in db.execute("SELECT * FROM guild_settings")}
        self.assertEqual(rows, {(GUILD, 'alert_news'): 11, (2, 'alert_news'): 22})
        # 한 번 더 돌아도 끈 새소식 알림이 되살아나지 않음
        db.execute("DELETE FROM guild_settings WHERE guild_id = ?", (GUILD,))
        guild_settings.migrate()
        self.assertIsNone(db.execute("SELECT 1 FROM guild_settings WHERE guild_id = ?", (GUILD,)).fetchone())

    def test_rows(self):
        self.assertEqual([name for _, name, _ in guild_settings.ALERTS],
                         ['새소식', '패치노트', 'E스포츠', '이벤트', '공식 방송', '개발 일지', '매일 이터컷', '멤버 입장', '멤버 퇴장'])
        self.assertNotIn('alert_maintenance', guild_settings.DEFAULTS)


class CheckTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear()

    async def check(self, cog, key, path, name, articles):
        with mock.patch.object(alerts.api_client, 'get', mock.AsyncMock(return_value={'articles': articles})) as get:
            await cog.check_category(key, path, name)
            await cog.send_queue()
        self.assertIn(f'category={path}&', get.call_args.args[0])

    async def test_first_check_only_records(self):
        cog = make_alerts()
        await self.check(cog, 'alert_event', 'event', '이벤트', [article(2), article(1)])
        cog.deliver.assert_not_called()
        self.assertEqual(guild_settings.state('seen_event'), [2, 1])

    async def test_sends_only_new(self):
        guild_settings.put(GUILD, 'alert_esports', 300)
        cog = make_alerts()
        await self.check(cog, 'alert_esports', 'esports', 'E스포츠', [article(1)])
        await self.check(cog, 'alert_esports', 'esports', 'E스포츠', [article(3), article(2, ''), article(1)])
        self.assertEqual(cog.deliver.await_count, 1)
        key, make, only, _ = cog.deliver.await_args.args
        self.assertEqual(only, {GUILD})
        self.assertEqual(key, 'alert_esports')
        view = make()
        self.assertEqual(helpers.text_of(view), '### 새 글')
        button = next(i for i in view.walk_children() if isinstance(i, discord.ui.Button))
        self.assertEqual((button.label, button.url), ('E스포츠', 'https://example.com/posts/3'))
        self.assertEqual(guild_settings.state('seen_esports'), [3, 2, 1])
        # 빈 제목 글은 기록만 하고 다시 보지 않음
        await self.check(cog, 'alert_esports', 'esports', 'E스포츠', [article(3), article(2, ''), article(1)])
        self.assertEqual(cog.deliver.await_count, 1)

    async def test_patch_keeps_old_state(self):
        guild_settings.set_state('seen_patches', [1])
        guild_settings.put(GUILD, 'alert_patch', 300)
        cog = make_alerts()
        await self.check(cog, 'alert_patch', 'patchnote', '패치노트', [article(2), article(1)])
        self.assertEqual(cog.deliver.await_count, 1)
        self.assertEqual(guild_settings.state('seen_patches'), [2, 1])

    async def test_old_article_not_sent(self):
        guild_settings.set_state('seen_news', [1])
        guild_settings.put(GUILD, 'alert_news', 300)
        cog = make_alerts()
        await self.check(cog, 'alert_news', 'news', '새소식', [article(2, created='2020-01-01T00:00:00Z'), article(1)])
        cog.deliver.assert_not_called()

    async def test_watch_news_checks_all(self):
        cog = make_alerts()
        cog.check_category = mock.AsyncMock(side_effect=[None, RuntimeError('형식 바뀜'), None, None, None, None])
        await cog.watch_news.coro(cog)
        self.assertEqual([c.args[1] for c in cog.check_category.await_args_list],
                         ['news', 'patchnote', 'esports', 'event', 'broadcasts', 'dev'])
        self.assertEqual(cog._failures['패치노트'], 1)
        self.assertEqual(cog._failures['새소식'], 0)


class DeliverTest(unittest.IsolatedAsyncioTestCase):
    """일시 오류와 재시작 뒤에도 남은 서버만 이어서 받는지 확인"""
    def setUp(self):
        clear()
        self.guilds = {}
        for gid in (1, 2, 3):
            guild = helpers.FakeGuild(gid)
            channel = helpers.FakeChannel(gid * 100, guild)
            guild.get_channel = {channel.id: channel}.get
            guild.unavailable = False
            guild.channel = channel
            self.guilds[gid] = guild
            for key in ('alert_event', 'alert_cut'):
                guild_settings.put(gid, key, channel.id)
        for patcher in (mock.patch.object(discord, 'TextChannel', helpers.FakeChannel),
                        mock.patch.object(alerts.asyncio, 'sleep', mock.AsyncMock())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cog(self):
        cog = make_alerts()
        del cog.deliver
        cog.client = SimpleNamespace(get_guild=self.guilds.get)
        return cog

    def sent(self):
        return [len(g.channel.sent) for g in self.guilds.values()]

    async def queue(self, *articles):
        guild_settings.set_state('seen_event', [1])
        cog = self.cog()
        with mock.patch.object(alerts.api_client, 'get', mock.AsyncMock(return_value={'articles': list(articles)})):
            await cog.check_category('alert_event', 'event', '이벤트')
        return cog

    async def test_temporary_failure_retried_only_there(self):
        cog = await self.queue(article(2), article(1))
        send = self.guilds[2].channel.send
        self.guilds[2].channel.send = mock.AsyncMock(side_effect=OSError('끊김'))
        await cog.send_queue()
        self.assertEqual(self.sent(), [1, 0, 1])
        self.guilds[2].channel.send = send
        # 재시작한 것처럼 새로 만들어도 저장된 목록으로 이어 보냄
        await self.cog().send_queue()
        await self.cog().send_queue()
        self.assertEqual(self.sent(), [1, 1, 1])
        self.assertEqual(guild_settings.state('news_queue'), [])

    async def test_stopped_midway_continues(self):
        cog = await self.queue(article(2), article(1))
        self.guilds[2].channel.send = mock.AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await cog.send_queue()
        self.assertEqual(guild_settings.state('news_queue')[0]['guilds'], [3])

    async def test_gives_up_and_turned_off_not_retried(self):
        cog = await self.queue(article(2), article(1))
        self.guilds[1].get_channel = lambda cid: None
        self.guilds[2].unavailable = True
        with self.assertLogs(alerts.logger, 'ERROR') as logs:
            for _ in range(alerts.MAX_TRIES + 2):
                await cog.send_queue()
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.sent(), [0, 0, 1])
        self.assertEqual(guild_settings.get(1, 'alert_event'), 0)
        self.assertEqual(guild_settings.state('news_queue'), [])

    async def test_left_server_is_not_failure(self):
        cog = await self.queue(article(2), article(1))
        del self.guilds[2]
        await cog.send_queue()
        self.assertEqual(self.sent(), [1, 1])
        self.assertEqual(guild_settings.state('news_queue'), [])

    async def test_unsaved_server_stays_in_queue(self):
        cog = await self.queue(article(2), article(1))
        save = guild_settings.set_state
        with mock.patch.object(guild_settings, 'set_state', side_effect=[False, False] + [mock.DEFAULT] * 9, wraps=save):
            await cog.send_queue()
        self.assertEqual(self.sent(), [0, 1, 1])
        await cog.send_queue()
        self.assertEqual(self.sent(), [1, 1, 1])

    async def test_broken_article_does_not_block_others(self):
        broken = {**article(3), 'i18ns': {}}
        with self.assertLogs(alerts.logger, 'ERROR'):
            cog = await self.queue(broken, article(2), article(1))
        await cog.send_queue()
        self.assertEqual(self.sent(), [1, 1, 1])

    async def test_daily_cut_retries_failed_server(self):
        hour = datetime.now(alerts.KST).hour
        for gid in self.guilds:
            guild_settings.put(gid, 'cut_hour', hour)
        cog = self.cog()
        cog.cut_view = mock.AsyncMock(return_value=discord.ui.LayoutView())
        self.guilds[2].channel.send = mock.AsyncMock(side_effect=OSError('끊김'))
        for _ in range(alerts.MAX_TRIES + 3):
            await cog.post_daily_cut()
        self.assertEqual(self.sent(), [1, 0, 1])
        self.assertEqual(self.guilds[2].channel.send.await_count, alerts.MAX_TRIES)
        self.assertEqual(set(guild_settings.state('cut_posted')), {'1', '3'})


class SettingsViewTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear()

    async def test_component_count(self):
        for n, (key, _, _) in enumerate(guild_settings.ALERTS):
            guild_settings.put(GUILD, key, 100 + n)
        db.execute("INSERT INTO command_log (ts, guild_id, user_id, command, status) VALUES (?, ?, 1, '랭크', 'ok')",
                   (int(time.time()), GUILD))
        with mock.patch.object(settings, 'load_disabled_servers', return_value=set()):
            view = settings.SettingsView(GUILD, 100)
        self.assertLessEqual(view.total_children_count, 40)
        texts = helpers.text_of(view)
        self.assertIn('**새소식** <#100>', texts)
        self.assertNotIn('**새소식** <#100>\n-#', texts)
        self.assertIn('-# 아시아1 이터니티와 데미갓 컷', texts)
        self.assertIn('**멤버 퇴장** <#108>\n**환영 메시지** 꺼짐', texts)


class DetailsModalTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear()
        db.execute("DELETE FROM settings_log")
        self.guild = helpers.FakeGuild(GUILD)
        self.guild.me.guild_permissions = discord.Permissions.all()
        self.hidden = helpers.FakeChannel(301, self.guild)
        self.hidden.perms = discord.Permissions.none()
        self.channels = {300: helpers.FakeChannel(300, self.guild), 301: self.hidden}
        self.guild.get_channel = self.channels.get
        with mock.patch.object(settings, 'load_disabled_servers', return_value=set()):
            self.view = settings.SettingsView(GUILD, 300)

    def interaction(self, manage=True):
        return SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=7, display_name='관리자'),
                               permissions=discord.Permissions(manage_guild=manage),
                               response=SimpleNamespace(edit_message=mock.AsyncMock(), send_message=mock.AsyncMock()))

    def modal(self, channels=(), hour='9', days='0'):
        modal = settings.DetailsModal(self.view, self.guild)
        modal.channels._values = [SimpleNamespace(id=c, name=f'채널{c}') for c in channels]
        modal.cut_hour._values = [hour]
        modal.invite_days._value = days
        return modal

    def test_components(self):
        guild_settings.put(GUILD, 'invite_days', 7)
        kinds = [row['component']['type'] for row in settings.DetailsModal(self.view, self.guild).to_components()]
        self.assertEqual(kinds, [8, 3, 21])
        radio = settings.DetailsModal(self.view, self.guild).to_components()[2]['component']
        self.assertEqual([o['label'] for o in radio['options'] if o.get('default')], ['7일 지난 링크'])

    async def test_saves_changes(self):
        guild_settings.put(GUILD, 'command_mode', 'only')
        guild_settings.put(GUILD, 'command_channels', [301])
        interaction = self.interaction()
        with mock.patch.object(settings, 'load_disabled_servers', return_value=set()):
            await self.modal(channels=[300], hour='21', days='3').on_submit(interaction)
        self.assertEqual(guild_settings.get(GUILD, 'command_channels'), [300, 301])
        self.assertEqual(guild_settings.get(GUILD, 'cut_hour'), 21)
        self.assertEqual(guild_settings.get(GUILD, 'invite_days'), 3)
        self.assertEqual([r['text'] for r in guild_settings.history(GUILD)][::-1],
                         ['명령어 채널: #채널300만', '매일 이터컷 시각: 오후 9시', '초대 링크 정리: 3일'])
        interaction.response.edit_message.assert_awaited_once()

    async def test_empty_means_all_and_unchanged_not_logged(self):
        guild_settings.put(GUILD, 'command_mode', 'only')
        guild_settings.put(GUILD, 'command_channels', [300])
        with mock.patch.object(settings, 'load_disabled_servers', return_value=set()):
            await self.modal().on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'command_mode'), 'all')
        self.assertEqual([r['text'] for r in guild_settings.history(GUILD)], ['명령어 채널: 모든 채널'])

    async def test_refuses_without_permission(self):
        interaction = self.interaction(manage=False)
        await self.modal(days='3').on_submit(interaction)
        self.assertEqual(guild_settings.get(GUILD, 'invite_days'), 0)
        interaction.response.send_message.assert_awaited_once()
        self.guild.me.guild_permissions = discord.Permissions.none()
        interaction = self.interaction()
        await self.modal(days='3').on_submit(interaction)
        self.assertEqual(guild_settings.get(GUILD, 'invite_days'), 0)

    async def test_unchanged_invite_days_allowed_without_bot_permission(self):
        guild_settings.put(GUILD, 'invite_days', 7)
        self.guild.me.guild_permissions = discord.Permissions.none()
        with mock.patch.object(settings, 'load_disabled_servers', return_value=set()):
            await self.modal(hour='21', days='7').on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'cut_hour'), 21)

    async def test_all_mode_keeps_dashboard_list(self):
        guild_settings.put(GUILD, 'command_mode', 'all')
        guild_settings.put(GUILD, 'command_channels', [300])
        with mock.patch.object(settings, 'load_disabled_servers', return_value=set()):
            await self.modal(hour='21').on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'command_channels'), [300])
        self.assertEqual([r['text'] for r in guild_settings.history(GUILD)], ['매일 이터컷 시각: 오후 9시'])

    async def test_all_mode_hidden_list_not_merged(self):
        guild_settings.put(GUILD, 'command_mode', 'all')
        guild_settings.put(GUILD, 'command_channels', [301])
        with mock.patch.object(settings, 'load_disabled_servers', return_value=set()):
            await self.modal(channels=[300]).on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'command_channels'), [300])

    async def test_channels_past_25_kept(self):
        many = list(range(400, 430))
        self.channels.update({c: helpers.FakeChannel(c, self.guild) for c in many})
        guild_settings.put(GUILD, 'command_mode', 'only')
        guild_settings.put(GUILD, 'command_channels', many)
        modal = settings.DetailsModal(self.view, self.guild)
        self.assertEqual(len(modal.to_components()[0]['component']['default_values']), 25)
        modal.channels._values = [SimpleNamespace(id=c, name=f'채널{c}') for c in many[:25]]
        modal.cut_hour._values = ['9']
        modal.invite_days._value = '0'
        with mock.patch.object(settings, 'load_disabled_servers', return_value=set()):
            await modal.on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'command_channels'), many)


if __name__ == '__main__':
    unittest.main()
