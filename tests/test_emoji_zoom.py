import os
import pickle
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401

import discord

from commands import concurrent, settings
from utils import emoji_zoom, guild_settings
from web import server


class WebhookForbiddenNotifyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        emoji_zoom._webhook_cache.clear()
        emoji_zoom._webhook_permission_notified.clear()

    async def test_forum_post_notifies_thread(self):
        guild = mock.Mock(id=1)
        guild.me.guild_permissions.manage_webhooks = False
        forum = mock.Mock(spec=discord.ForumChannel, id=10, guild=guild)
        forum.webhooks = mock.AsyncMock(return_value=[])
        forum.create_webhook = mock.AsyncMock(
            side_effect=discord.Forbidden(mock.Mock(status=403, reason="Forbidden"), "Missing Permissions"))
        thread = mock.Mock(spec=discord.Thread)
        thread.send = mock.AsyncMock()

        guild_settings.put(1, 'zoom_on', True)
        for _ in range(2):
            result = await emoji_zoom.get_or_create_webhook(forum, thread)
        self.assertFalse(guild_settings.get(1, 'zoom_on'))
        self.assertEqual([r['text'] for r in guild_settings.history(1, 2)].count("이모지 확대: 끔, 웹후크 관리 권한 없음"), 1)

        self.assertIsNone(result)
        thread.send.assert_awaited_once()

    async def test_warmup_continues_after_network_error(self):
        hook = mock.Mock(channel_id=20, type=discord.WebhookType.incoming)
        hook.name, hook.user.id = emoji_zoom.WEBHOOK_NAME, 5
        guilds = [mock.Mock(id=n) for n in (1, 2, 3)]
        guild_settings.put(1, 'zoom_on', True)
        guild_settings.put(3, 'zoom_on', False)
        guilds[2].webhooks = mock.AsyncMock(return_value=[mock.Mock(channel_id=30)])
        for guild in guilds:
            guild.me.id = 5
        guilds[0].webhooks = mock.AsyncMock(side_effect=OSError("끊김"))
        guilds[1].webhooks = mock.AsyncMock(return_value=[hook])
        with mock.patch.object(emoji_zoom, "recent_zoom_guilds", return_value={1, 2, 3}), \
             mock.patch.object(emoji_zoom.asyncio, "sleep", mock.AsyncMock()):
            await emoji_zoom.warm_webhook_cache(mock.Mock(guilds=guilds))
        self.assertEqual(list(emoji_zoom._webhook_cache), [20])
        guilds[2].webhooks.assert_not_awaited()


class ZoomMessageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        guild_settings.put(1, 'zoom_on', True)
        self.calls = []
        self.hook = mock.Mock()
        self.hook.send = mock.AsyncMock(side_effect=lambda **kw: self.calls.append('send'))
        for target, name, value in (
            (emoji_zoom, 'get_or_create_webhook', mock.AsyncMock(return_value=self.hook)),
            (emoji_zoom, 'record_zoom', mock.Mock()),
            (emoji_zoom.guild_settings, 'zoom_allowed', mock.Mock(return_value=True)),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def message(self, **extra):
        fields = dict(attachments=[], stickers=[], reference=None, message_snapshots=[], poll=None) | extra
        message = mock.Mock(content='<:smile:123456789012345678>', **fields)
        message.channel = mock.Mock(spec=discord.TextChannel, id=10)
        message.guild.id = 1
        message.delete = mock.AsyncMock(side_effect=lambda: self.calls.append('delete'))
        return message

    async def test_deletes_only_after_send(self):
        await emoji_zoom.process_emoji_zoom(self.message())
        self.assertEqual(self.calls, ['send', 'delete'])
        self.assertTrue(self.hook.send.await_args.kwargs['wait'])

    async def test_zooms_only_a_single_custom_emoji(self):
        emoji = '<:smile:123456789012345678>'
        for content, url in ((emoji, '123456789012345678.png'), (f' {emoji}\n', '123456789012345678.png'),
                             ('<a:wave_1:123456789012345678>', '123456789012345678.gif'),
                             (emoji * 2, None), (f'{emoji} 안녕', None), (f'안녕{emoji}', None), ('😀', None), ('', None),
                             ('<:smile:123>', None), ('<:한글:123456789012345678>', None), ('<@123456789012345678>', None)):
            with self.subTest(content=content):
                self.hook.send.reset_mock()
                message = self.message()
                message.content = content
                await emoji_zoom.process_emoji_zoom(message)
                sent = self.hook.send.await_args
                self.assertEqual(sent and sent.kwargs['content'], url and f'https://cdn.discordapp.com/emojis/{url}')

    async def test_keeps_messages_with_other_content(self):
        for extra in ({'attachments': [mock.Mock()]}, {'stickers': [mock.Mock()]}, {'reference': mock.Mock()},
                      {'message_snapshots': [mock.Mock()]}, {'poll': mock.Mock()}):
            with self.subTest(extra=list(extra)):
                await emoji_zoom.process_emoji_zoom(self.message(**extra))
                self.assertEqual(self.calls, [])

    async def test_keeps_original_when_send_fails(self):
        gone = discord.NotFound(mock.Mock(status=404, reason='Not Found'), 'Unknown Webhook')
        for error in (OSError('끊김'), TimeoutError(), gone):
            with self.subTest(error=type(error).__name__):
                self.hook.send.side_effect = error
                message = self.message()
                with self.assertLogs(emoji_zoom.logger, 'WARNING'):
                    await emoji_zoom.process_emoji_zoom(message)
                message.delete.assert_not_awaited()
        emoji_zoom.record_zoom.assert_not_called()

    async def test_does_nothing_when_turned_off(self):
        guild_settings.put(1, 'zoom_on', False)
        await emoji_zoom.process_emoji_zoom(self.message())
        self.assertEqual(self.calls, [])


class ZoomSwitchTest(unittest.IsolatedAsyncioTestCase):
    """이모지 확대 켜고 끄기. 저장에 실패하면 화면과 메모리 모두 그대로 둠"""
    def setUp(self):
        guild_settings.db.execute("DELETE FROM guild_settings")
        guild_settings._cache.clear()
        self.guild = mock.Mock(id=1)
        self.guild.name = '서버'
        self.guild.me.guild_permissions.manage_webhooks = True
        for target in (settings, server):
            patcher = mock.patch.object(target, 'schedule_webhook_removal')
            patcher.start()
            self.addCleanup(patcher.stop)

    def broken_db(self):
        return mock.patch.object(guild_settings, 'db', mock.Mock(execute=mock.Mock(side_effect=sqlite3.OperationalError('잠김')), in_transaction=False))

    def stored(self):
        return [tuple(r) for r in guild_settings.db.execute("SELECT guild_id, value FROM guild_settings WHERE key = 'zoom_on'")]

    async def command(self):
        view = settings.SettingsView(1)
        interaction = mock.Mock(guild=self.guild)
        with mock.patch.object(view, 'refuse', mock.AsyncMock()):
            return await view.toggle_zoom(interaction)

    async def web(self, enabled):
        request = mock.MagicMock(json=mock.AsyncMock(return_value={'enabled': enabled}))
        with mock.patch.object(server, 'managed_guild', mock.AsyncMock(return_value=self.guild)), \
             mock.patch.object(server, 'verify_manager', mock.AsyncMock()), \
             mock.patch.object(server, 'check_csrf'), mock.patch.object(server, 'record_change', return_value={}):
            return (await server.toggle_zoom(request)).status

    async def test_command_and_dashboard_share_one_switch(self):
        self.assertEqual(await self.command(), "이모지 확대: 끔")
        self.assertEqual(self.stored(), [(1, 'false')])
        settings.schedule_webhook_removal.assert_called_once()
        self.assertEqual(await self.web(True), 200)
        self.assertEqual(self.stored(), [])
        self.assertEqual(await self.web(False), 200)
        self.assertEqual(self.stored(), [(1, 'false')])
        server.schedule_webhook_removal.assert_called_once()
        self.assertEqual(await self.command(), "이모지 확대: 켬")
        settings.schedule_webhook_removal.assert_called_once()

    async def test_button_does_what_it_says(self):
        view = settings.SettingsView(1)
        self.assertEqual(await self.web(False), 200)
        self.assertEqual(await view.toggle_zoom(mock.Mock(guild=self.guild)), "이모지 확대: 끔")
        self.assertFalse(guild_settings.get(1, 'zoom_on'))

    async def test_values_saved_together_or_not_at_all(self):
        real = guild_settings.db

        def execute(sql, args=()):
            if 'zoom_channels' in args:
                raise sqlite3.OperationalError('잠김')
            return real.execute(sql, args)
        db = mock.Mock(execute=execute)
        type(db).in_transaction = mock.PropertyMock(side_effect=lambda: real.in_transaction)
        with mock.patch.object(guild_settings, 'db', db):
            self.assertFalse(guild_settings.put_all(1, [('zoom_mode', 'only'), ('zoom_channels', [5])]))
        self.assertEqual(guild_settings.get(1, 'zoom_mode'), 'all')
        self.assertEqual(real.execute("SELECT COUNT(*) FROM guild_settings").fetchone()[0], 0)
        self.assertFalse(real.in_transaction)
        self.assertTrue(guild_settings.put_all(1, [('zoom_mode', 'only'), ('zoom_channels', [5])]))
        self.assertTrue(guild_settings.zoom_allowed(1, 5))

    async def test_cannot_turn_on_without_permission(self):
        guild_settings.put(1, 'zoom_on', False)
        self.guild.me.guild_permissions.manage_webhooks = False
        self.assertIsNone(await self.command())
        self.assertEqual(await self.web(True), 409)
        self.assertEqual(self.stored(), [(1, 'false')])

    async def test_failed_save_changes_nothing(self):
        with self.broken_db():
            self.assertIsNone(await self.command())
            self.assertEqual(await self.web(False), 500)
        self.assertTrue(guild_settings.get(1, 'zoom_on'))
        settings.schedule_webhook_removal.assert_not_called()
        server.schedule_webhook_removal.assert_not_called()


class ConcurrentFileTest(unittest.TestCase):
    def test_unreadable_file_is_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, 'concurrent_data.pkl')
            broken = pickle.dumps(list(range(100)))[:50]
            Path(path).write_bytes(broken)
            with self.assertLogs(concurrent.logger, 'ERROR'):
                data = concurrent.ConcurrentData.load_from_file(folder)
            self.assertTrue(data.save_to_file())
            kept = [f for f in os.listdir(folder) if '.broken-' in f]
            self.assertEqual(len(kept), 1)
            self.assertEqual((Path(folder) / kept[0]).read_bytes(), broken)


if __name__ == "__main__":
    unittest.main()
