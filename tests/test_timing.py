import asyncio
import time
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from helpers import db, reset  # noqa: F401

import discord

from utils import layouts, loop_watch
from utils.api_client import api_timing
from utils.usage_db import record_command


def interaction(age_ms=200):
    response = SimpleNamespace(
        is_done=lambda: False,
        send_message=mock.AsyncMock(return_value=SimpleNamespace(resource=SimpleNamespace())),
    )
    return SimpleNamespace(
        created_at=discord.utils.utcnow() - timedelta(milliseconds=age_ms),
        extras={}, response=response,
        edit_original_response=mock.AsyncMock(return_value=SimpleNamespace()),
        original_response=mock.AsyncMock(return_value=SimpleNamespace()),
    )


class SendCardTimingTest(unittest.IsolatedAsyncioTestCase):
    async def test_fast_reply_marks_built_before_shown(self):
        i = interaction()

        async def build():
            return discord.ui.LayoutView()
        await layouts.send_card(i, '불러오는 중', build)
        self.assertGreaterEqual(i.extras['built_ms'], 200)
        self.assertGreaterEqual(i.extras['shown_ms'], i.extras['built_ms'])

    async def test_slow_reply_marks_built_after_loading(self):
        i = interaction()

        async def build():
            await asyncio.sleep(0.05)
            return discord.ui.LayoutView()
        with mock.patch.object(layouts, 'FAST_REPLY_SECONDS', 0.01):
            await layouts.send_card(i, '불러오는 중', build)
        i.edit_original_response.assert_awaited_once()
        self.assertGreaterEqual(i.extras['built_ms'], 250)
        self.assertGreaterEqual(i.extras['shown_ms'], i.extras['built_ms'])

    async def test_zero_fast_reply_sends_loading_first(self):
        i = interaction()

        async def build():
            return discord.ui.LayoutView()
        await layouts.send_card(i, '불러오는 중', build, fast_reply=0)
        i.response.send_message.assert_awaited_once()
        self.assertNotIn('files', i.response.send_message.await_args.kwargs)
        i.edit_original_response.assert_awaited_once()
        self.assertGreaterEqual(i.extras['loading_ms'], i.extras['enter_ms'])
        self.assertGreaterEqual(i.extras['shown_ms'], i.extras['built_ms'])

    async def test_user_error_after_loading_stays_private(self):
        from utils.errors import NotFoundError, handle_errors
        i = interaction()
        i.delete_original_response = mock.AsyncMock()
        i.followup = SimpleNamespace(send=mock.AsyncMock())
        sent = []
        i.response.send_message.side_effect = lambda **kw: sent.append(kw)
        i.response.is_done = lambda: bool(sent)

        async def build():
            raise NotFoundError("없음", "찾지 못했습니다.")

        @handle_errors()
        async def command(inter):
            await layouts.send_card(inter, '불러오는 중', build, fast_reply=0)
        with mock.patch('discord.Interaction', SimpleNamespace):
            await command(i)
        i.delete_original_response.assert_awaited_once()
        i.edit_original_response.assert_not_awaited()
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        self.assertEqual(i.extras['status'], 'user')

    async def test_concurrent_answers_before_drawing(self):
        from commands import concurrent
        i = interaction()

        async def draw(count):
            i.response.send_message.assert_awaited_once()
            return discord.ui.LayoutView()
        with (mock.patch.object(concurrent.concurrent_data, 'latest', return_value=9000),
              mock.patch.object(concurrent, 'create_concurrent_layout', draw)):
            await concurrent.Concurrent.concurrent_command.callback(mock.Mock(), i)
        i.edit_original_response.assert_awaited_once()

    async def test_api_time_collected_only_inside_build(self):
        i = interaction()

        async def build():
            t = api_timing.get()
            t['api'] += 0.12
            t['sem'] += 0.03
            return discord.ui.LayoutView()
        await layouts.send_card(i, '불러오는 중', build)
        self.assertEqual((i.extras['api_ms'], i.extras['sem_ms']), (120, 30))
        self.assertIsNone(api_timing.get())


class RecordTest(unittest.TestCase):
    def test_columns_saved(self):
        values = dict(shown_ms=1650, recv_ms=180, built_ms=400, enter_ms=150, loading_ms=700, api_ms=300, sem_ms=0)
        for given in ({}, values):
            with self.subTest(given=given):
                reset()
                record_command(1, 2, '랭크', 'ok', 1700, **given)
                row = db.execute(f"SELECT ms, {', '.join(values)} FROM command_log").fetchone()
                self.assertEqual(dict(row), {'ms': 1700, **dict.fromkeys(values), **given})


def blocking_handler():
    time.sleep(2.2)


class LoopWatchTest(unittest.IsolatedAsyncioTestCase):
    async def test_stall_logs_running_code_once(self):
        loop_watch._thread = None
        with self.assertLogs('mongsil-bot.loop_watch', 'WARNING') as logs:
            loop_watch.start()
            await asyncio.sleep(0.3)
            blocking_handler()
            await asyncio.sleep(0.6)
        loop_watch._task.cancel()
        stacks = [m for m in logs.output if '막힘' in m]
        self.assertEqual(len(stacks), 1)
        self.assertIn('blocking_handler', stacks[0])
        self.assertTrue(any('지연' in m for m in logs.output))
