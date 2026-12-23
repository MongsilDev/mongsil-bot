"""
이미지 카드. 휴대폰 폭에서 글자가 읽히도록 720 폭에 크게 그림
"""
import asyncio
import io
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence, Tuple

import aiohttp
from PIL import Image, ImageChops, ImageDraw, ImageFont

from utils import visual
from utils.api_client import api_client
from utils.app_emojis import CHARACTER_KEYS
from utils.config import config
from utils.logging_config import get_logger
from utils.visual import COLOURS, GRADE_COLOURS, KST, TIER_COLOURS, _hex as rgb, _mix as mix

logger = get_logger('카드')

ROOT = Path(__file__).resolve().parent.parent
W, SCALE, PAD = 720, 1.5, 36
INK = (247, 248, 250)
BLACK = (14, 15, 20)
# 디스코드 다크 모드 컨테이너 배경색
PANEL = (36, 36, 41)
WEEKDAYS = '월화수목금토일'
# 캡처해 옮긴 그림에서도 어느 봇인지 알 수 있게 적음
BRAND = '몽실봇'

# Pretendard에 없는 한자와 가나가 있으면 Noto로 그림
PRETENDARD = re.compile(r'[ -~가-힣ㄱ-ㅣ−]*')

ART_TIMEOUT = 1.5
ART_RETRY_SECONDS = 600
_art: Dict[str, Tuple[float, Optional[bytes]]] = {}

# 메모리 상한 때문에 동시에 1장
_pool = ThreadPoolExecutor(1, thread_name_prefix='cards')


async def render(draw: Callable[..., bytes], *args) -> Optional[bytes]:
    """이벤트 루프가 멈추지 않게 별도 스레드에서 그림. 실패하면 None"""
    try:
        return await asyncio.get_running_loop().run_in_executor(_pool, draw, *args)
    except Exception:
        logger.error("카드 그리기 실패, 글 카드로 표시", exc_info=True)
        return None


async def character_art(code: int) -> Optional[bytes]:
    key = CHARACTER_KEYS.get(code)
    return await labs_image(f'half/{key}.v1') if key else None


async def labs_image(name: str) -> Optional[bytes]:
    """labs에 있는 실험체 그림. 실패하면 10분 동안 다시 받지 않음"""
    until, data = _art.get(name, (0.0, None))
    if data or time.monotonic() < until:
        return data
    try:
        session = await api_client.get_session()
        async with session.get(f"{config.labs_url}/img/er/{name}.webp",
                               timeout=aiohttp.ClientTimeout(total=ART_TIMEOUT)) as response:
            if response.status == 200 and response.content_type.startswith('image/'):
                data = await response.read()
            else:
                logger.warning(f"실험체 그림 없음: {name} {response.status} {response.content_type}")
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.warning(f"실험체 그림 받기 실패: {name} {type(e).__name__}")
    _art[name] = (time.monotonic() + ART_RETRY_SECONDS, data)
    return data


def px(v: float) -> int:
    return round(v * SCALE)


@lru_cache(maxsize=64)
def font(size: int, weight: str = 'Bold', noto: bool = False) -> ImageFont.FreeTypeFont:
    if noto:
        return visual.font(round(size * SCALE / visual.SCALE), weight != 'Medium')
    return ImageFont.truetype(str(ROOT / f'assets/fonts/Pretendard-{weight}.otf'), px(size))


