import asyncio
import io
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import aiohttp
import discord
import helpers  # noqa: F401
from PIL import Image

from commands import concurrent, playtime, rank
from utils import cards, visual
from web.discord_render import render_view

STATS = {'nickname': 'Foo', 'mmr': 6454, 'totalGames': 412, 'totalWins': 54, 'averageRank': 4.6,
         'characterStats': [{'characterCode': 21, 'totalGames': 52, 'wins': 11}, {'characterCode': 90, 'totalGames': 350, 'wins': 39},
                            {'characterCode': 1, 'totalGames': 0}]}
RECENT = [{'gameRank': p, 'mmrBefore': 6454 - 10 * (i + 1), 'mmrAfter': 6454 - 10 * i} for i, p in enumerate([1] * 5 + [4] * 7)]


def text(view):
    return "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))


def labels(view):
    return [b.label for b in view.walk_children() if isinstance(b, discord.ui.Button)]


def gallery(view):
    return next(c for c in view.walk_children() if isinstance(c, discord.ui.MediaGallery)).items[0]


def broken(*_args):
    raise OSError('font')


class ImageCardTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for patch in (mock.patch.object(cards, 'character_art', mock.AsyncMock(return_value=None)),
                      mock.patch.object(cards.logger, 'error')):
            patch.start()
            self.addCleanup(patch.stop)

    async def rank(self, **stats):
        card = ('Foo', {**STATS, **stats}, None, '정규 시즌 13', (None, None), RECENT, mock.Mock())
        with mock.patch.multiple(rank, get_ranked_season=mock.AsyncMock(return_value=(43, '정규 시즌 13')),
                                 fetch_user_stats_solo=mock.AsyncMock(return_value=card[1]),
                                 fetch_user_rank=mock.AsyncMock(return_value=None),
                                 fetch_recent_ranked=mock.AsyncMock(return_value=RECENT)):
            return await rank.build_rank_view(card[-1], 'Foo', user_id='u1')

    async def test_rank_image_and_record_button(self):
        view = await self.rank()
        self.assertEqual(labels(view), ['시즌 기록', '플탐', 'Labs 전적', 'DAK.GG'])
        self.assertEqual((view.uid, view.nickname, text(view)), ('u1', 'Foo', ''))
        self.assertEqual(gallery(view).description, 'Foo, 메테오라이트 4, 6,454 RP, 메테오라이트 3까지 246 RP, 최근 10게임 +100 RP')
        self.assertEqual(Image.open(io.BytesIO(visual.attached(view)['rank.webp'])).size, (1080, 624))
        cards.character_art.assert_awaited_once_with(90)

        interaction = mock.Mock(response=mock.Mock(send_message=mock.AsyncMock()))
        await view.record_button.callback(interaction)
        sent = interaction.response.send_message.call_args.kwargs
        self.assertTrue(sent['ephemeral'])
        record = text(sent['view'])
        self.assertIn('**412**게임 | 승률 **13%**', record)
        self.assertLess(record.index('350게임'), record.index('52게임'))
        self.assertEqual(record.count('게임 | 승률'), 3)

    async def test_rank_text_card_when_drawing_fails(self):
        with mock.patch.object(cards, 'rank_card', broken):
            view = await self.rank()
        self.assertIn('메테오라이트 4 **6,454** RP', text(view))
        self.assertIn('승률 **13%**', text(view))
        self.assertEqual(labels(view), ['플탐', 'Labs 전적', 'DAK.GG'])

    def stats(self):
        days = [date(2026, 12, 23) - timedelta(days=i) for i in range(7)]
        return playtime.PlayTimeStats(total_seconds=9000, daily_stats=dict(zip(days, [600, 8400, 0, 0, 0, 0, 0])), games_played=8,
                                      mode_counts={'랭크': 8}, nickname='Foo', hourly=[[0] * 24 for _ in range(6)] + [[600] + [0] * 23],
                                      previous_seconds=3000, longest=None)

    async def test_playtime_image_and_hours_button(self):
        view = await playtime.create_playtime_card(self.stats())
        self.assertEqual(labels(view), ['시간대', 'DAK.GG'])
        self.assertEqual(gallery(view).description, 'Foo, 최근 7일 플레이 시간 2시간 30분, 이전 7일보다 1시간 40분 많음')
        interaction = mock.Mock(response=mock.Mock(send_message=mock.AsyncMock()))
        await view.hours_button.callback(interaction)
        sent = interaction.response.send_message.call_args.kwargs
        self.assertTrue(sent['ephemeral'])
        self.assertEqual([f.filename for f in sent['files']], ['hours.png'])
        self.assertIn('하루 평균 **21분** | 게임당 **19분**', text(sent['view']))

    async def test_playtime_text_card_when_drawing_fails(self):
        with mock.patch.object(cards, 'playtime_card', broken), mock.patch.object(cards, 'hours_chart', broken):
            view = await playtime.create_playtime_card(self.stats())
            hours = await playtime.create_hours_layout(self.stats())
        self.assertIn('# 2시간 30분\n-# 최근 7일 | 이전 7일보다 **1시간 40분** 많음 | 8게임', text(view))
        self.assertIn('하루 평균', text(hours))
        self.assertEqual(visual.files_of(hours), [])

    async def test_playtime_total_bars_and_average_agree(self):
        stats = self.stats()
        seconds = [8389, 6932, 16404, 2845, 7195, 5691, 2696]
        stats = stats._replace(daily_stats=dict(zip(sorted(stats.daily_stats), seconds)), total_seconds=sum(seconds))
        with mock.patch.object(cards, 'playtime_card', side_effect=cards.playtime_card) as drawn:
            await playtime.create_playtime_card(stats)
        minutes, days = drawn.call_args.args[1], drawn.call_args.args[3]
        self.assertEqual((minutes, sum(round(d[1] / 60) for d in days)), (13 * 60 + 56,) * 2)
        self.assertIn('하루 평균 **1시간 59분**', playtime._detail(stats))

    async def test_concurrent_week_chart(self):
        now = datetime.now(timezone.utc)
        data = concurrent.ConcurrentData.__new__(concurrent.ConcurrentData)
        data.data = [(now - timedelta(days=9), 99999)] + [(now - timedelta(hours=h), 5000 + h) for h in range(167, 0, -1)]
        with mock.patch.object(concurrent, 'concurrent_data', data), \
             mock.patch.object(cards, 'week_chart', side_effect=cards.week_chart) as drawn:
            view = await concurrent.create_concurrent_layout(6000)
            self.assertEqual(drawn.call_args.args[1][1], 6000)
            drawn.side_effect = broken
            fallback = await concurrent.create_concurrent_layout(6000)
            data.data = []
            alone = await concurrent.create_concurrent_layout(6000)
        self.assertIn('# 6,000명', text(view))
        self.assertEqual(Image.open(io.BytesIO(visual.attached(view)['concurrent.png'])).size, (1080, 450))
        self.assertEqual(Image.open(io.BytesIO(visual.attached(fallback)['concurrent.png'])).size, (720, 260))
        self.assertEqual(visual.attached(alone), {})

    async def test_web_preview_uses_image_size_and_alt(self):
        html = render_view(await self.rank())
        self.assertIn('width="1080" height="624"', html)
        self.assertIn('alt="Foo, 메테오라이트 4,', html)


class CharacterArtTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cards._art.clear()

    async def test_failure_is_remembered(self):
        for error in (asyncio.TimeoutError(), aiohttp.ClientConnectionError()):
            cards._art.clear()
            get = mock.Mock(side_effect=error)
            with mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(return_value=SimpleNamespace(get=get))):
                self.assertIsNone(await cards.character_art(90))
                self.assertIsNone(await cards.character_art(90))
            self.assertEqual(get.call_count, 1)

    async def test_error_page_is_not_kept_as_image(self):
        for kind, expected in (('text/html', None), ('image/webp', b'x')):
            cards._art.clear()
            response = mock.MagicMock()
            response.__aenter__.return_value = SimpleNamespace(status=200, content_type=kind, read=mock.AsyncMock(return_value=b'x'))
            session = SimpleNamespace(get=mock.Mock(return_value=response))
            with mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(return_value=session)):
                self.assertEqual(await cards.character_art(90), expected)

    async def test_unknown_character(self):
        self.assertIsNone(await cards.character_art(99999))


if __name__ == '__main__':
    unittest.main()
