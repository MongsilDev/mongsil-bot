import time
import unittest
from types import SimpleNamespace
from unittest import mock

import discord
import helpers  # noqa: F401

from commands import account
from commands.playtime import Playtime
from commands.rank import Rank
from utils import accounts, lookups, usage_db
from utils.errors import NoRankedStatsError, NotFoundError


def interaction(user=7):
    return mock.Mock(user=SimpleNamespace(id=user), response=mock.Mock(is_done=lambda: False, send_message=mock.AsyncMock()))


class LookupsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(usage_db.db.execute, "DELETE FROM lookups")
        self.addCleanup(accounts.delete, 7)

    def test_recent_first_and_capped(self):
        for i in range(25):
            lookups.add(7, f'user{i}')
        lookups.add(7, 'USER10')
        lookups.add(8, 'other')
        self.assertEqual(lookups.names(7)[:2], ['USER10', 'user24'])
        self.assertEqual(len(lookups.names(7)), lookups.KEEP)
        self.assertNotIn('other', lookups.names(7))

    def test_search_prefix_first(self):
        for name in ('새벽라면', 'Foo', '한새벽', '라면'):
            lookups.add(7, name)
        self.assertEqual(lookups.search(7, '새벽'), ['새벽라면', '한새벽'])
        self.assertEqual(lookups.search(7, 'fO'), ['Foo'])
        self.assertEqual(lookups.search(7, '새벼'), ['새벽라면', '한새벽'])
        self.assertEqual(lookups.search(7, ''), ['라면', '한새벽', 'Foo', '새벽라면'])

    async def test_suggest_without_my_nickname(self):
        for name in ('Foo', 'Bar'):
            lookups.add(7, name)
        accounts.save(7, 'u', 'foo')
        self.assertEqual([c.value for c in await account.suggest_nickname(interaction(), '')], ['Bar'])
        for command in (Rank.rank_command, Playtime.playtime):
            self.assertTrue(command.get_parameter('닉네임').autocomplete)

    async def show(self, owner=None, error=None, nickname='foo'):
        send = mock.AsyncMock(side_effect=error, return_value=(SimpleNamespace(nickname='Foo'), mock.Mock()))
        with mock.patch.object(account, 'send_card', send):
            await account.show_card(mock.Mock(), interaction(), nickname, None, owner, '조회 중', mock.Mock())

    async def test_only_successful_lookup_is_kept(self):
        await self.show()
        self.assertEqual(lookups.names(7), ['Foo'])
        await self.show(nickname='Renamed')
        self.assertEqual(lookups.names(7), ['Renamed', 'Foo'])
        lookups.forget(7, 'Renamed')
        with self.assertRaises(NoRankedStatsError):
            await self.show(error=NoRankedStatsError('기록 없음'))
        self.assertEqual(lookups.names(7), ['Foo'])
        with self.assertRaises(NotFoundError):
            await self.show(error=NotFoundError('없는 유저'))
        self.assertEqual(lookups.names(7), [])
        accounts.save(7, 'u', 'old')
        await self.show(owner=7)
        self.assertEqual((lookups.names(7), accounts.get(7)[1]), ([], 'Foo'))

    def test_prune(self):
        lookups.add(7, 'new')
        usage_db.db.execute("INSERT INTO lookups VALUES (7, 'old', ?)", (time.time() - 91 * 86400,))
        usage_db.prune()
        self.assertEqual(lookups.names(7), ['new'])

    async def test_clear_button(self):
        def button(view):
            return next((b for b in view.walk_children() if isinstance(b, discord.ui.Button) and b.label == '조회한 닉네임 지우기'), None)
        self.assertIsNone(button(await account.account_view(mock.Mock(), 7)))
        lookups.add(7, 'Foo')
        pressed = interaction()
        pressed.response.defer, pressed.edit_original_response = mock.AsyncMock(), mock.AsyncMock()
        await button(await account.account_view(mock.Mock(), 7)).callback(pressed)
        self.assertEqual(lookups.names(7), [])
        self.assertIsNone(button(pressed.edit_original_response.await_args.kwargs['view']))


if __name__ == '__main__':
    unittest.main()
