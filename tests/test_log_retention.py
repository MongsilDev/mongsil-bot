"""
보관 기간이 지난 로그만 지우는지
"""
import os
import tempfile
import time
import unittest
from unittest import mock

import helpers  # noqa: F401

from utils import log_retention as r

DAY = 86400


def line(days_ago: float, text: str) -> bytes:
    stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time() - days_ago * DAY))
    return f"{stamp} | INFO    | mongsil-bot | {text}\n".encode()


class LogRetentionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, 'bot.log')

    def write(self, data: bytes, suffix: str = '') -> None:
        with open(self.path + suffix, 'wb') as f:
            f.write(data)

    def read(self, suffix: str = '') -> bytes:
        with open(self.path + suffix, 'rb') as f:
            return f.read()

    def prune(self, appending: bool = True) -> None:
        with mock.patch.object(r, '_appending', return_value=appending):
            r.prune_log(365 * DAY, self.path)

    def test_keeps_recent_lines(self):
        data = b"no stamp\n" + line(364, '가') + b"Traceback\n" + line(0, '나')
        self.write(data)
        self.prune()
        self.assertEqual(self.read(), data)

    def test_drops_old_lines_and_their_tracebacks(self):
        kept = line(364, '남김') + b"Traceback\n" + line(0, '최근')
        self.write(line(400, '옛') + b"Traceback\n" + line(366, '옛') + kept)
        self.prune()
        self.assertEqual(self.read(), kept)

    def test_open_writer_keeps_appending(self):
        self.write(line(400, '옛') * 50)
        with open(self.path, 'ab') as out, mock.patch.object(r, 'CHUNK', 64):
            out.write(line(1, '최근'))
            out.flush()
            self.prune()
            out.write(line(0, '다음'))
            out.flush()
        self.assertEqual(self.read(), line(1, '최근') + line(0, '다음'))

    def test_line_written_while_moving_is_kept(self):
        self.write(line(400, '옛') + line(1, '최근'))
        real, late = os.pread, line(0, '도중')

        def pread(fd, size, offset):
            data = real(fd, size, offset)
            if data and pread.first:
                pread.first = False
                with open(self.path, 'ab') as out:
                    out.write(late)
            return data

        pread.first = True
        with mock.patch.object(r.os, 'pread', pread):
            self.prune()
        self.assertEqual(self.read(), line(1, '최근') + late)

    def test_rotated_files(self):
        self.write(line(0, '최근'))
        self.write(line(366, '옛') + line(300, '남김'), '.1')
        self.write(line(500, '옛'), '.2')
        self.write(line(500, '옛'), '.bak')
        self.prune()
        self.assertEqual(self.read('.1'), line(300, '남김'))
        self.assertFalse(os.path.exists(self.path + '.2'))
        self.assertTrue(os.path.exists(self.path + '.bak'))

    def test_leaves_live_file_when_not_appending(self):
        data = line(400, '옛') + line(0, '최근')
        self.write(data)
        with self.assertLogs(r.logger, 'ERROR'):
            self.prune(appending=False)
        self.assertEqual(self.read(), data)

    def test_no_log_file(self):
        self.prune()


if __name__ == '__main__':
    unittest.main()
