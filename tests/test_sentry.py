"""Sentry로 보내는 이벤트에 웹후크 토큰이 남지 않는지 확인"""
import os
import subprocess
import sys
import unittest
from pathlib import Path

TOKEN = 'FAKE-webhook_token123'
SCRIPT = f'''
import asyncio, logging, sentry_sdk
from sentry_sdk.transport import Transport

sent = []

class Capture(Transport):
    def capture_envelope(self, envelope):
        sent.append(envelope.serialize().decode())

init = sentry_sdk.init
sentry_sdk.init = lambda **k: init(**k | {{"transport": Capture, "traces_sampler": lambda _: 1.0}})
import main
import aiohttp

URL = "http://127.0.0.1:1/api/v10/webhooks/123456789012345678/{TOKEN}"
log = logging.getLogger("mongsil-bot.test")

async def run():
    with sentry_sdk.start_transaction(name="test"):
        async with aiohttp.ClientSession() as session:
            try:
                await session.post(URL + "?wait=true")
            except aiohttp.ClientError:
                pass
        log.warning(URL)
        log.error("%s", URL)
        sentry_sdk.capture_message(URL)
        try:
            raise ValueError(URL)
        except ValueError:
            log.exception("x")
    request = {{"headers": {{"X-Bot-Token": "{TOKEN}", "Host": "h"}}}}
    sentry_sdk.capture_event({{"message": "m", "request": request}})

asyncio.run(run())
body = "".join(sent)
print("RESULT", len(sent), "/webhooks/123456789012345678/****" in body, "{TOKEN}" in body)
'''


class SentryTest(unittest.TestCase):
    def test_webhook_token_is_masked(self):
        env = os.environ | {'SENTRY_DSN': 'http://key@127.0.0.1:1/1', 'MONGSIL_DB': ':memory:', 'BOT_TOKEN': 'x', 'API_KEY': 'x'}
        out = subprocess.run([sys.executable, '-c', SCRIPT], env=env, cwd=Path(__file__).parent.parent,
                             capture_output=True, text=True, timeout=60)
        self.assertIn('RESULT 5 True False', out.stdout, out.stderr[-500:])


if __name__ == '__main__':
    unittest.main()
