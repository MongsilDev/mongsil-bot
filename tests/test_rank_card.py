import asyncio
import unittest
from unittest import mock

import discord
import helpers  # noqa: F401

from commands import rank
from utils.errors import APIError, NoRankedStatsError


class RankCardTest(unittest.IsolatedAsyncioTestCase):
    async def test_labs_link_uses_api_nickname(self):
        view = rank.create_rank_layout('foo', {'nickname': '활나딘', 'mmr': 6842}, None, '정규 시즌 13')
        links = {b.label: b.url for b in view.walk_children()
                 if isinstance(b, discord.ui.Button) and b.style == discord.ButtonStyle.link}
        self.assertEqual(links['Labs 전적'], 'https://labs.mongsil.dev/er/search?n=%ED%99%9C%EB%82%98%EB%94%98'
                         '&utm_source=mongsilbot&utm_medium=discord&utm_campaign=rank')
        self.assertEqual(list(links), ['Labs 전적', 'DAK.GG'])

    async def test_cuts_only_for_high_tier_on_ranking_server(self):
        base = rank.TierSystem.TIERS["미스릴"]["base"]
        for server, mmr, expected in ((rank.RANKING_SERVER, base, (9000, 8000)), (rank.RANKING_SERVER, base - 1, (None, None)),
                                      ('other', base, (None, None))):
            with self.subTest(server=server, mmr=mmr), \
                 mock.patch.multiple(rank, get_ranked_season=mock.AsyncMock(return_value=(41, '정규 시즌 13')),
                                     fetch_user_stats_solo=mock.AsyncMock(return_value={'mmr': mmr}),
                                     fetch_user_rank=mock.AsyncMock(), fetch_recent_ranked=mock.AsyncMock(),
                                     rank_server=mock.Mock(return_value=server),
                                     current_cuts=mock.Mock(return_value=(9000, 8000)), create_rank_card=mock.AsyncMock()):
                await rank.build_rank_view(None, 'foo', buttons=False, user_id='1')
                self.assertEqual(rank.create_rank_card.call_args.args[4], expected)

    async def recent(self, *pages, total=99):
        get = mock.AsyncMock(side_effect=[{'userGames': [{'matchingMode': mode, 'seasonId': season, 'mmrAfter': 5000} for mode, season in page],
                                           'next': 1} for page in pages])
        games = await rank.fetch_recent_ranked(mock.Mock(api_client=mock.Mock(get=get)), 'u1', 43,
                                               asyncio.ensure_future(mock.AsyncMock(return_value={'totalGames': total})()))
        return len(games), get.await_count

    async def test_recent_games_read_past_normal_games(self):
        normal, mixed = [(2, 0)] * 10, [(3, 43)] * 5 + [(2, 0)] * 5
        self.assertEqual(await self.recent(mixed, normal, mixed, mixed, mixed, mixed), (20, 5))
        self.assertEqual(await self.recent(mixed, [(3, 43)] * 2 + [(3, 41)] * 8, normal), (7, 2))
        self.assertEqual(await self.recent(mixed, normal, mixed, normal, total=10), (10, 3))

    async def previous(self, *stats, user_rank=None, season=(41, '정규 시즌 12')):
        """이번 시즌, 지난 시즌 통계 응답을 차례로 주고 카드와 순위 조회를 돌려줌"""
        fetch_rank = mock.AsyncMock(return_value=user_rank)
        with mock.patch.multiple(rank, get_ranked_season=mock.AsyncMock(return_value=(43, '정규 시즌 13')),
                                 previous_ranked_season=mock.AsyncMock(return_value=season),
                                 fetch_user_stats_solo=mock.AsyncMock(side_effect=stats),
                                 fetch_user_rank=fetch_rank, fetch_recent_ranked=mock.AsyncMock(return_value=[])):
            view = await rank.build_rank_view(mock.Mock(), 'foo', user_id='u1')
        text = "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))
        return view, text, fetch_rank

    async def test_previous_season_when_no_stats(self):
        view, text, fetch_rank = await self.previous(NoRankedStatsError('x'), {'nickname': 'Foo', 'mmr': 6842, 'seasonId': 41})
        self.assertIn('정규 시즌 12 메테오라이트 3\n**6,842** RP', text)
        self.assertIn('이번 시즌 랭크 기록이 없습니다.', text)
        self.assertEqual(view.uid, 'u1')
        self.assertEqual([c.args[2] for c in fetch_rank.call_args_list], [43])

    async def test_previous_season_top_tier_uses_server_rank(self):
        _, text, fetch_rank = await self.previous(
            NoRankedStatsError('x'), {'nickname': 'Foo', 'mmr': 9100, 'rank': 1500, 'rankSize': 9000, 'seasonId': 41},
            user_rank={'serverRank': 250, 'rewardServerCode': 10})
        self.assertIn('정규 시즌 12 이터니티\n**9,100** RP | 아시아1 250위', text)
        self.assertEqual([c.args[2] for c in fetch_rank.call_args_list], [43, 41])

    async def test_no_previous_record_keeps_notice(self):
        for second in (NoRankedStatsError('y'), APIError('z')):
            with self.subTest(second=second), self.assertRaises(NoRankedStatsError) as caught:
                await self.previous(NoRankedStatsError('x', '안내'), second)
            self.assertEqual(caught.exception.user_message, '안내')
        with self.assertRaises(NoRankedStatsError):
            await self.previous(NoRankedStatsError('x'), season=None)


if __name__ == '__main__':
    unittest.main()
