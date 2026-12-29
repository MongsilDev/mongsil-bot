import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

import discord
import helpers  # noqa: F401

from commands import recap
from commands.season import KST
from utils import cards, visual
from utils.errors import NoRankedStatsError

STATS = {'nickname': 'Foo', 'mmr': 6454, 'totalGames': 412, 'totalWins': 54, 'averageRank': 4.6,
         'characterStats': [{'characterCode': 6, 'totalGames': 350, 'wins': 39}, {'characterCode': 7, 'totalGames': 52, 'wins': 11}]}
NOW = datetime.now(KST)


def labs(start):
    return {'from': (start + timedelta(hours=1)).timestamp() * 1000, 'to': time.time() * 1000, 'n': 412, 'hours': 137.6, 'high': 6812,
            'combos': [{'key': 'Nadine', 'name': '나딘', 'weaponName': '활', 'n': 300, 'win': 11.2}, {'key': 'Hyunwoo', 'name': '현우', 'weaponName': '글러브', 'n': 52, 'win': 21.1}]}


class RecapTest(unittest.IsolatedAsyncioTestCase):
    def build(self, answer=None, start=NOW - timedelta(days=30), end=NOW + timedelta(days=30), **patches):
        stack = {'get_ranked_season': mock.AsyncMock(return_value=(41, '정규 시즌 13')), 'season_period': mock.AsyncMock(return_value=(start, end)),
                 'fetch_user_stats_solo': mock.AsyncMock(return_value=STATS), 'fetch_user_rank': mock.AsyncMock(return_value=None),
                 'labs_tier': mock.Mock(title_of=lambda code, weapon, name: f'{weapon} {name}' if code == 6 else name), 'labs_recap': mock.AsyncMock(return_value=answer), **patches}
        self.art = mock.AsyncMock(return_value=None)
        for target, name, value in [(recap, k, v) for k, v in stack.items()] + [
                (cards, 'player_skins', mock.AsyncMock(return_value={6: 1006002})), (cards, 'character_art', self.art),
                (cards, 'character_face', mock.AsyncMock(return_value=None))]:
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.card = mock.Mock(side_effect=cards.rank_card)
        patch = mock.patch.object(cards, 'rank_card', self.card)
        patch.start()
        self.addCleanup(patch.stop)
        return recap.build_recap(mock.Mock(), 'foo', 'u1')

    async def test_card_from_labs(self):
        start = NOW - timedelta(days=30)
        view = await self.build(labs(start), start)
        args = self.card.call_args.args
        self.assertEqual(args[1], '정규 시즌 13 진행 중')
        self.assertEqual(args[7], [('게임', '412'), ('1위', '54회'), ('평균 순위', '4.6위'), ('최고 RP', '6,812'), ('플레이 시간', '138시간')])
        self.assertEqual([m[:2] for m in args[11]], [('활 나딘', [('300게임', '승률 11%')]), ('현우', [('52게임', '승률 21%')])])
        self.art.assert_awaited_once_with(6, 1006002)
        self.assertEqual(list(visual.attached(view)), ['recap.webp'])
        button, = (b for b in view.walk_children() if isinstance(b, discord.ui.Button))
        self.assertEqual(button.label, 'Labs 전적')
        self.assertIn('/er/search?n=Foo&', button.url)

    async def test_without_labs(self):
        view = await self.build(None, end=NOW - timedelta(days=1))
        args = self.card.call_args.args
        self.assertEqual(args[1], '정규 시즌 13 결산')
        self.assertEqual(args[7][2:], [('평균 순위', '4.6위')])
        self.assertEqual([m[:2] for m in args[11]], [('나딘', [('350게임', '승률 11%')]), ('현우', [('52게임', '승률 21%')])])
        self.assertFalse([b for b in view.walk_children() if isinstance(b, discord.ui.Button)])

    async def test_labs_still_on_previous_season(self):
        await self.build(labs(NOW - timedelta(days=90)))
        self.assertEqual(self.card.call_args.args[7][-1][0], '평균 순위')
        self.art.assert_awaited_once_with(6, None)

    async def test_mostly_other_server(self):
        start = NOW - timedelta(days=30)
        await self.build(labs(start) | {'n': 350}, start)
        args = self.card.call_args.args
        self.assertEqual(args[7][-1][0], '평균 순위')
        self.assertEqual([m[:2] for m in args[11]], [('나딘', [('350게임', '승률 11%')]), ('현우', [('52게임', '승률 21%')])])

    async def test_text_when_drawing_fails(self):
        pending = self.build(labs(NOW - timedelta(days=30)))
        self.card.side_effect = OSError
        view = await pending
        text = "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))
        self.assertIn('**6,454** RP', text)
        self.assertIn('활 나딘 300게임 승률 11%', text)

    async def test_no_ranked_games(self):
        with self.assertRaises(NoRankedStatsError) as caught:
            await self.build(fetch_user_stats_solo=mock.AsyncMock(side_effect=NoRankedStatsError('none')))
        self.assertEqual(caught.exception.user_message, '정규 시즌 13 랭크 기록이 없습니다.')


if __name__ == '__main__':
    unittest.main()