class Card:
    def __init__(self, height: int, bg: Tuple[int, int, int]):
        self.image = Image.new('RGB', (px(W), px(height)), bg)
        self.draw = ImageDraw.Draw(self.image)

    @staticmethod
    def width(text: str, size: int, weight: str = 'Bold') -> float:
        return font(size, weight, not PRETENDARD.fullmatch(text)).getlength(text) / SCALE

    def text(self, x: float, baseline: float, text: str, size: int, colour=INK, weight: str = 'Bold',
             align: str = 'l', limit: Optional[float] = None) -> float:
        """기준선 위에 한 줄. limit보다 넓으면 글자를 줄임. 그린 폭을 돌려줌"""
        while limit and size > 18 and self.width(text, size, weight) > limit:
            size -= 1
        self.draw.text((x * SCALE, baseline * SCALE), text, fill=colour, anchor=align + 's',
                       font=font(size, weight, not PRETENDARD.fullmatch(text)))
        return self.width(text, size, weight)

    def rect(self, x0: float, y0: float, x1: float, y1: float, colour) -> None:
        if px(x1) > px(x0):
            self.draw.rectangle((px(x0), px(y0), px(x1) - 1, px(y1) - 1), fill=colour)

    def shape(self, colour, draw: Callable[[ImageDraw.ImageDraw, Callable], None],
              box: Optional[Tuple[float, float, float, float]] = None) -> None:
        """3배 마스크 축소로 계단 현상 제거"""
        x0, y0, x1, y1 = box or (0, 0, self.image.width / SCALE, self.image.height / SCALE)
        size = (px(x1) - px(x0), px(y1) - px(y0))
        mask = Image.new('L', (size[0] * 3, size[1] * 3), 0)
        draw(ImageDraw.Draw(mask), lambda x, y: ((x * SCALE - px(x0)) * 3, (y * SCALE - px(y0)) * 3))
        self.image.paste(colour, (px(x0), px(y0)), mask.resize(size, Image.Resampling.BOX))

    def rounded(self, x0: float, y0: float, x1: float, y1: float, radius: float, colour, bottom: bool = True) -> None:
        self.shape(colour, lambda d, at: d.rounded_rectangle(
            (*at(x0, y0), at(x1, y1)[0] - 1, at(x1, y1)[1] - 1), radius * SCALE * 3, fill=255,
            corners=(True, True, bottom, bottom)), (x0, y0, x1, y1))

    def dot(self, x: float, y: float, radius: float, colour) -> None:
        self.shape(colour, lambda d, at: d.ellipse((*at(x - radius, y - radius), *at(x + radius, y + radius)), fill=255),
                   (x - radius - 1, y - radius - 1, x + radius + 1, y + radius + 1))

    def circle(self, x: float, y: float, radius: float, data: bytes) -> None:
        """그림을 원 안에 맞춤"""
        size = px(x + radius) - px(x - radius)
        face = Image.open(io.BytesIO(data)).convert('RGBA').resize((size, size), Image.Resampling.LANCZOS)
        mask = Image.new('L', (size * 3, size * 3), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size * 3 - 1, size * 3 - 1), fill=255)
        mask = mask.resize((size, size), Image.Resampling.BOX)
        self.image.paste(face, (px(x - radius), px(y - radius)), ImageChops.multiply(face.getchannel('A'), mask))

    def bytes(self, kind: str = 'PNG') -> bytes:
        out = io.BytesIO()
        self.image.save(out, kind, **({'quality': 92, 'method': 2} if kind == 'WEBP' else {'compress_level': 6}))
        return out.getvalue()


def _paste_art(card: Card, data: bytes, height: float, clear: float = 374, width: float = 120) -> None:
    """글자가 끝나는 clear까지는 비우고, 잘린 오른쪽 끝은 페이드"""
    art = Image.open(io.BytesIO(data)).convert('RGBA')
    art = art.resize((px(400), round(art.height * px(400) / art.width)), Image.Resampling.LANCZOS)
    art = art.crop((0, px(46), art.width, px(46 + height)))
    left = W - 374
    fade = Image.new('L', (art.width, 1))
    fade.putdata([round(255 * max(0, min(1, (left + x / SCALE - clear) / width, (W - left - x / SCALE) / 60))) for x in range(art.width)])
    card.image.paste(art, (px(left), 0), ImageChops.multiply(art.getchannel('A'), fade.resize(art.size)))


def _paste_tier(card: Card, icon: str, height: float) -> None:
    badge = Image.open(ROOT / f'web/static/tier/{icon}.png').convert('RGBA').resize((px(190), px(190)), Image.Resampling.LANCZOS)
    card.image.paste(badge, (px(W - PAD - 190), px((height - 190) / 2)), badge)


def _brand(card: Card, bg: Tuple[int, int, int]) -> None:
    """그림 위에서도 읽히게 바탕색을 깔고 적음"""
    card.rounded(W - 34 - card.width(BRAND, 22, 'Medium'), 14, W - 14, 50, 10, bg)
    card.text(W - 24, 40, BRAND, 22, mix(bg, INK, .75), 'Medium', 'r')


def rank_card(nickname: str, tier: str, icon: str, mmr: int, line: str, ratio: Optional[float],
              places: Sequence[int], gain: int, art: Optional[bytes]) -> bytes:
    """티어와 RP, 최근 순위. places는 오래된 순"""
    base = rgb(TIER_COLOURS.get(icon, TIER_COLOURS['0']))
    bg, low, tint = mix(BLACK, base, .20), mix(BLACK, base, .09), mix(base, (255, 255, 255), .45)
    top = 286
    card = Card(416 if places else top + 8, bg)
    if art:
        _paste_art(card, art, top)
    else:
        _paste_tier(card, icon, top)
    _brand(card, bg)
    card.text(PAD, 58, nickname, 32, mix(bg, INK, .86), 'Medium', limit=440)
    card.text(PAD, 112, tier, 42, tint)
    width = card.text(PAD - 4, 204, f'{mmr:,}', 106, INK, 'ExtraBold')
    card.text(PAD + 6 + width, 204, 'RP', 36)
    if line:
        card.text(PAD, 262, line, 29, INK, 'Medium', limit=460)
    card.rect(0, top, W, top + 8, mix(bg, base, .35))
    if ratio:
        card.rect(0, top, W * ratio, top + 8, tint)
    if places:
        card.rect(0, top + 8, W, 416, low)
        card.text(PAD, 336, f'최근 {len(places)}게임 순위', 28, mix(low, INK, .75), 'Medium')
        card.text(W - PAD, 336, f'{gain:+,} RP'.replace('-', '−') if gain else '0 RP', 32, align='r')
        gap = 8
        cell = (W - PAD * 2 - gap * 9) / 10
        for i, place in enumerate(places):
            x = PAD + i * (cell + gap)
            fill, ink = ((tint, low) if place == 1 else (mix(low, base, .50), INK) if place <= 3
                         else (mix(low, base, .17), mix(low, INK, .75)))
            card.rounded(x, 352, x + cell, 396, 8, fill)
            card.text(x + cell / 2, 385, str(place), 32, ink, align='m')
    return card.bytes('WEBP')


