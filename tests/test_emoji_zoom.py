import json
import os
import pickle
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401

import discord

from commands import concurrent
from utils import emoji_zoom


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

        with mock.patch.object(emoji_zoom, "load_disabled_servers", return_value=set()), \
             mock.patch.object(emoji_zoom, "save_disabled_servers", return_value=True), \
             mock.patch.object(emoji_zoom.guild_settings, "log"):
            result = await emoji_zoom.get_or_create_webhook(forum, thread)

        self.assertIsNone(result)
        thread.send.assert_awaited_once()

    async def test_warmup_continues_after_network_error(self):
        hook = mock.Mock(channel_id=20, type=discord.WebhookType.incoming)
        hook.name, hook.user.id = emoji_zoom.WEBHOOK_NAME, 5
        guilds = [mock.Mock(id=n) for n in (1, 2)]
        for guild in guilds:
            guild.me.id = 5
        guilds[0].webhooks = mock.AsyncMock(side_effect=OSError("끊김"))
        guilds[1].webhooks = mock.AsyncMock(return_value=[hook])
        with mock.patch.object(emoji_zoom, "recent_zoom_guilds", return_value={1, 2}), \
             mock.patch.object(emoji_zoom, "load_disabled_servers", return_value=set()), \
             mock.patch.object(emoji_zoom.asyncio, "sleep", mock.AsyncMock()):
            await emoji_zoom.warm_webhook_cache(mock.Mock(guilds=guilds))
        self.assertEqual(list(emoji_zoom._webhook_cache), [20])


class ZoomMessageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.hook = mock.Mock()
        self.hook.send = mock.AsyncMock(side_effect=lambda **kw: self.calls.append('send'))
        for target, name, value in (
            (emoji_zoom, 'load_disabled_servers', mock.Mock(return_value=set())),
            (emoji_zoom, '_load_failed', False),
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

    async def test_stops_while_settings_unreadable(self):
        with mock.patch.object(emoji_zoom, '_load_failed', True):
            await emoji_zoom.process_emoji_zoom(self.message())
        self.assertEqual(self.calls, [])


class SettingsFileTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'settings.json'
        for name, value in (('SETTINGS_PATH', self.path), ('_disabled_servers_cache', None),
                            ('_load_failed', False), ('_load_retry_at', 0.0)):
            patcher = mock.patch.object(emoji_zoom, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_unreadable_file_blocks_save_and_recovers(self):
        for broken in ('[1, 2, 3', '', '{"1": true}', '["1"]'):
            with self.subTest(broken=broken):
                emoji_zoom._disabled_servers_cache = None
                self.path.write_text(broken)
                with self.assertLogs(emoji_zoom.logger, 'ERROR') as logs:
                    self.assertEqual(emoji_zoom.load_disabled_servers(), set())
                    emoji_zoom._load_retry_at = 0
                    emoji_zoom.load_disabled_servers()
                self.assertEqual(len(logs.records), 1)
                self.assertFalse(emoji_zoom.save_disabled_servers({9}))
                self.assertEqual(self.path.read_text(), broken)

                self.path.write_text('[1, 2, 3]')
                emoji_zoom._load_retry_at = 0
                self.assertEqual(emoji_zoom.load_disabled_servers(), {1, 2, 3})
                self.assertTrue(emoji_zoom.save_disabled_servers({1, 2, 3, 9}))
                self.assertEqual(set(json.loads(self.path.read_text())), {1, 2, 3, 9})

    def test_missing_file_is_empty_list(self):
        self.assertEqual(emoji_zoom.load_disabled_servers(), set())
        self.assertTrue(emoji_zoom.save_disabled_servers({5}))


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
