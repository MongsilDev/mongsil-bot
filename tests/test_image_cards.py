import asyncio
import io
import math
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import aiohttp
import discord
import helpers  # noqa: F401
from PIL import Image

from commands import concurrent, playtime, rank, season
from utils import cards, visual
from web.discord_render import render_view

STATS = {'nickname': 'Foo', 'mmr': 6454, 'totalGames': 412, 'totalWins': 54, 'totalTeamKills': 3667, 'averageRank': 4.6,
         'characterStats': [{'characterCode': 21, 'totalGames': 52, 'wins': 11}, {'characterCode': 90, 'totalGames': 350, 'wins': 39},
                            {'characterCode': 1, 'totalGames': 0}]}
RECENT = [{'gameRank': p, 'mmrBefore': 6454 - 10 * (i + 1), 'mmrAfter': 6454 - 10 * i} for i, p in enumerate([1] * 5 + [4] * 7)]


def text(view):
    return "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))


def labels(view):
    return [b.label for b in view.walk_children() if isinstance(b, discord.ui.Button)]


def gallery(view):
    return next(c for c in view.walk_children() if isinstance(c, discord.ui.MediaGallery)).items[0]


def sizes(view):
    return {name: Image.open(io.BytesIO(data)).size for name, data in visual.attached(view).items()}


def broken(*_args):
    raise OSError('font')


class SkinArtTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patch = mock.patch.object(cards, 'labs_faces', mock.AsyncMock(return_value={'1090001': [[200, 200, 40]]}))
        patch.start()
        self.addCleanup(patch.stop)

    async def test_base_picture_when_skin_is_missing(self):
        with mock.patch.object(cards, 'labs_image', mock.AsyncMock(side_effect=lambda name: None if 'skin' in name else name.encode())):
            self.assertEqual(await cards.character_art(90, 1090002), await cards.character_art(90))
            self.assertEqual(await cards.character_face(90, 1090002), await cards.character_face(90))
        with mock.patch.object(cards, 'labs_image', mock.AsyncMock(side_effect=lambda name: name.encode())):
            self.assertEqual(await cards.character_art(90, 1090002), (b'skin-half-lg/1090002.v1', ()))
            self.assertEqual(await cards.character_face(90, 1090002), (b'skin/1090002.v2', ()))
            self.assertEqual(await cards.character_face(90, 1090001), (b'skin-half-lg/1090001.v1', [[200, 200, 40]]))

    async def test_labs_silent(self):
        with mock.patch.dict('os.environ', LABS_BOT_TOKEN='t'), \
             mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(side_effect=aiohttp.ClientError)):
            self.assertEqual(await cards.player_skins('Foo'), {})
        response = mock.MagicMock(status=200, json=mock.AsyncMock(return_value={'skins': None}))
        response.__aenter__.return_value = response
        with mock.patch.dict('os.environ', LABS_BOT_TOKEN='t'), \
             mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(return_value=mock.Mock(get=mock.Mock(return_value=response)))):
            self.assertEqual(await cards.player_skins('Foo'), {})

    async def test_labs_record(self):
        response = mock.MagicMock(status=200, json=mock.AsyncMock())
        response.__aenter__.return_value = response
        with mock.patch.dict('os.environ', LABS_BOT_TOKEN='t'), \
             mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(return_value=mock.Mock(get=mock.Mock(return_value=response)))):
            for average, expected in (({'n': 3, 'tk': 5, 'dmg': 4000, 'chars': {'6': {'n': 3, 'tk': 5, 'dmg': 4000}}}, (3, 4000, {6: (5, 4000)})), (None, None)):
                response.json.return_value = {'skins': {'6': 1006002}, 'average': average}
                self.assertEqual(await cards.player_record('Foo'), ({6: 1006002}, expected))
                self.assertEqual(await cards.player_skins('Foo'), {6: 1006002})


class ImageCardTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for patch in (mock.patch.object(cards, 'character_art', mock.AsyncMock(return_value=None)),
                      mock.patch.object(cards, 'character_face', mock.AsyncMock(return_value=None)),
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

    async def test_rank_images(self):
        with mock.patch.object(cards, 'rank_card', side_effect=cards.rank_card) as drawn:
            view = await self.rank()
        self.assertEqual(labels(view), ['플레이 시간', 'Labs 전적', 'DAK.GG'])
        self.assertEqual((view.uid, view.nickname, text(view)), ('u1', 'Foo', ''))
        self.assertIsNone(gallery(view).description)
        self.assertEqual(sizes(view), {'rank.webp': (2160, 1278)})
        cards.character_art.assert_awaited_once_with(90, None)
        self.assertEqual(drawn.call_args.args[7], [('게임', '412'), ('승률', '13.1%'), ('평균 순위', '4.6위'), ('평균 TK', '8.9'), ('평균 킬', '0.0'), ('평균 어시', '0.0')])
        self.assertEqual([m[1] for m in drawn.call_args.args[11]], [[('350게임', '승률 11%')], [('52게임', '승률 21%')]])

    async def test_most_used_skin(self):
        with mock.patch.object(cards, 'player_record', mock.AsyncMock(return_value=({90: 1090002}, None))):
            await self.rank()
        cards.character_art.assert_awaited_once_with(90, 1090002)
        self.assertEqual([c.args for c in cards.character_face.await_args_list], [(90, 1090002), (21, None)])

    async def averages(self, games, chars, days=30):
        """Labs가 준 평균으로 그린 카드의 시즌 수치 끝 칸, 실험체 수치 줄, 크기"""
        record = mock.AsyncMock(return_value=({}, cards.Averages(games, 14820.5, chars)))
        period = mock.AsyncMock(return_value=(datetime.now(timezone.utc) - timedelta(days=days), None))
        with mock.patch.object(cards, 'player_record', record), mock.patch.object(rank, 'season_period', period), \
             mock.patch.object(cards, 'rank_card', side_effect=cards.rank_card) as drawn:
            view = await self.rank()
        return drawn.call_args.args[7][-1], [m[1][1:] for m in drawn.call_args.args[11]], sizes(view)['rank.webp']

    async def test_labs_averages(self):
        both = {90: (9.45, 13210.4), 21: (8.0, 940.0)}
        self.assertEqual(await self.averages(411, both), (('평균 딜', '14,821'), [[('TK 9.4', '딜 13,210')], [('TK 8.0', '딜 940')]], (2160, 1350)))
        self.assertEqual(await self.averages(412, {90: both[90]}), (('평균 딜', '14,821'), [[], []], (2160, 1278)))
        # 집계가 덜 되었거나 지난 시즌을 집계한 Labs 값
        for games, days in ((300, 30), (900, 30), (412, .5)):
            self.assertEqual(await self.averages(games, both, days), (('평균 어시', '0.0'), [[], []], (2160, 1278)))

    async def test_rank_without_recent_games(self):
        with mock.patch.object(sys.modules[__name__], 'RECENT', []):
            view = await self.rank()
            alone = await self.rank(characterStats=[])
        self.assertEqual((sizes(view), sizes(alone)), ({'rank.webp': (2160, 894)}, {'rank.webp': (2160, 672)}))

    def test_flow_from_first_game_of_season(self):
        self.assertEqual(rank.flow([{'gameRank': 8, 'mmrBefore': 0, 'mmrAfter': 120}]), ([8], 0, 120))
        self.assertEqual(rank.flow([{'gameRank': 8, 'mmrAfter': 120}]), ([8], 120, 0))

    def test_given_up_game_loses_entry_rp(self):
        games = [{'gameRank': 7, 'mmrBefore': 6500, 'mmrAfter': 0, 'mmrLossEntryCost': -68}, {'gameRank': 2, 'mmrBefore': 6480, 'mmrAfter': 6500}]
        self.assertEqual(rank.flow(games), ([2, 7], 6480, -48))

    def test_half_rounds_up_like_labs(self):
        self.assertEqual([visual.fixed(12.5), visual.fixed(4.25, 1), visual.fixed(4.04, 1), visual.fixed(0)], ['13', '4.3', '4.0', '0'])

    async def test_rank_text_card_when_drawing_fails(self):
        with mock.patch.object(cards, 'rank_card', broken):
            view = await self.rank()
        self.assertIn('메테오라이트 4 **6,454** RP', text(view))
        self.assertIn('승률 **13.1%**', text(view))
        self.assertEqual(labels(view), ['플레이 시간', 'Labs 전적', 'DAK.GG'])

    def stats(self):
        days = [date(2026, 12, 23) - timedelta(days=i) for i in range(7)]
        return playtime.PlayTimeStats(total_seconds=9000, daily_stats=dict(zip(days, [600, 8400, 0, 0, 0, 0, 0])), games_played=8,
                                      mode_counts={'랭크': 8}, nickname='Foo', hourly=[[0] * 24 for _ in range(6)] + [[600] + [0] * 23],
                                      previous_seconds=3000, longest=None)

    async def test_playtime_images(self):
        with mock.patch.object(cards, 'playtime_card', side_effect=cards.playtime_card) as drawn:
            view = await playtime.create_playtime_card(self.stats())
            several = await playtime.create_playtime_card(self.stats()._replace(mode_counts={'랭크': 6, '일반': 2}))
            await playtime.create_playtime_card(self.stats()._replace(
                mode_counts={'랭크': 10, '일반': 20, '코발트': 30, '유니온 대전': 1, '론울프': 12, '럼블 아웃': 2, '기타': 3}))
        self.assertEqual(labels(view), ['DAK.GG'])
        self.assertIsNone(gallery(view).description)
        self.assertEqual(list(sizes(view)), ['playtime.webp'])
        self.assertEqual(drawn.call_args_list[0].args[3:5], ([('게임', '8'), ('하루 평균', '21분'), ('게임당', '19분')], []))
        self.assertEqual(drawn.call_args_list[1].args[4], [('랭크', '6'), ('일반', '2')])
        self.assertEqual(drawn.call_args_list[2].args[4], [('랭크', '10'), ('일반', '20'), ('코발트', '30'), ('론울프', '12'), ('기타', '6')])
        self.assertGreater(sizes(several)['playtime.webp'][1], sizes(view)['playtime.webp'][1])
        # PC 디스코드는 550x350보다 긴 그림을 줄여서 표시
        self.assertLessEqual(sizes(several)['playtime.webp'][1], cards.W * cards.SCALE * 350 / 550)

    async def test_playtime_text_card_when_drawing_fails(self):
        with mock.patch.object(cards, 'playtime_card', broken):
            view = await playtime.create_playtime_card(self.stats())
        self.assertIn('# 2시간 30분\n-# 최근 7일 | 이전 7일 대비 **+1시간 40분** | 8게임', text(view))
        self.assertIn('하루 평균 **21분** | 게임당 **19분**', text(view))

    async def test_playtime_total_and_average_agree(self):
        stats = self.stats()
        seconds = [8389, 6932, 16404, 2845, 7195, 5691, 2696]
        stats = stats._replace(daily_stats=dict(zip(sorted(stats.daily_stats), seconds)), total_seconds=sum(seconds))
        with mock.patch.object(cards, 'playtime_card', side_effect=cards.playtime_card) as drawn:
            await playtime.create_playtime_card(stats)
        self.assertEqual(drawn.call_args.args[1], 13 * 60 + 56)
        self.assertIn(('하루 평균', '1시간 59분'), drawn.call_args.args[3])
        self.assertIn('하루 평균 **1시간 59분**', playtime._detail(stats))

    async def test_concurrent_week_chart(self):
        now = datetime.now(timezone.utc)
        data = concurrent.ConcurrentData.__new__(concurrent.ConcurrentData)
        data.data = [(now - timedelta(days=9), 99999)] + [(now - timedelta(hours=h), 5000 + h) for h in range(167, 0, -1)]
        with mock.patch.object(concurrent, 'concurrent_data', data), \
             mock.patch.object(cards, 'concurrent_card', side_effect=cards.concurrent_card) as drawn:
            view = await concurrent.create_concurrent_layout(6000)
            count, stats, points = drawn.call_args.args
            drawn.side_effect = broken
            fallback = await concurrent.create_concurrent_layout(6000)
            data.data = []
            alone = await concurrent.create_concurrent_layout(6000)
        self.assertEqual((count, points[-1][1]), (6000, 6000))
        self.assertEqual([v for _, v in stats[1:]], ['6,000명', '5,001명'])
        self.assertEqual(sizes(view), {'concurrent.webp': (2160, 1170)})
        self.assertEqual(text(view), '')
        self.assertIn('# 6,000명', text(fallback))
        self.assertIn('**5,001명**', text(fallback))
        self.assertIn('# 6,000명', text(alone))

    async def test_season_dates_are_text(self):
        now = datetime.now(season.KST).replace(hour=12, minute=0, second=0, microsecond=0)
        note = lambda version, days: season.PatchNote(version, now + timedelta(days=days), 'https://example.com')
        card = lambda start, end, notes: season.create_season_layout(
            season.SeasonInfo(43, now + timedelta(days=start), now + timedelta(days=end), '정규 시즌 13'), notes)
        view = await card(-30, 40, [note('13.1', -30), note('13.2', -10)])
        self.assertEqual(sizes(view), {'season.webp': (2160, 912)})
        coming = season.expected_patches([note('13.1', -30), note('13.2', -10)], now + timedelta(days=40))[0].applied
        with mock.patch.object(cards, 'season_card', broken):
            fallback = text(await card(-30, 40, [note('13.1', -30), note('13.2', -10)]))
            self.assertIn('**40**일 남음', fallback)
            self.assertIn(f'다음 패치 13.3 {coming.month}월 {coming.day}일 오후 12시 예상', fallback)
            self.assertIn('**5**일 뒤 시작', text(await card(5, 90, [])))
            self.assertIn('**시즌 종료**', text(await card(-90, -1, [])))
        for start, end in ((5, 90), (-90, -1), (-90, 0)):
            self.assertEqual(sizes(await card(start, end, [])), {'season.webp': (2160, 912)})

    async def test_web_preview_uses_image_size(self):
        html = render_view(await self.rank())
        self.assertIn('width="2160" height="1278"', html)


class CharacterArtTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cards._art.clear()
        patch = mock.patch.object(cards, 'labs_faces', mock.AsyncMock(return_value={}))
        patch.start()
        self.addCleanup(patch.stop)

    async def test_failure_is_remembered(self):
        for error in (asyncio.TimeoutError(), aiohttp.ClientConnectionError()):
            cards._art.clear()
            get = mock.Mock(side_effect=error)
            with mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(return_value=SimpleNamespace(get=get))):
                self.assertIsNone(await cards.character_art(90))
                asked = get.call_count
                self.assertIsNone(await cards.character_art(90))
            self.assertEqual(get.call_count, asked)

    async def test_error_page_is_not_kept_as_image(self):
        for kind, expected in (('text/html', None), ('image/webp', (b'x', ()))):
            cards._art.clear()
            response = mock.MagicMock()
            response.__aenter__.return_value = SimpleNamespace(status=200, content_type=kind, read=mock.AsyncMock(return_value=b'x'))
            session = SimpleNamespace(get=mock.Mock(return_value=response))
            with mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(return_value=session)):
                self.assertEqual(await cards.character_art(90), expected)

    async def test_unknown_character(self):
        self.assertIsNone(await cards.character_art(99999))


