import unittest
from unittest import mock

import discord
import helpers  # noqa: F401

from commands import rank


class RankCardTest(unittest.IsolatedAsyncioTestCase):
    async def test_labs_link_uses_api_nickname(self):
        view = rank.create_rank_layout('foo', {'nickname': '활나딘', 'mmr': 6842}, None, '정규 시즌 13')
        links = {b.label: b.url for b in view.walk_children()
                 if isinstance(b, discord.ui.Button) and b.style == discord.ButtonStyle.link}
        self.assertEqual(links['Labs 전적'], 'https://labs.mongsil.dev/er/search?n=%ED%99%9C%EB%82%98%EB%94%98')
        self.assertEqual(list(links), ['DAK.GG', 'Labs 전적'])

    async def test_cuts_only_for_high_tier_on_ranking_server(self):
        base = rank.TierSystem.TIERS["미스릴"]["base"]
        for server, mmr, expected in ((rank.RANKING_SERVER, base, (9000, 8000)), (rank.RANKING_SERVER, base - 1, (None, None)),
                                      ('other', base, (None, None))):
            with self.subTest(server=server, mmr=mmr), \
                 mock.patch.multiple(rank, get_ranked_season=mock.AsyncMock(return_value=(41, '정규 시즌 13')),
                                     fetch_user_stats_solo=mock.AsyncMock(return_value={'mmr': mmr}),
                                     fetch_user_rank=mock.AsyncMock(), fetch_recent_ranked=mock.AsyncMock(),
                                     rank_server=mock.Mock(return_value=server),
                                     board_cuts=mock.Mock(return_value=(9000, 8000)), create_rank_layout=mock.DEFAULT) as made:
                await rank.build_rank_view(None, 'foo', buttons=False, user_id='1')
            self.assertEqual(made['create_rank_layout'].call_args.args[4], expected)


if __name__ == '__main__':
    unittest.main()