def _stats(card: Card, y: float, stats: Sequence[Tuple[str, str]], dim) -> None:
    """이름과 값을 같은 간격으로 한 줄에. 넘치면 값 글자 축소"""
    size, room = 38, W - PAD * 2
    while True:
        cells = [max(card.width(name, 28, 'Medium'), card.width(value, size)) for name, value in stats]
        gap = (room - sum(cells)) / max(1, len(cells) - 1)
        if gap >= 20 or size <= 28:
            break
        size -= 1
    x = float(PAD)
    for (name, value), cell in zip(stats, cells):
        card.text(x, y, name, 28, dim, 'Medium')
        card.text(x, y + 44, value, size)
        x += cell + min(gap, 110)


def character_card(title: str, line: str, grade: str, stats: Sequence[Tuple[str, str]], loadout: Sequence[Tuple[str, str]],
                   art: Optional[bytes]) -> bytes:
    """티어와 수치. loadout은 가장 많이 쓰는 특성과 전술 스킬"""
    base = rgb(GRADE_COLOURS.get(grade, GRADE_COLOURS['D']))
    bg, low, tint = mix(BLACK, base, .20), mix(BLACK, base, .09), mix(base, (255, 255, 255), .25)
    dim, top = mix(low, INK, .80), 246
    card = Card(top + (202 if loadout else 112), bg)
    title_limit = 370
    if art:
        text = max(min(card.width(title, 52), title_limit), card.width(line, 28, 'Medium'))
        _paste_art(card, art, top, max(374, PAD + text + 8), 80)
    _brand(card, bg)
    card.text(PAD, 52, line, 28, mix(bg, INK, .80), 'Medium')
    card.text(PAD, 116, title, 52, limit=title_limit)
    width = card.text(PAD - 4, 218, grade, 106, tint, 'ExtraBold')
    card.text(PAD + 8 + width, 218, '티어', 36)
    card.rect(0, top, W, top + 202, low)
    _stats(card, top + 44, stats, dim)
    for i, (name, value) in enumerate(loadout):
        x = PAD + i * (W - PAD * 2) / 2
        card.text(x, top + 134, name, 28, dim, 'Medium')
        card.text(x, top + 176, value, 34, limit=300)
    return card.bytes('WEBP')


def mates_card(grade: str, season: str, mates: Sequence[Tuple[str, str, str, Optional[bytes]]]) -> bytes:
    """mates는 무기, 이름, 순위 차이 문구, 얼굴 그림"""
    base = rgb(GRADE_COLOURS.get(grade, GRADE_COLOURS['D']))
    low = mix(BLACK, base, .09)
    dim = mix(low, INK, .80)
    card = Card(298, low)
    card.text(PAD, 46, '같이하면 순위가 높은 실험체', 28, dim, 'Medium')
    card.text(W - PAD, 46, season, 28, dim, 'Medium', 'r')
    cell = (W - PAD * 2) / len(mates)
    for i, (weapon, name, gain, face) in enumerate(mates):
        x = PAD + cell * (i + .5)
        card.dot(x, 118, 47, mix(low, base, .25))
        if face:
            card.circle(x, 118, 47, face)
        card.text(x, 200, weapon, 28, dim, 'Medium', 'm', limit=cell - 8)
        card.text(x, 234, name, 28, dim, 'Medium', 'm', limit=cell - 8)
        card.text(x, 276, gain, 32, align='m')
    return card.bytes('WEBP')


