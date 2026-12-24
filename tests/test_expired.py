"""만료된 버튼과 재시작 전에 올린 카드"""
import unittest
from types import SimpleNamespace
from unittest import mock

import discord
from helpers import text_of

from client import ERClient
from commands import tournament as t
from utils import layouts


class ExpiredCardTest(unittest.IsolatedAsyncioTestCase):
    async def expire(self, ephemeral):
        view = layouts.CooldownLayoutView(timeout=60)
        view.add_item(discord.ui.ActionRow(discord.ui.Button(label='가')))
        view.message = mock.AsyncMock()
        pressed = mock.AsyncMock(id=900, flags=SimpleNamespace(ephemeral=ephemeral))
        i = SimpleNamespace(user=SimpleNamespace(id=5), message=pressed, response=mock.AsyncMock(), followup=mock.AsyncMock())
        self.assertTrue(await view.interaction_check(i))
        await view.on_timeout()
        self.assertTrue(all(b.disabled for b in view.walk_children() if isinstance(b, discord.ui.Button)))
        return pressed.edit.await_count, [c.args[0] for c in i.followup.edit_message.await_args_list]

    async def test_private_card_uses_last_press(self):
        self.assertEqual(await self.expire(True), (0, [900]))
        self.assertEqual(await self.expire(False), (1, []))


class UnknownButtonTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = ERClient(intents=discord.Intents.none())
        self.client.add_dynamic_items(t.RefreshButton)

    async def press(self, custom_id, done=False):
        send = mock.AsyncMock()
        await self.client.on_interaction(SimpleNamespace(
            type=discord.InteractionType.component, data={'custom_id': custom_id, 'component_type': 2}, message=SimpleNamespace(id=900),
            response=SimpleNamespace(is_done=lambda: done, send_message=send)))
        return send

    async def test_guides_only_when_no_view_answers(self):
        send = await self.press('a' * 32)
        self.assertIn("시간이 지났습니다", text_of(send.await_args.kwargs['view']))
        self.assertTrue(send.await_args.kwargs['ephemeral'])
        (await self.press('a' * 32, done=True)).assert_not_awaited()
        (await self.press('tr:ABCDEF:A')).assert_not_awaited()
        view = layouts.CooldownLayoutView(timeout=60)
        view.add_item(discord.ui.ActionRow(discord.ui.Button(label='가', custom_id='known')))
        self.client._connection.store_view(view, 900)
        (await self.press('known')).assert_not_awaited()
        view.stop()


if __name__ == '__main__':
    unittest.main()
