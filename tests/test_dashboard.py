"""대시보드의 권한 확인과 오류 응답"""
import json
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import helpers  # noqa: F401

import aiohttp
import discord
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from utils import guild_settings
from web import previews, server

SESSION = {'id': 's', 'user_id': 7, 'token': 't', 'csrf': 'c', 'username': 'u'}


def make_request(method='GET', path='/servers/1', **headers):
    req = make_mocked_request(method, path, headers=headers, match_info={'guild_id': '1'})
    req['session'] = dict(SESSION)
    return req


def raising(error):
    async def handler(_request):
        raise error
    return handler


class ErrorTest(unittest.IsolatedAsyncioTestCase):
    async def test_save_errors_are_json(self):
        for error, status in ((aiohttp.ClientError(), 503), (TimeoutError(), 503), (KeyError('x'), 500), (web.HTTPUnauthorized(), 401)):
            res = await server.error_middleware(make_request('POST', **{'X-CSRF-Token': 'c'}), raising(error))
            self.assertEqual(res.status, status)
            self.assertTrue(json.loads(res.text)['error'])

    async def test_restart_is_json_for_save(self):
        with mock.patch.object(server, 'client', SimpleNamespace(is_ready=lambda: False), create=True):
            res = await server.ready_middleware(make_request('POST', **{'X-CSRF-Token': 'c'}), None)
        self.assertEqual((res.status, res.content_type), (503, 'application/json'))

    async def test_expired_login_is_unauthorized(self):
        server.guild_cache.clear()
        with mock.patch.object(server, 'fetch_guilds', mock.AsyncMock(side_effect=server.SessionExpired)):
            with self.assertRaises(web.HTTPUnauthorized):
                await server.user_guilds(make_request())

    async def test_documents_open_without_guilds(self):
        for error in (web.HTTPUnauthorized(), TimeoutError()):
            with mock.patch.object(server, 'rail', mock.AsyncMock(side_effect=error)), \
                    mock.patch.object(server, 'render', lambda _r, name, **k: (name, k)):
                self.assertEqual(await server.document('terms.html')(make_request()), ('terms.html', {'rail': None}))


class CrawlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_sitemap_paths_are_crawlable(self):
        with mock.patch.object(server, 'base_url', 'https://example.test'), \
                mock.patch.object(server, 'client', SimpleNamespace(is_ready=lambda: False), create=True):
            rules = await server.ready_middleware(make_request(path='/robots.txt'), server.robots)
            urls = await server.sitemap(make_request(path='/sitemap.xml'))
        blocked = [line.removeprefix('Disallow: ') for line in rules.text.splitlines() if line.startswith('Disallow: ')]
        self.assertIn('Sitemap: https://example.test/sitemap.xml', rules.text)
        self.assertEqual(urls.content_type, 'application/xml')
        for path in server.CANONICAL_PATHS:
            self.assertIn(f'<loc>https://example.test{path}</loc>', urls.text)
            self.assertFalse(path.startswith(tuple(blocked)))


class ViewerTest(unittest.IsolatedAsyncioTestCase):
    async def test_demoted_member_is_refused(self):
        member = SimpleNamespace(guild_permissions=SimpleNamespace(administrator=False, manage_guild=False))
        guild = SimpleNamespace(id=1, owner_id=9, get_member=lambda _uid: member)
        with mock.patch.object(server, 'managed_guild', mock.AsyncMock(return_value=guild)):
            with self.assertRaises(web.HTTPForbidden):
                await server.server_detail(make_request())


class ChangeTextTest(unittest.TestCase):
    def test_hidden_channel_name_is_removed(self):
        def channel(name, seen=True):
            return SimpleNamespace(name=name, permissions_for=lambda _m: SimpleNamespace(view_channel=seen))
        guild = SimpleNamespace(channels=[channel('공지'), channel('공지 2'), channel('비밀', False)])
        viewer = object()
        for text, shown in (("새 패치 알림: #공지", "새 패치 알림: #공지"),
                            ("새 패치 알림: #비밀", "새 패치 알림: 볼 수 없는 채널"),
                            ("명령어: #공지, #공지 2 외 1개만", "명령어: #공지, #공지 2 외 1개만"),
                            ("명령어: #공지, #비밀 제외", "명령어: 볼 수 없는 채널"),
                            ("새 패치 알림: #지운 채널", "새 패치 알림: 볼 수 없는 채널"),
                            ("입장 역할: C#, #1팀", "입장 역할: C#, #1팀"),
                            ("환영 문구 변경", "환영 문구 변경")):
            self.assertEqual(server.change_text(text, guild, viewer), shown)
            self.assertEqual(server.change_text(text, guild, None), text)


class RenderTest(unittest.TestCase):
    def test_lone_surrogate_does_not_break_page(self):
        with mock.patch.object(server, 'env', SimpleNamespace(get_template=lambda _n: SimpleNamespace(render=lambda **_k: '가\ud800나')), create=True), \
                mock.patch.object(server, 'owner_ids', lambda: set()), mock.patch.object(server, 'base_url', '', create=True):
            res = server.render(make_mocked_request('GET', '/'), 'x.html')
        self.assertEqual((res.body.decode(), res.charset), ('가?나', 'utf-8'))


