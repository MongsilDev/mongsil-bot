import unittest
from unittest import mock

import helpers  # noqa: F401

from commands import ranking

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

    def test_change_only_within_recorded_ranks(self):
        before = {f'u{i}': i for i in range(1, 101)}
        self.assertEqual(ranking.rank_change(before, 'u95', 105), -10)
        self.assertEqual(ranking.rank_change(before, 'new', 100), ranking.NEW_ENTRY)
        self.assertIsNone(ranking.rank_change(before, 'new', 101))
        self.assertIsNone(ranking.rank_change(None, 'u1', 1))


if __name__ == '__main__':
    unittest.main()
