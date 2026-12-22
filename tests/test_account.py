import unittest
from unittest import mock

import helpers  # noqa: F401

from commands import account, playtime
from utils import accounts, rank_helpers
from utils.errors import NotFoundError


def client(message, uid='new'):
    """uid 'old' 조회만 실패하는 bser"""
    async def get(url, **_):
        if '/old' in url:
            return {'code': 403 if message == 'User Mismatch' else 404, 'message': message}
        return {'code': 200, 'message': 'Success', 'userStats': [{'mmr': 1, 'matchingMode': 3, 'matchingTeamMode': 3}]}
    return mock.Mock(api_client=mock.Mock(get=get), get_user_nickname=mock.AsyncMock(return_value=uid))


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


if __name__ == '__main__':
    unittest.main()
