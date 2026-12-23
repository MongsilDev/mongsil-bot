import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import helpers  # noqa: F401

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from web import server


class LabsCallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_labs_state_goes_to_labs(self):
        req = make_mocked_request('GET', '/auth/callback?code=c1&state=labs.abc&iss=https%3A%2F%2Fdiscord.com')
        with self.assertRaises(web.HTTPFound) as cm:
            await server.callback(req)
        url = urlsplit(cm.exception.location)
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", 'https://labs.mongsil.dev/auth/callback')
        self.assertEqual(parse_qs(url.query), {'code': ['c1'], 'state': ['labs.abc'], 'iss': ['https://discord.com'], 'via': ['bot']})

    async def test_own_state_stays(self):
        req = make_mocked_request('GET', '/auth/callback?code=c1&state=abc')
        with mock.patch.object(server, 'error_page', lambda _r, status, *_a: web.Response(status=status)):
            res = await server.callback(req)
        self.assertEqual(res.status, 400)


class TokenExchangeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server._last_callback.clear()
        self.sent = 0
        self.enter = None
        self.answer = SimpleNamespace(status=429, headers={'Retry-After': '30'}, text=mock.AsyncMock(return_value=''))
        for name, value in (('http', SimpleNamespace(post=self.post)), ('client', SimpleNamespace(application_id=1)), ('client_secret', 's')):
            p = mock.patch.object(server, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(server, '_callback_paused_until', 0.0),
                  mock.patch.object(server, 'error_page', lambda _r, status, *_a: web.Response(status=status))):
            p.start()
            self.addCleanup(p.stop)

    def post(self, *_a, **_k):
        self.sent += 1
        answer = mock.MagicMock()
        answer.__aenter__ = mock.AsyncMock(return_value=self.answer, side_effect=self.enter)
        answer.__aexit__ = mock.AsyncMock(return_value=False)
        return answer

    async def login(self, ip):
        req = make_mocked_request('GET', '/auth/callback?code=c1&state=abc',
                                  headers={'Cookie': f'{server.STATE_COOKIE}=abc|/', 'CF-Connecting-IP': ip})
        return (await server.callback(req)).status

    async def test_429_pauses_every_exchange(self):
        self.assertEqual(await self.login('203.0.113.1'), 400)
        self.assertEqual([await self.login(f'203.0.113.{i}') for i in range(2, 6)], [429] * 4)
        self.assertEqual(self.sent, 1)
        with mock.patch.object(server.time, 'monotonic', return_value=server._callback_paused_until + 1):
            await self.login('203.0.113.9')
        self.assertEqual(self.sent, 2)

    async def test_simultaneous_exchanges_are_limited(self):
        gate = asyncio.Event()

        async def wait(*_a):
            await gate.wait()
            return self.answer
        self.enter = wait
        tasks = [asyncio.create_task(self.login(f'203.0.113.{i}')) for i in range(1, 21)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        gate.set()
        got = await asyncio.gather(*tasks)
        self.assertEqual((self.sent, got.count(400), got.count(429)), (server.CALLBACK_MAX, server.CALLBACK_MAX, 20 - server.CALLBACK_MAX))
        self.assertEqual(server._callbacks, 0)

    async def test_one_ipv6_network_is_one_visitor(self):
        self.answer.status = 400
        for i in range(1, 6):
            await self.login(f'2001:db8::{i:x}')
        self.assertEqual(self.sent, 1)
        await self.login('2001:db8:0:1::1')
        self.assertEqual(self.sent, 2)


if __name__ == '__main__':
    unittest.main()
