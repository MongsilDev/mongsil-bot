import asyncio
import socket
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import aiohttp
from aiohttp import web

from utils import api_client, cards


def refused():
    return aiohttp.ClientConnectorError(SimpleNamespace(host='labs', port=80, ssl=None), OSError(61, 'refused'))


def answer(status, body=b''):
    got = mock.MagicMock()
    got.__aenter__ = mock.AsyncMock(return_value=SimpleNamespace(status=status, content_type='image/webp', read=mock.AsyncMock(return_value=body)))
    got.__aexit__ = mock.AsyncMock(return_value=False)
    return got


class LabsResponseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(mock.patch.object(api_client, 'LABS_RETRY_WAIT', 0.01))

    async def ask(self, *results, total=1.0, resend=True):
        self.send = mock.Mock(side_effect=results)
        async with api_client.labs_response(self.send, total, resend) as r:
            return r.status

    async def test_waits_out_a_container_swap(self):
        self.assertEqual(await self.ask(aiohttp.ServerDisconnectedError(), refused(), answer(502), answer(200)), 200)

    async def test_gives_up_at_the_deadline(self):
        started = time.monotonic()
        with self.assertRaises(aiohttp.ClientConnectorError):
            await self.ask(*[refused() for _ in range(50)], total=0.1)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(await self.ask(*[answer(502) for _ in range(50)], total=0.1), 502)

    async def test_other_answers_are_not_retried(self):
        for status in (404, 429, 503):
            self.assertEqual(await self.ask(answer(status)), status)
        with self.assertRaises(asyncio.TimeoutError):
            await self.ask(asyncio.TimeoutError())

    async def test_writes_are_resent_only_when_refused(self):
        self.assertEqual(await self.ask(refused(), answer(200), resend=False), 200)
        with self.assertRaises(aiohttp.ServerDisconnectedError):
            await self.ask(aiohttp.ServerDisconnectedError(), answer(200), resend=False)

    async def test_error_inside_the_block_is_not_retried(self):
        send = mock.Mock(return_value=answer(200))
        with self.assertRaises(aiohttp.ServerDisconnectedError):
            async with api_client.labs_response(send, 1.0):
                raise aiohttp.ServerDisconnectedError()
        self.assertEqual(send.call_count, 1)

    async def test_real_server_that_starts_late(self):
        app = web.Application()
        app.router.add_get('/', lambda _: web.Response(text='ok'))
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        starting = asyncio.create_task(self.start_later(runner, port))
        async with aiohttp.ClientSession() as session:
            async with api_client.labs_response(lambda t: session.get(f'http://127.0.0.1:{port}/', timeout=t), 5.0) as r:
                self.assertEqual(await r.text(), 'ok')
        await starting

    async def start_later(self, runner, port):
        await asyncio.sleep(0.2)
        await web.TCPSite(runner, '127.0.0.1', port).start()


class ArtRetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_failures_from_a_deploy_are_forgotten_sooner(self):
        self.enterContext(mock.patch.object(cards.logger, 'warning'))
        self.enterContext(mock.patch.object(api_client, 'LABS_RETRY_WAIT', 0.01))
        self.enterContext(mock.patch.object(cards, 'ART_TIMEOUT', 0.02))
        for result, wait in ((answer(404), cards.ART_RETRY_SECONDS), (answer(500), cards.ART_DOWN_SECONDS),
                             (asyncio.TimeoutError(), cards.ART_DOWN_SECONDS)):
            session = SimpleNamespace(get=mock.Mock(side_effect=[result]))
            with mock.patch.object(cards, '_art', {}), \
                 mock.patch.object(cards.api_client, 'get_session', mock.AsyncMock(return_value=session)):
                self.assertIsNone(await cards.labs_image('half/Aya.v1'))
                self.assertAlmostEqual(cards._art['half/Aya.v1'][0] - time.monotonic(), wait, delta=1)


if __name__ == '__main__':
    unittest.main()
