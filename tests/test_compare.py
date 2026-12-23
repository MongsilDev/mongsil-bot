import io
import unittest
from unittest import mock

import helpers  # noqa: F401
from PIL import Image

from commands import rating
from utils import cards, labs_cut, visual


class CompareTest(unittest.IsolatedAsyncioTestCase):
    async def send(self, mmr, rank=None, outlook=True, cut=8600):
        tiers = [('이터니티', '10', 300, 1, None, cut, [(None, 9200.0, 9100, 9300)] if outlook else []),
                 ('데미갓', '9', 1000, 2, None, cut and 8300, [(None, 8250.0, 8200, 8400)] if outlook else [])]
        interaction = mock.Mock()
        interaction.response.defer = mock.AsyncMock()
        interaction.followup.send = mock.AsyncMock()
        with mock.patch.object(rating.account, 'with_account', mock.AsyncMock(return_value=('u', {'mmr': mmr, 'nickname': 'foo'}, rank))), \
             mock.patch.object(rating, 'tier_cuts', return_value=tiers), mock.patch.object(labs_cut, 'cut', return_value={}), \
             mock.patch.object(labs_cut, 'top', return_value=[{'mmr': 9000}, {'mmr': 8500}, {'mmr': 8300}]), \
             mock.patch.object(cards, 'compare_card', wraps=cards.compare_card) as draw:
            await rating.compare(mock.Mock(), 43, interaction, 'foo')
        return interaction.followup.send.await_args.kwargs, draw

    async def test_image(self):
        for mmr, between in ((9500, [1, 2]), (8400, [1, 0]), (3000, [None, None])):
            sent, draw = await self.send(mmr)
            self.assertEqual([r[3] for r in draw.call_args.args[3]], between)
            # 종료 예상은 /이터컷처럼 8,300 아래로 내려가지 않음
            self.assertEqual([r[4] for r in draw.call_args.args[3]], [9200, 8300])
            image = Image.open(io.BytesIO(visual.attached(sent['view'])['compare.webp']))
            self.assertLessEqual(image.height / image.width, 350 / 550)
            self.assertEqual(len(sent['files']), 1)

    async def test_other_server(self):
        _, draw = await self.send(8400, {'serverRank': 5, 'serverCode': 12, 'nickname': 'foo'})
        self.assertEqual(draw.call_args.args[1], '북미 5위 | 컷은 아시아1 기준')

    async def test_unknown_server(self):
        _, draw = await self.send(8400)
        self.assertEqual(draw.call_args.args[1], '')

    async def test_text_when_no_cut_or_image_fails(self):
        sent, draw = await self.send(8400, cut=None)
        draw.assert_not_called()
        self.assertIn('**8,400** RP', helpers.text_of(sent['view']))
        with mock.patch.object(cards, 'render', mock.AsyncMock(return_value=None)):
            sent, _ = await self.send(8400)
        self.assertIn('종료 예상 컷 9,200까지 800 RP', helpers.text_of(sent['view']))
        self.assertEqual(sent['files'], [])


if __name__ == '__main__':
    unittest.main()
