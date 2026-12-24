import io
import unittest
from unittest import mock

import helpers  # noqa: F401
from PIL import Image

from commands import ranking
from utils import cards, visual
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

    async def test_find_does_not_call_a_failed_lookup_unranked(self):
        view, interaction = await self.find('u1', None)
        view.update_page.assert_not_called()
        self.assertIn('불러오지 못했습니다', helpers.text_of(interaction.followup.send.call_args.kwargs['view']))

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

    def users(self, start=1, count=10):
        return [ranking.RankUser(i, f'u{i}', 9000 - i, 100, 20, 3.5, 6, 2) for i in range(start, start + count)]

    def drawing(self, card=None):
        card = card or mock.Mock(return_value=b'image')
        for target, name, value in ((cards, 'ranking_card', card), (cards, 'player_skins', mock.AsyncMock(return_value={6: 1006002})),
                                    (cards, 'character_art', mock.AsyncMock(return_value=b'art')),
                                    (cards, 'character_face', mock.AsyncMock(return_value=b'face'))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        return card

    async def test_image_leads_with_top_or_me(self):
        card, view = self.drawing(), self.view()
        view.page_cache = {1: self.users(), 2: self.users(11)}
        await view.build()
        self.assertEqual((card.call_args.args[3], card.call_args.args[5]), (0, False))
        self.assertEqual(visual.attached(view), {'ranking.webp': b'image'})
        cards.character_art.assert_awaited_once_with(6, 1006002)
        self.assertEqual([c.args[1] for c in cards.character_face.await_args_list], [1006002] + [None] * 9)
        view.highlight, view.current_page = 'u13', 2
        await view.build()
        self.assertEqual((card.call_args.args[3], card.call_args.args[5]), (2, True))
        view.current_page = 1
        await view.build()
        self.assertEqual(card.call_count, 2)

    async def test_text_when_drawing_fails(self):
        self.drawing(mock.Mock(side_effect=OSError))
        view = self.view()
        view.page_cache = {1: self.users()}
        await view.build()
        text = "\n".join(c.content for c in view.walk_children() if isinstance(c, ranking.ui.TextDisplay))
        self.assertIn('**u1**  8,999 RP  ▲2', text)
        self.assertEqual(visual.attached(view), {})

    async def test_later_click_wins_while_drawing(self):
        self.drawing()
        view = self.view()
        view.page_cache = {1: self.users(), 2: self.users(11)}
        interaction = mock.Mock(edit_original_response=mock.AsyncMock())

        async def skins(_):
            view.current_page = 2
            return {}
        cards.player_skins.side_effect = skins
        await view._show(interaction)
        interaction.edit_original_response.assert_not_awaited()

    async def test_guild_pages(self):
        card, view = self.drawing(), self.view()
        view.guild_rows = [ranking.GuildUser(f'멤버{u.rank}', u, '골드 4', '상위 40.00%') for u in self.users(1, 10)]
        view.guild_name, view.show_guild, view.guild_complete = '새벽반', True, False
        interaction = mock.Mock(data={'custom_id': 'next'})
        interaction.response.defer = interaction.edit_original_response = mock.AsyncMock()
        ranking._clicks.clear()
        await view.interaction_check(interaction)
        title, notes, rows = card.call_args.args[:3]
        self.assertEqual((title, notes, [r.member for r in rows]), ('새벽반 순위', ['시즌', '등록 멤버 10명'], ['멤버9', '멤버10']))
        self.assertEqual([b.label for b in view.walk_children() if isinstance(b, ranking.ui.Button)], ['◀', '2/2', '▶', '아시아1 랭킹'])
        self.assertTrue(any('일부 멤버' in c.content for c in view.walk_children() if isinstance(c, ranking.ui.TextDisplay)))

    def test_card_fits_every_page(self):
        def rows(start, count, **kw):
            return [cards.Standing(i, '가나다라마바사아자차카타파하거너', 11031, 1204, 1204, 10.0, '10', '▼99', **kw) for i in range(start, start + count)]
        for given, tiers in ((rows(1, 10), False), (rows(991, 10), False), (rows(1, 1), False), (rows(1, 8, member='긴 별명' * 8, place='아시아1 1,000위'), True)):
            image = Image.open(io.BytesIO(cards.ranking_card('아주 긴 서버 이름을 쓰는 곳 순위', ['정규 시즌 13'], given, 0, None, True, tiers)))
            self.assertEqual(image.width, 2160)
            # PC 디스코드에서 폭 550px을 유지하는 높이
            self.assertLessEqual(image.height, 1374)

    def test_change_only_within_recorded_ranks(self):
        before = {f'u{i}': i for i in range(1, 101)}
        self.assertEqual(ranking.rank_change(before, 'u95', 105), -10)
        self.assertEqual(ranking.rank_change(before, 'new', 100), ranking.NEW_ENTRY)
        self.assertIsNone(ranking.rank_change(before, 'new', 101))
        self.assertIsNone(ranking.rank_change(None, 'u1', 1))


if __name__ == '__main__':
    unittest.main()