class FaceTest(unittest.IsolatedAsyncioTestCase):
    # 데비&마를렌, 얼굴이 가장 큰 스킨, 왼쪽과 오른쪽 끝, 세로가 짧은 그림, 자리를 모르는 그림
    ARTS = ((576, [[119, 275, 39], [269, 202, 35]]), (576, [[201, 207, 59]]), (500, [[120, 145, 40]]), (576, [[268, 230, 34]]),
            (500, [[200, 110, 38]]), (576, ()), (500, ()))

    def art(self, height, faces):
        out = io.BytesIO()
        Image.new('RGBA', (390, height), (200, 60, 60, 255)).save(out, 'WEBP')
        return cards.Art(out.getvalue(), faces)

    def test_whole_face_is_inside(self):
        for height, faces in self.ARTS:
            for x, y, width, room in ((585, 88, 200, 126), (104, 102, 184, 108)):
                with self.subTest(faces=faces, x=x):
                    image, left, top, brow, chin = cards._frame(self.art(height, faces), x, y, width, room, 26)
                    scale = image.width / cards.SCALE / 390
                    self.assertGreaterEqual(brow, y - room / 2 - 26)
                    self.assertLessEqual(chin, y + room / 2 + 1)
                    for fx, _, r in faces:
                        self.assertGreaterEqual(left + (fx - r) * scale, x - width / 2 - 1)
                        self.assertLessEqual(left + (fx + r) * scale, x + width / 2 + 1)

    def test_side_picture_has_no_hard_bottom_edge(self):
        for height, faces in self.ARTS:
            for room in (194, 330, 410):
                with self.subTest(faces=faces, room=room):
                    card = cards.Card(500, (0, 0, 0))
                    cards._paste_side(card, self.art(height, faces), 208, room)
                    reds = [card.image.getpixel((cards.px(104), y))[0] for y in range(cards.px(room * .7), cards.px(room) + 3)]
                    self.assertLess(max(a - b for a, b in zip(reds, reds[1:])), 12)
                    self.assertEqual(reds[-1], 0)

    def test_circle_holds_every_face(self):
        for _, faces in self.ARTS[:5]:
            left, top, side = cards._round_box(faces)
            for x, y, r in faces:
                self.assertLessEqual(math.hypot(x - left - side / 2, y - top - side / 2) + r, side / 2)

    async def test_old_faces_stay_when_labs_is_silent(self):
        response = mock.MagicMock(status=200, json=mock.AsyncMock(return_value={'Aya': [[243, 122, 39]]}))
        response.__aenter__.return_value = response
        get = mock.Mock(side_effect=[response, aiohttp.ClientError()])
        with mock.patch.multiple(cards, _faces={}, _faces_until=0.0), mock.patch.object(cards.logger, 'warning'), \
             mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(return_value=SimpleNamespace(get=get))):
            for _ in range(2):
                self.assertEqual(await cards.labs_faces(), {'Aya': [[243, 122, 39]]})
                self.assertEqual(await cards.labs_faces(), {'Aya': [[243, 122, 39]]})
                cards._faces_until = 0.0
        self.assertEqual(get.call_count, 2)


if __name__ == '__main__':
    unittest.main()