class PreviewTest(unittest.IsolatedAsyncioTestCase):
    async def test_season_failure_keeps_stamp(self):
        client = SimpleNamespace(wait_until_ready=mock.AsyncMock())
        with mock.patch('commands.season.get_ranked_season', mock.AsyncMock(return_value=None)), \
                mock.patch.object(previews, 'updated_at', 0.0), \
                mock.patch.object(previews.asyncio, 'sleep', mock.AsyncMock(side_effect=KeyboardInterrupt)) as sleep:
            with self.assertRaises(KeyboardInterrupt):
                await previews.refresh_loop(client)
            self.assertEqual(previews.updated_at, 0.0)
        sleep.assert_awaited_once_with(previews.RETRY_SECONDS)


def channel(cid, seen):
    """seen은 이 채널을 볼 수 있는 쪽의 집합"""
    ch = mock.Mock(spec=discord.TextChannel, id=cid, permissions_for=lambda who: SimpleNamespace(view_channel=who in seen))
    ch.name = f'c{cid}'
    ch.is_news.return_value = False
    return ch


class SaveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        guild_settings.db.execute("DELETE FROM guild_settings")
        guild_settings._cache.clear()
        chans = {c.id: c for c in (channel(1, 'bm'), channel(2, 'bm'), channel(3, 'm'), channel(4, 'b'))}
        self.guild = mock.Mock(id=1, me='b', get_channel=chans.get, by_category=lambda: [(None, list(chans.values()))])

    async def save(self, key, channels, shown=None):
        body = {'key': key, 'value': {'mode': 'only', 'channels': channels}} | ({} if shown is None else {'shown': shown})
        request = mock.MagicMock(json=mock.AsyncMock(return_value=body))
        with mock.patch.object(server, 'managed_guild', mock.AsyncMock(return_value=self.guild)), \
                mock.patch.object(server, 'verify_manager', mock.AsyncMock(return_value='m')), mock.patch.object(server, 'check_csrf'), \
                mock.patch.object(server, 'record_change', return_value={}):
            res = await server.save_setting(request)
        return res.status, json.loads(res.text).get('picked')

    async def test_unseen_channels_stay(self):
        guild_settings.put(1, 'command_mode', 'only')
        # 3은 몽실봇이, 4는 요청자가 볼 수 없는 채널. 9는 삭제된 채널
        guild_settings.put(1, 'command_channels', [1, 3, 4, 9])
        self.assertEqual(server.kept_channels(self.guild, 'command_scope', 'm'), [3, 4])
        self.assertEqual(await self.save('command_scope', ['2'], ['1']), (200, ['2']))
        self.assertEqual(guild_settings.get(1, 'command_channels'), [2, 3, 4])
        self.assertEqual(await self.save('command_scope', [], ['2']), (200, []))
        self.assertEqual(guild_settings.get(1, 'command_channels'), [3, 4])

    async def test_other_admins_change_stays(self):
        guild_settings.put(1, 'command_mode', 'only')
        guild_settings.put(1, 'command_channels', [1, 2])
        self.assertEqual(await self.save('command_scope', ['1'], ['1']), (200, ['1', '2']))
        self.assertEqual(await self.save('command_scope', ['1']), (200, ['1']))
        # 그사이 다른 관리자가 1을 빼 합친 목록이 비는 경우
        guild_settings.put(1, 'command_channels', [2])
        self.assertEqual(await self.save('command_scope', ['1'], ['1', '2']), (200, ['1']))

    async def test_closed_guild_is_not_forbidden(self):
        client = SimpleNamespace(get_guild=lambda _i: SimpleNamespace(unavailable=True, me=None))
        with mock.patch.object(server, 'client', client, create=True), \
                mock.patch.object(server, 'user_guilds', mock.AsyncMock(return_value=[{'id': '1', 'permissions': '32'}])):
            with self.assertRaises(TimeoutError):
                await server.managed_guild(make_request())

    async def test_failed_lookup_keeps_counts(self):
        server.guild_info_cache[1] = (0, {'online': 9, 'owner': '가', 'registered': 2})
        self.addCleanup(server.guild_info_cache.pop, 1, None)
        guild = SimpleNamespace(id=1, owner_id=5, get_member=lambda _i: SimpleNamespace(display_name='나'), query_members=mock.AsyncMock(return_value=[]))
        with mock.patch.object(server, 'client', SimpleNamespace(fetch_guild=mock.AsyncMock(side_effect=TimeoutError)), create=True):
            extra = await server.fetch_counts(guild)
        self.assertEqual((extra['online'], extra['owner']), (9, '나'))
        self.assertLess(server.guild_info_cache[1][0], time.time() - server.GUILD_INFO_TTL + 61)


if __name__ == '__main__':
    unittest.main()
