"""
장애가 지나간 뒤 이어서 처리하는지
"""
import asyncio
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from helpers import CODE, FakeChannel, FakeClient, board, db, reset, t

import discord

import client as bot
from commands import playtime, ranking
from utils import accounts, api_client, app_emojis, guild_settings
from utils.errors import APIError, NotFoundError, ValidationError


class LinkNoticeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset()

    def pending(self):
        return [r[0] for r in db.execute("SELECT channel_id FROM result_links WHERE pending = 1")]

    async def test_notice_survives_restart(self):
        channel = FakeChannel(101)
        links = {101: (CODE, 'A')}
        # 봇이 켜진 직후라 서버가 아직 열리지 않음
        await t.Tournament(FakeClient()).apply(CODE, links, post=True, by={101: 5})
        self.assertEqual(self.pending(), [101])

        t._retry.clear()
        t._retry.update({r['channel_id']: (r['code'], r['grp'])
                         for r in db.execute("SELECT channel_id, code, grp FROM result_links WHERE pending = 1")})
        everything = mock.AsyncMock(return_value=[{'code': CODE, 'group': 'A', 'channelId': '101', 'by': '5'}])
        with mock.patch.object(t, 'fetch_all_links', everything), \
                mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board())):
            await t.Tournament(FakeClient(channel)).sync_all()
        self.assertEqual((len(channel.sent), self.pending(), t._retry), (1, [], {}))

    async def test_unknown_error_not_repeated(self):
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(side_effect=KeyError('name'))), \
                mock.patch.object(t.logger, 'error') as error:
            await t.Tournament(FakeClient(FakeChannel(101))).apply(CODE, {101: (CODE, 'A')}, post=True)
        error.assert_called_once()
        self.assertEqual((self.pending(), t._retry), ([], {}))


class CommandChannelTest(unittest.IsolatedAsyncioTestCase):
    GUILD = 77

    def setUp(self):
        db.execute("DELETE FROM guild_settings")
        guild_settings._cache.clear()
        guild_settings.put(self.GUILD, 'command_mode', 'only')
        guild_settings.put(self.GUILD, 'command_channels', [1, 2])

    async def check(self, channel_id, alive, unavailable=False):
        guild = SimpleNamespace(unavailable=unavailable, get_channel=lambda c: c if c in alive else None)
        send = mock.AsyncMock()
        inter = SimpleNamespace(
            extras={}, type=discord.InteractionType.application_command, guild_id=self.GUILD, channel=None,
            channel_id=channel_id, permissions=discord.Permissions.none(), data={'name': '전적'},
            user=SimpleNamespace(id=5), created_at=discord.utils.utcnow(), response=SimpleNamespace(send_message=send))
        ok = await bot.ERClient.command_channel_check(SimpleNamespace(get_guild=lambda _: guild), inter)
        text = send.await_args.kwargs['view'].children[0].children[0].content if send.await_args else ''
        return ok, text

    async def test_deleted_channels(self):
        self.assertEqual(await self.check(2, {1, 2}), (True, ''))
        ok, text = await self.check(3, {2})
        self.assertFalse(ok)
        self.assertIn('<#2>', text)
        self.assertNotIn('<#1>', text)
        self.assertEqual(await self.check(3, set()), (True, ''))
        # 서버 정보가 아직 없으면 저장된 목록으로 판정
        self.assertFalse((await self.check(3, set(), unavailable=True))[0])


