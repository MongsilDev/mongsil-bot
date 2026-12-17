import unittest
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


if __name__ == '__main__':
    unittest.main()
