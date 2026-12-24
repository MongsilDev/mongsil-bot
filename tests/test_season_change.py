import unittest
from datetime import datetime
from unittest import mock

import helpers  # noqa: F401

from commands import season
from utils.rank_history import KST

S41 = {'seasonID': 41, 'seasonName': 'Season21', 'seasonStart': '2026-08-13 12:00:00', 'seasonEnd': '2026-11-12 09:00:00'}
PRE = {'seasonID': 40, 'seasonName': 'Pre-Season21', 'seasonStart': '2026-08-06 12:00:00', 'seasonEnd': '2026-08-13 12:00:00', 'isCurrent': 0}


def listing(*rows):
    return {'code': 200, 'data': [PRE, *rows]}


class ExpectedPatchTest(unittest.TestCase):
    def days(self, *applied):
        known = [season.PatchNote(f'13.{i}', datetime(*day, 11, tzinfo=KST), '') for i, day in enumerate(applied, 1)]
        return [(p.version, f'{p.applied:%m-%d}') for p in season.expected_patches(known, datetime(2027, 2, 18, 9, tzinfo=KST))]

    def test_every_other_thursday(self):
        self.assertEqual(self.days((2027, 1, 7)), [('13.2', '01-21'), ('13.3', '02-04')])

    def test_patch_moved_off_thursday(self):
        # 13.4는 12월 25일 휴일 때문에 수요일인 12월 23일에 적용
        self.assertEqual(self.days((2026, 12, 23)), [('13.2', '01-07'), ('13.3', '01-21'), ('13.4', '02-04')])


class SeasonChangeTest(unittest.IsolatedAsyncioTestCase):
    """11-12 09:00 정규 시즌 12가 끝나고 Pre-Season22 행이 늦게 생겨도 랭크는 시즌 41을 씀"""

    async def ranked(self, data):
        with mock.patch('utils.api_client.api_client.get', mock.AsyncMock(return_value=data)):
            return await season.get_ranked_season(), await season.get_season_info()

    async def test_ended_but_still_current(self):
        (sid, name), info = await self.ranked(listing({**S41, 'isCurrent': 1}))
        self.assertEqual((sid, name), (41, '정규 시즌 12'))

    async def test_no_current_row_yet(self):
        (sid, _), _ = await self.ranked(listing({**S41, 'isCurrent': 0}))
        self.assertEqual(sid, 41)

    async def test_pre_season_row_without_end(self):
        pre = {'seasonID': 42, 'seasonName': 'Pre-Season22', 'seasonStart': '2026-11-12 12:00:00', 'seasonEnd': '', 'isCurrent': 1}
        (sid, name), info = await self.ranked(listing({**S41, 'isCurrent': 0}, pre))
        self.assertEqual((sid, name), (41, '정규 시즌 12'))
        # /시즌이 오류 대신 프리 시즌 1주를 보여 줌
        self.assertEqual(info.end_date, datetime(2026, 11, 19, 12, tzinfo=KST))

    async def test_pre_season_row_not_current_yet(self):
        pre = {'seasonID': 42, 'seasonName': 'Pre-Season22', 'seasonStart': '2026-11-12 12:00:00', 'seasonEnd': '2026-11-19 12:00:00', 'isCurrent': 0}
        (sid, _), _ = await self.ranked(listing({**S41, 'isCurrent': 1}, pre))
        self.assertEqual(sid, 41)

    async def test_pre_season_current(self):
        pre = {'seasonID': 42, 'seasonName': 'Pre-Season22', 'seasonStart': '2026-11-12 12:00:00', 'seasonEnd': '2026-11-19 12:00:00', 'isCurrent': 1}
        (sid, _), info = await self.ranked(listing({**S41, 'isCurrent': 0}, pre))
        self.assertEqual(sid, 41)
        self.assertEqual(info.name, '프리 시즌 13')



class RegularStartTest(unittest.IsolatedAsyncioTestCase):
    """11-19 12:00 정규 시즌 13 시작. API가 isCurrent를 늦게 바꿔도 시작 시각에 넘어감"""
    PRE = {'seasonID': 42, 'seasonName': 'Pre-Season22', 'seasonStart': '2026-11-12 12:00:00', 'seasonEnd': '2026-11-19 12:00:00', 'isCurrent': 1}
    S43 = {'seasonID': 43, 'seasonName': 'Season22', 'seasonStart': '2026-11-19 12:00:00', 'seasonEnd': '2027-02-18 09:00:00', 'isCurrent': 0}

    async def at(self, *when):
        now = datetime(*when, tzinfo=KST)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        data = listing({**S41, 'isCurrent': 0}, self.PRE, self.S43)
        with mock.patch.object(season, 'datetime', Clock), \
                mock.patch('utils.api_client.api_client.get', mock.AsyncMock(return_value=data)):
            info = await season.get_season_info()
            return await season.get_ranked_season(), info, season.fresh_season(info, 43)

    async def test_before_start(self):
        (sid, _), _, _ = await self.at(2026, 11, 19, 11, 59)
        self.assertEqual(sid, 41)

    async def test_at_start(self):
        (sid, name), info, fresh = await self.at(2026, 11, 19, 12, 0)
        self.assertEqual((sid, name), (43, '정규 시즌 13'))
        self.assertTrue(fresh)

    async def test_fresh_ends(self):
        _, _, fresh = await self.at(2026, 11, 22, 12, 0)
        self.assertFalse(fresh)

    async def test_switches_at_start_after_earlier_lookup(self):
        (before, _), _, _ = await self.at(2026, 11, 19, 11, 50)
        (after, _), _, _ = await self.at(2026, 11, 19, 12, 0)
        self.assertEqual((before, after), (41, 43))


if __name__ == '__main__':
    unittest.main()
