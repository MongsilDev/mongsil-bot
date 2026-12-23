import unittest
from unittest import mock

import helpers  # noqa: F401

from commands import ranking
from utils.errors import APIError

ROWS = [{'nickname': f'u{i}', 'rank': i, 'mmr': 9000 - i} for i in range(1, 1002)]


class RankingTest(unittest.IsolatedAsyncioTestCase):
    def view(self):
        with mock.patch.object(ranking.PaginationView, '_prefetch'):
            return ranking.PaginationView(mock.Mock(), 43, 100, [], '시즌')

    async def find(self, name, rows=ROWS):
        view = self.view()
        view.update_page = mock.AsyncMock()
        interaction = mock.Mock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = mock.AsyncMock()
        with mock.patch.object(ranking, 'fetch_ranking_data', mock.AsyncMock(return_value=rows)):
            await view.find(interaction, name)
        return view, interaction

    async def test_find_reaches_1000th(self):
        view, _ = await self.find('U1000')
        self.assertEqual(view.update_page.call_args.args[1], 100)
        self.assertEqual(view.highlight, 'u1000')
        view, interaction = await self.find('u1001')
        view.update_page.assert_not_called()
        interaction.followup.send.assert_called_once()

    async def test_find_uses_position_when_ranks_tie(self):
        rows = [dict(r, rank=10) if r['rank'] == 11 else r for r in ROWS]
        view, _ = await self.find('u11', rows)
        self.assertEqual(view.update_page.call_args.args[1], 2)

    async def test_stats_are_shared_between_cards(self):
        ranking._stats.clear()
        client = mock.Mock(get_user_nickname=mock.AsyncMock(side_effect=lambda n: None if n == 'u2' else n))
        stats = mock.AsyncMock(return_value={'totalGames': 5, 'totalWins': 1, 'averageRank': 3.5,
                                             'characterStats': [{'characterCode': 6, 'totalGames': 5}]})
        with (mock.patch.object(ranking, 'fetch_ranking_data', mock.AsyncMock(return_value=ROWS)),
              mock.patch.object(ranking, 'fetch_user_stats_solo', stats)):
            first = await ranking.get_ranking_info(client, 43, 1)
            self.assertEqual(await ranking.get_ranking_info(client, 43, 1), first)
        self.assertEqual((client.get_user_nickname.await_count, stats.await_count), (10, 9))
        self.assertEqual((first[0].games, first[0].top_character, first[1].games), (5, 6, 0))

    async def test_failed_stats_are_not_kept(self):
        ranking._stats.clear()
        client = mock.Mock(get_user_nickname=mock.AsyncMock(side_effect=APIError('시간 초과')))
        self.assertEqual(await ranking.player_stats(client, 43, 'u1'), {})
        self.assertEqual(ranking._stats, {})

    async def test_one_click_per_second_across_cards(self):
        ranking._clicks.clear()
        views = [self.view(), self.view()]
        for view in views:
            view.update_page = mock.AsyncMock()
            interaction = mock.Mock(data={'custom_id': 'next'})
            interaction.user.id = 7
            interaction.response.defer = mock.AsyncMock()
            await view.interaction_check(interaction)
        self.assertEqual([v.update_page.await_count for v in views], [1, 0])

    def test_change_only_within_recorded_ranks(self):
        before = {f'u{i}': i for i in range(1, 101)}
        self.assertEqual(ranking.rank_change(before, 'u95', 105), -10)
        self.assertEqual(ranking.rank_change(before, 'new', 100), ranking.NEW_ENTRY)
        self.assertIsNone(ranking.rank_change(before, 'new', 101))
        self.assertIsNone(ranking.rank_change(None, 'u1', 1))


if __name__ == '__main__':
    unittest.main()
