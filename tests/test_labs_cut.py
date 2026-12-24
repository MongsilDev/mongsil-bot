import asyncio
import io
import json
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import helpers  # noqa: F401
from PIL import Image

from commands import rating
from utils import cards, labs_cut, rank_history, visual

FIXTURE = json.loads((Path(__file__).parent / 'fixtures/cut.json').read_text())


class LabsCutTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.cut = Path(self.dir.name, 'cut.json')
        self.top = Path(self.dir.name, 'top.json')
        self.race = Path(self.dir.name, 'race.json')
        patches = [mock.patch.object(labs_cut, 'CUT', str(self.cut)), mock.patch.object(labs_cut, 'TOP', str(self.top)),
                   mock.patch.object(labs_cut, 'RACE', str(self.race))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        labs_cut._cache.clear()

    def tearDown(self):
        self.dir.cleanup()

    def write(self, data, **extra):
        self.cut.write_text(json.dumps({**data, **extra}))
        labs_cut._cache.clear()

    def test_other_season_is_ignored(self):
        self.write(FIXTURE)
        self.assertIsNone(labs_cut.cut(43))
        self.assertEqual(rating.current_cuts(43), (None, None))

    def test_boards_come_from_file(self):
        gate = rating.TierSystem.RANKED_GATE
        for eternity, demigod, expected in ((gate + 700, gate + 100, (gate + 700, gate + 100)),
                                            (gate + 50, gate - 400, (gate + 50, gate)), (gate, None, (gate, None))):
            with self.subTest(eternity=eternity, demigod=demigod):
                self.write({**FIXTURE, 'tiers': {'eternity': {'cut': eternity}, 'demigod': {'cut': demigod}}})
                self.assertEqual(rating.current_cuts(41), expected)

    def test_hourly_history(self):
        now = time.time()
        state = Path(self.dir.name, 'rank_history.json')
        state.write_text(json.dumps({
            'ranks': [[now - h * 3600, season, {'a': h}] for h, season in ((19, 41), (23, 41), (27, 41), (24, 40))],
            'cuts': [[1, 41, 9000, 8000], [2, 41, 9100, 8100, 9050, 8050], [3, 40, 1, 1]]}))
        with mock.patch.object(rank_history, 'PATH', str(state)):
            self.assertEqual(rank_history.ranks_day_ago(41), {'a': 23})
            self.assertEqual(rank_history.cut_history(41), [(1, 9000, 8000, None, None), (2, 9100, 8100, 9050, 8050)])
            state.unlink()
            self.assertIsNone(rank_history.ranks_day_ago(41))
            self.assertEqual(rank_history.cut_history(41), [])

    def test_tier_tuple_shape(self):
        data = json.loads(json.dumps(FIXTURE))
        data['tiers']['eternity'].update(cut=9100, dropped=12, estimated=True,
                                         forecast=[[1795000000, 9150.0, 9100.0, 9200.0, 9090.0]])
        data['tiers']['demigod'].update(dropped=None)
        eternity, demigod = rating.tier_cuts(data)
        self.assertEqual(eternity[4], (9100, 12, True))
        self.assertEqual(eternity[5], 9100)
        self.assertEqual(eternity[6][0][1:], (9150.0, 9100.0, 9200.0))
        self.assertIsNone(demigod[4])
        self.assertEqual(demigod[6], [])

    def test_card_marks_stale_data(self):
        self.write(FIXTURE, updatedAt=round(time.time()) - 4 * 3600)
        view = asyncio.run(rating.create_rating_layout(labs_cut.cut(41), '정규 시즌 12', 41))
        text = '\n'.join(c.content for c in view.walk_children() if hasattr(c, 'content'))
        self.assertIn(':00 기준', text)
        self.assertIn('갱신 지연', text)

    def test_card_marks_ended_season(self):
        now = round(time.time())
        for season, label in (({'end': None, 'over': True}, '정규 시즌 12 종료'), ({'end': now - 60}, '정규 시즌 12 종료'),
                              ({'end': None}, '정규 시즌 12 |'), ({'end': now + 5 * 86400}, '정규 시즌 12 D-5')):
            with self.subTest(season=season):
                self.write({**FIXTURE, 'season': {**FIXTURE['season'], **season}}, updatedAt=now)
                self.assertIn(label, self.card_text())

    def test_top_needs_same_season(self):
        self.top.write_text(json.dumps({'at': 0, 'season': 41, 'topRanks': [{'nickname': 'a', 'rank': 1, 'mmr': 9000}]}))
        self.assertEqual(len(labs_cut.top(41)), 1)
        self.assertIsNone(labs_cut.top(43))


    def test_flat_outlook(self):
        now = datetime(2026, 12, 24, 16, tzinfo=visual.KST)
        past = [(now - timedelta(days=i), 8000.0) for i in (2, 1, 0)]
        ahead = [(now + timedelta(days=i), 8000.0, 8000.0, 8000.0) for i in (1, 2)]
        self.assertTrue(cards.cut_card('정규 시즌 13', [], [('데미갓', 0xE0B26A, past, ahead)], now))

    def test_spread_and_forecast_in_card(self):
        now = round(time.time())
        data = json.loads(json.dumps(FIXTURE))
        data['updatedAt'], data['season'] = now, {**data['season'], 'end': now + 9 * 86400}
        data['tiers']['eternity'].update(cut=8600, dropped=3, estimated=False,
                                         forecast=[[now + i * 86400, 8600.0 + i, 8590.0, 8700.0, 8580.0] for i in range(1, 10)])
        ranked = [{'nickname': f'p{i}', 'rank': i + 1, 'mmr': 11000 - i * 3} for i in range(1000)]
        with mock.patch.object(cards, 'cut_card', side_effect=cards.cut_card) as cut:
            view = asyncio.run(rating.create_rating_layout(data, '정규 시즌 12', 41, mock.Mock(), ranked))
            self.assertEqual(list(visual.attached(view)), ['cut.webp'])
            self.assertLessEqual(Image.open(io.BytesIO(visual.attached(view)['cut.webp'])).height, cards.W * cards.SCALE * 350 / 550)
            self.assertFalse([c for c in view.walk_children() if hasattr(c, 'content')])
            self.assertEqual(cut.call_args.args[1][0], ('이터니티 300위', '10', '8,600', '', '8,610', '8,590~8,700'))
            self.assertEqual(cut.call_args.args[5], [('1위', '11,000'), ('100위', '10,703'), ('500위', '9,503')])
            cut.side_effect = ValueError
            view = asyncio.run(rating.create_rating_layout(data, '정규 시즌 12', 41, mock.Mock(), ranked))
        text = '\n'.join(c.content for c in view.walk_children() if hasattr(c, 'content'))
        self.assertIn('종료 예상 **8,610** 8,590~8,700', text)
        self.assertIn('100위 **10,703**', text)

    def card_text(self):
        view = asyncio.run(rating.create_rating_layout(labs_cut.cut(41), '정규 시즌 12', 41))
        return '\n'.join(c.content for c in view.walk_children() if hasattr(c, 'content'))

    def write_race(self, **extra):
        now = round(time.time())
        lst = [{'nickname': f'p_{i}', 'rp': 8400 - i, 'at': now - 3600 + i} for i in range(6)] + [{'nickname': 'late', 'rp': 8300, 'at': None}]
        self.race.write_text(json.dumps({'updatedAt': now, 'season': 41, 'open': True, 'count': len(lst), 'list': lst, **extra}))
        labs_cut._cache.clear()

    def test_card_shows_race_while_open(self):
        self.write(FIXTURE, updatedAt=round(time.time()))
        self.write_race()
        text = self.card_text()
        self.assertIn('이터니티 8,300 달성 **7**명', text)
        self.assertIn('`1` **p\\_0** 8,400 RP `', text)
        self.assertNotIn('p\\_5', text)
        self.assertIn('데미갓 1,000위', text)
        self.assertNotIn('이터니티 300위', text)

    def test_card_shows_rp_left_before_gate(self):
        self.write(FIXTURE, updatedAt=round(time.time()))
        now = round(time.time())
        lst = [{'nickname': 'top', 'rp': 8310, 'at': now - 60, 'gain': 300}, {'nickname': 'next', 'rp': 8247, 'at': None, 'gain': None}]
        self.race.write_text(json.dumps({'updatedAt': now, 'season': 41, 'open': True, 'count': 1, 'list': lst}))
        labs_cut._cache.clear()
        text = self.card_text()
        self.assertIn('이터니티 8,300 달성 **1**명', text)
        self.assertIn('`2` **next** 8,247 RP `53 남음`', text)
        self.assertNotIn('top** 8,310 RP `53', text)

    def test_card_ignores_closed_or_stale_race(self):
        self.write(FIXTURE, updatedAt=round(time.time()))
        for extra in ({'open': False}, {'season': 43}, {'updatedAt': round(time.time()) - 4 * 3600}, {'list': None}, {'list': [{'nickname': 'x', 'rp': None}]}):
            self.write_race(**extra)
            self.assertIn('이터니티 300위', self.card_text())

if __name__ == '__main__':
    unittest.main()