def playtime_card(nickname: str, minutes: int, compare: str, days: Sequence[Tuple[str, int, str]]) -> bytes:
    """days는 오래된 순, 항목은 이름과 초와 시간 문구"""
    base = rgb(COLOURS['playtime'])
    bg, tint = mix(BLACK, base, .20), mix(base, (255, 255, 255), .62)
    soft = mix(bg, INK, .86)
    card = Card(416, bg)
    title = card.text(W - PAD, 58, '최근 7일 플레이 시간', 30, soft, 'Medium', 'r')
    card.text(PAD, 58, nickname, 32, soft, 'Medium', limit=W - PAD * 2 - title - 24)
    x = PAD - 4.0
    hours, rest = divmod(minutes, 60)
    for value, unit in ((hours, '시간'), (rest, '분')):
        if value or (unit == '분' and not hours):
            x += card.text(x, 154, str(value), 106, INK, 'ExtraBold') + 4
            x += card.text(x, 154, unit, 44) + 16
    card.text(W - PAD, 212, BRAND, 22, mix(bg, INK, .6), 'Medium', 'r')
    if compare:
        card.text(PAD, 212, compare, 30, INK, 'Medium')
    top, bottom, gap = 282, 366, 14
    cell = (W - PAD * 2 - gap * (len(days) - 1)) / len(days)
    best = max(range(len(days)), key=lambda i: days[i][1])
    peak = days[best][1] or 1
    for i, (name, seconds, label) in enumerate(days):
        x = PAD + i * (cell + gap)
        y = bottom - max(3, seconds / peak * (bottom - top))
        card.rounded(x, y, x + cell, bottom, 6, tint if i == best else base, bottom=False)
        if i == best:
            half = card.width(label, 30) / 2
            card.text(min(max(x + cell / 2, PAD + half), W - PAD - half), y - 12, label, 30, align='m')
        card.text(x + cell / 2, 400, name, 28, INK if i == best else mix(bg, INK, .75), 'Medium', 'm')
    return card.bytes()


def hours_chart(grid: Sequence[Sequence[float]], days: Sequence[str]) -> bytes:
    """날짜 x 24시간 표. 칸이 밝을수록 오래 플레이한 시각"""
    base = rgb(COLOURS['playtime'])
    dim, tint = mix(PANEL, INK, .75), mix(base, (255, 255, 255), .62)
    row, gap, left, top = 38, 4, 82, 12
    bottom = top + row * len(grid)
    card = Card(bottom + 46, PANEL)
    cell = (W - 16 - left) / 24
    peak = max(max(r) for r in grid) or 1
    for r, values in enumerate(grid):
        y = top + r * row
        card.text(left - 14, y + 27, days[r], 28, dim, 'Medium', 'r')
        for c, value in enumerate(values):
            x = left + c * cell
            colour = mix(mix(PANEL, base, .45), tint, (value / peak) ** .8) if value > 0 else mix(PANEL, (255, 255, 255), .06)
            card.rounded(x, y, x + cell - gap, y + row - gap, 5, colour)
    for hour in (0, 6, 12, 18):
        card.text(left + hour * cell, bottom + 32, f'{hour}시', 28, dim, 'Medium')
    return card.bytes()


def week_chart(points: Sequence[Tuple[datetime, float]], peak: Tuple[datetime, int]) -> bytes:
    """7일 동시 접속자 선 그래프. 마지막 점이 지금"""
    base = rgb(COLOURS['concurrent'])
    tint, dim = mix(base, (255, 255, 255), .38), mix(PANEL, INK, .72)
    height, top, bottom, left, right = 300, 66, 250, 16, W - 24
    card = Card(height, PANEL)
    start, now = points[0][0], points[-1][0]
    span = (now - start).total_seconds()
    high = max(peak[1], max(v for _, v in points))

    def at_x(t: datetime) -> float:
        return left + (t - start).total_seconds() / span * (right - left)

    def at_y(v: float) -> float:
        return bottom - v / high * (bottom - top)

    curve = visual._smooth([(at_x(t), at_y(v)) for t, v in points])
    card.shape(mix(PANEL, base, .38), lambda d, at: d.polygon(
        [at(x, y) for x, y in [(left, bottom), *curve, (right, bottom)]], fill=255))
    day = start.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= now:
        after = day + timedelta(days=1)
        x0, x1 = at_x(max(day, start)), at_x(min(after, now))
        if day > start:
            card.rect(x0, top, x0 + 2, bottom, mix(PANEL, INK, .16))
        if x1 - x0 >= 56:
            card.text((x0 + x1) / 2, height - 16, '오늘' if after > now else WEEKDAYS[day.weekday()], 28, dim, 'Medium', 'm')
        day = after
    card.shape(tint, lambda d, at: d.line([at(x, y) for x, y in curve], fill=255, width=round(4 * SCALE * 3), joint='curve'))
    x, y = curve[-1]
    card.dot(x, y, 13, PANEL)
    card.dot(x, y, 9, INK)
    label = f'최고 {peak[1]:,}명'
    half = card.width(label, 30) / 2
    card.text(min(max(at_x(peak[0]), left + half), right - half), at_y(peak[1]) - 16, label, 30, align='m')
    return card.bytes()