class LabsRequestTest(unittest.IsolatedAsyncioTestCase):
    def labs(self, status, data=None):
        response = SimpleNamespace(status=status, json=mock.AsyncMock(return_value=data),
                                   read=mock.AsyncMock(return_value=b'png'))
        got = mock.MagicMock()
        got.__aenter__ = mock.AsyncMock(return_value=response)
        got.__aexit__ = mock.AsyncMock(return_value=False)
        self.session = SimpleNamespace(request=mock.Mock(return_value=got))
        self.enterContext(mock.patch.dict('os.environ', {'LABS_BOT_TOKEN': 'x'}))
        self.enterContext(mock.patch.object(t.api_client, 'get_session', mock.AsyncMock(return_value=self.session)))

    async def test_status_becomes_user_message(self):
        links = lambda: t.put_links(CODE, 7, [], 'B')
        board_of = lambda: t.fetch_board(CODE, 'B')
        for call, status, error, text in (
                (links, 403, t.ValidationError, t.LINK_FORBIDDEN), (board_of, 403, t.ServiceDownError, t.DOWN),
                (links, 409, t.ValidationError, t.LINK_TAKEN),
                (links, 404, NotFoundError, t.GONE), (board_of, 404, NotFoundError, t.GONE),
                (links, 400, t.ValidationError, t.no_group('B')), (board_of, 400, t.ValidationError, t.no_group('B')),
                (links, 500, t.ServiceDownError, t.DOWN), (links, 204, t.ServiceDownError, t.DOWN)):
            with self.subTest(status=status, call=call.__code__.co_names):
                self.labs(status)
                with self.assertRaises(error) as caught:
                    await call()
                self.assertEqual(caught.exception.user_message, text)

    async def test_requests(self):
        self.labs(204)
        self.assertIs(await t.fetch_board(CODE, 'B', since=3), t.UNCHANGED)
        method, url = self.session.request.call_args.args
        self.assertEqual((method, url), ('GET', f"{t.API}/t/{CODE}"))
        self.assertEqual(self.session.request.call_args.kwargs['params'], {'group': 'B', 'since': '3'})
        self.labs(200)
        self.assertEqual(await t.fetch_image(CODE, 'B'), b'png')
        self.assertTrue(self.session.request.call_args.args[1].endswith('/image'))
        self.labs(200, {'links': [{'group': 'A'}]})
        self.assertEqual(await t.put_links(CODE, 7, [1]), [{'group': 'A'}])
        self.assertEqual(self.session.request.call_args.args, ('PUT', f"{t.API}/t/{CODE}/links"))
        self.assertEqual(self.session.request.call_args.kwargs['json'], {'actor': '7', 'links': [1]})
        self.labs(200, {'links': None})
        with self.assertRaises(t.ServiceDownError):
            await t.fetch_links(CODE)

    async def test_relay_stops_at_rate_limit(self):
        for status, calls in ((429, 1), (500, 3)):
            self.labs(status)
            self.session.post = self.session.request
            with mock.patch.object(t, 'RELAY_RETRY', (0, 0)):
                self.assertIsNone(await t.relay(1, 2, '이름', 'a.csv', b'x'))
            self.assertEqual(self.session.request.call_count, calls)


class AppEmojiTest(unittest.IsolatedAsyncioTestCase):
    async def test_no_upload_without_list(self):
        fake = SimpleNamespace(fetch_application_emojis=mock.AsyncMock(side_effect=OSError('끊김')),
                               create_application_emoji=mock.AsyncMock())
        with mock.patch.object(app_emojis, 'EMOJI', {}):
            self.assertFalse(await app_emojis.sync_characters(fake))
        fake.create_application_emoji.assert_not_awaited()


class ApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_long_retry_after_fails_at_once(self):
        api = api_client.OptimizedAPIClient()
        response = SimpleNamespace(status=429, headers={'Retry-After': '3600'})
        got = mock.MagicMock()
        got.__aenter__ = mock.AsyncMock(return_value=response)
        got.__aexit__ = mock.AsyncMock(return_value=False)
        session = SimpleNamespace(get=mock.Mock(return_value=got))
        with mock.patch.object(api, 'get_session', mock.AsyncMock(return_value=session)), \
                mock.patch.object(api_client.asyncio, 'sleep', mock.AsyncMock()) as sleep:
            with self.assertRaises(APIError):
                await api.get('https://example.invalid/')
        sleep.assert_not_awaited()

    async def test_cache_keeps_only_good_responses_for_ttl(self):
        good, bad = {'code': 200, 'n': 1}, {'code': 500, 'message': 'maintenance'}
        clock = [1000.0]

        def fetcher(data):
            api = api_client.OptimizedAPIClient()
            response = SimpleNamespace(status=200, json=mock.AsyncMock(return_value=data))
            got = mock.MagicMock()
            got.__aenter__ = mock.AsyncMock(return_value=response)
            got.__aexit__ = mock.AsyncMock(return_value=False)
            session = SimpleNamespace(get=mock.Mock(return_value=got))
            api.get_session = mock.AsyncMock(return_value=session)
            return api, session.get

        url = 'https://example.invalid/'
        with mock.patch.object(api_client.time, 'monotonic', lambda: clock[0]):
            api, sent = fetcher(good)
            for _ in range(2):
                self.assertEqual(await api.get(url, {'b': 1, 'a': 2}, ttl=300), good)
            await api.get(url, {'a': 2, 'b': 1}, ttl=300)
            self.assertEqual(sent.call_count, 1)
            clock[0] += 60
            await api.get(url, {'a': 2, 'b': 1}, ttl=60)
            self.assertEqual(sent.call_count, 2)
            api.uncache(url, {'a': 2, 'b': 1})
            await api.get(url, {'a': 2, 'b': 1}, ttl=300)
            self.assertEqual(sent.call_count, 3)
            for data, ttl in ((bad, 300), (good, 0)):
                with self.subTest(data=data, ttl=ttl):
                    api, sent = fetcher(data)
                    for _ in range(2):
                        await api.get(url, ttl=ttl)
                    self.assertEqual(sent.call_count, 2)
                    self.assertEqual(len(api._cache), 0)

    async def test_playtime_maintenance_is_not_empty_record(self):
        fake = SimpleNamespace(api_client=SimpleNamespace(
            get=mock.AsyncMock(return_value={'code': 500, 'message': 'maintenance'})))
        with self.assertRaises(APIError):
            await playtime._fetch_games(fake, 'uid', date(2026, 12, 1))

    async def test_button_shares_command_interval(self):
        playtime._button_lookups._cache.clear()
        press = lambda user: playtime.check_button_lookup(SimpleNamespace(user=SimpleNamespace(id=user)))
        press(5)
        press(5)
        with self.assertRaises(ValidationError):
            press(5)
        press(6)

    async def test_registered_lookup_shares_button_interval(self):
        playtime._button_lookups._cache.clear()
        show = mock.AsyncMock()
        me = SimpleNamespace(show=show)
        it = SimpleNamespace(user=SimpleNamespace(id=5), client=SimpleNamespace())
        run = playtime.Playtime.show_registered.__wrapped__
        await run(me, it, 1, '닉')
        await run(me, it, 1, '닉')
        with self.assertRaises(ValidationError):
            await run(me, it, 1, '닉')
        self.assertEqual(show.await_count, 2)


