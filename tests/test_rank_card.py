import unittest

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


if __name__ == '__main__':
    unittest.main()
