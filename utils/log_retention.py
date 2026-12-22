"""
보관 기간이 지난 봇 로그 삭제. 로그 파일은 supervisord가 만들고 계속 여는 파일
"""
import os
import re
import time

from utils.logging_config import DATE_FORMAT, get_logger

logger = get_logger('로그 정리')

LOG_PATH = '/var/log/supervisor/mongsil-bot.log'
STAMP = re.compile(rb'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \|')
CHUNK = 1024 * 1024


def _old_bytes(path: str, cutoff: bytes) -> int:
    """앞에서부터 cutoff보다 오래된 줄의 바이트 수. 시각이 없는 줄은 바로 앞 줄에 포함"""
    offset, old = 0, False
    with open(path, 'rb') as f:
        for line in f:
            if STAMP.match(line):
                if line[:19] >= cutoff:
                    break
                old = True
            offset += len(line)
    return offset if old else 0


def _cut_head(path: str, count: int) -> None:
    """앞 count바이트를 지움. supervisord가 열어 둔 파일이라 새 파일 대신 제자리에서 당겨 쓰기"""
    fd = os.open(path, os.O_RDWR)
    try:
        read, write = count, 0
        # 옮기는 사이 덧붙은 줄까지 읽고 나서 자름
        while data := os.pread(fd, CHUNK, read):
            read += len(data)
            while data:
                done = os.pwrite(fd, data, write)
                write += done
                data = data[done:]
        os.ftruncate(fd, write)
    finally:
        os.close(fd)


def _appending(path: str) -> bool:
    """supervisord가 O_APPEND로 열었는지 확인. 크기 제한으로 파일을 넘긴 뒤에는 꺼져 있어 앞부분 삭제 불가"""
    base = f'/proc/{os.getppid()}'
    for fd in os.listdir(f'{base}/fd'):
        try:
            if os.readlink(f'{base}/fd/{fd}') != path:
                continue
            with open(f'{base}/fdinfo/{fd}') as f:
                flags = next(line.split()[1] for line in f if line.startswith('flags:'))
        except FileNotFoundError:
            continue
        return bool(int(flags, 8) & os.O_APPEND)
    return False


def prune_log(keep_seconds: int, path: str = LOG_PATH) -> None:
    """보관 기간이 지난 줄 삭제. 크기 제한으로 넘어간 .1부터의 파일은 남는 줄이 없으면 파일째 삭제"""
    cutoff = time.strftime(DATE_FORMAT, time.localtime(time.time() - keep_seconds)).encode()
    folder, name = os.path.split(path)
    try:
        if not os.path.exists(path):
            return
        for entry in sorted(os.listdir(folder)):
            if not re.fullmatch(re.escape(name) + r'(\.\d+)?', entry):
                continue
            target = os.path.join(folder, entry)
            count = _old_bytes(target, cutoff)
            if not count:
                continue
            if target != path and count == os.path.getsize(target):
                os.remove(target)
            elif target == path and not _appending(path):
                logger.error("보관 기간 지난 로그를 지우지 못함: supervisord가 로그 파일을 다시 열어야 함")
                continue
            else:
                _cut_head(target, count)
            logger.info(f"보관 기간 지난 로그 {count:,}바이트 삭제: {entry}")
    except OSError as e:
        logger.error(f"보관 기간 지난 로그 삭제 실패: {type(e).__name__}: {e}")