class GuildRankingTest(unittest.IsolatedAsyncioTestCase):
    async def rows(self, broken):
        async def stats(_client, uid, _season):
            if uid in broken:
                raise broken[uid]
            return {'mmr': 100}
        guild = SimpleNamespace(id=9, query_members=mock.AsyncMock(
            return_value=[SimpleNamespace(id=n, display_name=str(n)) for n in (1, 2)]))
        with mock.patch.object(accounts, 'all_accounts', return_value=[(1, 'a', '가'), (2, 'b', '나')]), \
                mock.patch.object(ranking, 'fetch_user_stats_solo', stats), \
                mock.patch.object(ranking, 'fetch_user_rank', mock.AsyncMock(return_value={})), \
                mock.patch.object(ranking, 'tier_and_place', return_value=('t', 'p')):
            return await ranking.guild_ranking(None, guild, 1)

    async def test_partial_failure_not_cached(self):
        ranking._guild_ranking_cache.clear()
        rows, complete = await self.rows({'b': APIError('x', 'x')})
        self.assertEqual((len(rows), complete), (1, False))
        rows, complete = await self.rows({})
        self.assertEqual((len(rows), complete), (2, True))
        self.assertIn((9, 1), ranking._guild_ranking_cache)
        ranking._guild_ranking_cache.clear()
        with self.assertRaises(APIError):
            await self.rows(dict.fromkeys('ab', APIError('x', 'x')))

    async def test_clicks_share_one_computation(self):
        ranking._guild_ranking_cache.clear()
        gate = asyncio.Event()

        async def slow(*_):
            await gate.wait()
            return [('x',)], False
        guild = SimpleNamespace(id=9)
        with mock.patch.object(ranking, '_guild_ranking', mock.Mock(side_effect=slow)) as compute:
            clicks = [asyncio.create_task(ranking.guild_ranking(None, guild, 1)) for _ in range(5)]
            await asyncio.sleep(0)
            clicks[0].cancel()
            await asyncio.sleep(0)
            gate.set()
            self.assertEqual(await asyncio.gather(*clicks[1:]), [([('x',)], False)] * 4)
            self.assertEqual(compute.call_count, 1)
            await asyncio.sleep(0)
            await ranking.guild_ranking(None, guild, 1)
            self.assertEqual(compute.call_count, 2)
        await asyncio.sleep(0)
        self.assertEqual(ranking._guild_ranking_running, {})

    async def test_members_without_record_are_not_failures(self):
        ranking._guild_ranking_cache.clear()
        rows, complete = await self.rows({'b': NotFoundError('x', 'x')})
        self.assertEqual((len(rows), complete), (1, True))
        ranking._guild_ranking_cache.clear()
        self.assertEqual(await self.rows(dict.fromkeys('ab', NotFoundError('x', 'x'))), ([], True))
