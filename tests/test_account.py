import unittest
from types import SimpleNamespace
from unittest import mock

import discord
import helpers  # noqa: F401

from client import ERClient
from commands import account, playtime
from utils import accounts, guild_settings, rank_helpers, result_feeds
from utils.errors import InvalidUidError, NotFoundError


def client(message, uid='new'):
    """uid 'old' 조회만 실패하는 bser"""
    async def get(url, **_):
        if '/old' in url:
            return {'code': 403 if message == 'User Mismatch' else 404, 'message': message}
        return {'code': 200, 'message': 'Success', 'userStats': [{'mmr': 1, 'matchingMode': 3, 'matchingTeamMode': 3}]}
    async def renew(nickname, old=None):
        return uid if uid != (old or 'old') else None
    return mock.Mock(api_client=mock.Mock(get=get), get_user_nickname=mock.AsyncMock(return_value=uid), renew_uid=renew)


class StoredAccountTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        accounts.save(7, 'old', 'foo')
        self.addCleanup(accounts.delete, 7)

    async def test_renamed_account_never_reads_old_nickname_owner(self):
        for name, load in (('랭크', lambda c, u: rank_helpers.fetch_user_stats_solo(c, u, 43)),
                           ('플탐', lambda c, u: playtime._fetch_games(c, u, None))):
            c = client('User Mismatch')
            with self.subTest(name), self.assertRaises(NotFoundError) as caught:
                await account.with_account(c, 7, 'foo', 'old', lambda u: load(c, u))
            self.assertIn('다시 등록해주세요', caught.exception.user_message)
            c.get_user_nickname.assert_not_awaited()
            self.assertEqual(accounts.get(7)[0], 'old')

    async def test_expired_uid_is_relinked(self):
        c = client('User Not Found')
        stats = await account.with_account(c, 7, 'foo', 'old', lambda u: rank_helpers.fetch_user_stats_solo(c, u, 43))
        self.assertEqual(stats['mmr'], 1)
        self.assertEqual(accounts.get(7)[0], 'new')


class CachedApi:
    """닉네임 검색만 캐시하는 bser. 검색할 때마다 uids의 다음 값을 돌려주고 old 조회는 실패"""
    def __init__(self, uids, message):
        self.uids, self.message, self.saved = uids, message, {}

    async def get(self, url, params=None, **_):
        if url.endswith('/user/nickname'):
            if params['query'] not in self.saved:
                uid = self.uids.pop(0)
                self.saved[params['query']] = {'code': 200, 'user': {'userId': uid}} if uid else {'code': 404}
            return self.saved[params['query']]
        if '/old' in url:
            return {'code': 404, 'message': self.message}
        return {'code': 200, 'userStats': [{'mmr': 1, 'matchingMode': 3, 'matchingTeamMode': 3}]}

    def uncache(self, url, params=None):
        self.saved.pop((params or {}).get('query'), None)


class TypedNicknameTest(unittest.IsolatedAsyncioTestCase):
    async def load(self, uids, message='User Not Found'):
        c = mock.Mock(api_client=CachedApi(uids, message), _nickname_search_alive=mock.AsyncMock(return_value=True))
        c.get_user_nickname = lambda n: ERClient.get_user_nickname(c, n)
        c.renew_uid = lambda n, old=None: ERClient.renew_uid(c, n, old)

        async def run(uid):
            uid = uid or await c.get_user_nickname('foo')
            if not uid:
                raise NotFoundError('유저를 찾을 수 없습니다: foo')
            return await rank_helpers.fetch_user_stats_solo(c, uid, 43)
        return await account.with_account(c, None, 'foo', None, run)

    async def test_stale_uid_is_searched_again(self):
        for message in ('User Not Found', 'User Mismatch'):
            with self.subTest(message):
                self.assertEqual((await self.load(['old', 'new'], message))['mmr'], 1)

    async def test_same_uid_or_gone_nickname_fails_once(self):
        with self.assertRaises(InvalidUidError):
            await self.load(['old', 'old'])
        with self.assertRaises(NotFoundError):
            await self.load(['old', None])


class ResultFeedRowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        accounts.save(7, 'u', 'foo')
        self.addCleanup(accounts.delete, 7)
        for guild, channel in ((1, 100), (2, 200)):
            guild_settings.put(guild, 'result_mode', 'only')
            guild_settings.put(guild, 'result_channels', [channel])
            self.addCleanup(guild_settings.put, guild, 'result_mode', 'off')
            self.addCleanup(guild_settings.put, guild, 'result_channels', [])
        self.addCleanup(result_feeds.remove_user, 7)
        self.perms = discord.Permissions(view_channel=True)
        channel = SimpleNamespace(name='전적', permissions_for=lambda m: self.perms)
        self.other = SimpleNamespace(name='옆집', get_channel=lambda c: channel, get_member=lambda uid: uid)
        self.client = mock.Mock(get_guild=lambda g: self.other)

    async def card(self):
        with mock.patch.object(account, 'account_summary', mock.AsyncMock(return_value=('요약', None))):
            return await account.account_view(self.client, 7, 1)

    def off(self, view):
        return [c for c in view.walk_children() if isinstance(c, discord.ui.Button) and c.label == '끄기']

    async def test_hidden_without_feed(self):
        view = await self.card()
        self.assertNotIn('경기 결과 알림', helpers.text_of(view))
        self.assertEqual(self.off(view), [])
        result_feeds.put(1, 101, 7, 'all')
        self.assertEqual(self.off(await self.card()), [])

    async def test_each_feed_turns_off_alone(self):
        result_feeds.put(1, 100, 7, 'top3')
        result_feeds.put(2, 200, 7, 'all')
        view = await self.card()
        self.assertIn('<#100>\n-# 3위 이내일 때만', helpers.text_of(view))
        self.assertIn('옆집 #전적\n-# 모든 게임', helpers.text_of(view))
        interaction = mock.Mock(user=SimpleNamespace(id=7), guild_id=1)
        interaction.response = mock.AsyncMock()
        interaction.edit_original_response = mock.AsyncMock()
        with mock.patch.object(account, 'account_summary', mock.AsyncMock(return_value=('요약', None))):
            await self.off(view)[1].callback(interaction)
        self.assertEqual((result_feeds.get(100, 7), result_feeds.get(200, 7)), ('top3', None))

    async def test_channel_name_needs_current_access(self):
        result_feeds.put(2, 200, 7, 'all')
        self.other.get_member = lambda uid: None
        self.other.fetch_member = mock.AsyncMock(return_value=7)
        self.assertIn('옆집 #전적', helpers.text_of(await self.card()))
        self.perms = discord.Permissions.none()
        for found in ({'return_value': 7}, {'side_effect': discord.NotFound(mock.Mock(status=404, reason=''), '')}):
            self.other.fetch_member = mock.AsyncMock(**found)
            text = helpers.text_of(await self.card())
            self.assertIn('다른 서버\n-# 모든 게임', text)
            self.assertNotIn('옆집', text)
            self.assertNotIn('전적', text)


if __name__ == '__main__':
    unittest.main()
