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


async def character_face(code: int) -> Optional[bytes]:
    key = CHARACTER_KEYS.get(code)
    return await labs_image(f'char/{key}.v2') if key else None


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


def rank_card(nickname: str, season: str, tier: str, icon: str, mmr: int, line: str, ratio: Optional[float],
              stats: Sequence[Tuple[str, str]], art: Optional[bytes]) -> bytes:
    """티어와 RP, 이번 시즌 수치"""
    base = rgb(TIER_COLOURS.get(icon, TIER_COLOURS['0']))
    bg, low, tint = mix(BLACK, base, .20), mix(BLACK, base, .09), mix(base, (255, 255, 255), .45)
    top = 320
    card = Card(top + 120, bg)
    if art:
        _paste_art(card, art, top, max(374, PAD + card.width(f'{mmr:,}', 106, 'ExtraBold') + 60))
    else:
        _paste_tier(card, icon, top)
    _brand(card, bg)
    card.text(PAD, 54, nickname, 34, limit=440)
    card.text(PAD, 94, season, 28, mix(bg, INK, .80), 'Medium', limit=440)
    x = PAD
    if art:
        badge = Image.open(ROOT / f'web/static/tier/{icon}.png').convert('RGBA').resize((px(58), px(58)), Image.Resampling.LANCZOS)
        card.image.paste(badge, (px(PAD - 8), px(110)), badge)
        x += 54
    card.text(x, 153, tier, 42, tint)
    width = card.text(PAD - 4, 244, f'{mmr:,}', 106, INK, 'ExtraBold')
    card.text(PAD + 6 + width, 244, 'RP', 36)
    if line:
        card.text(PAD, 300, line, 29, INK, 'Medium', limit=460)
    card.rect(0, top, W, card.image.height / SCALE, low)
    card.rect(0, top, W, top + 8, mix(bg, base, .35))
    if ratio:
        card.rect(0, top, W * ratio, top + 8, tint)
    _stats(card, top + 48, stats, mix(low, INK, .80))
    return card.bytes('WEBP')


def recent_card(icon: str, start: int, games: Sequence[Tuple[int, int]],
                most: Sequence[Tuple[str, str, str, Optional[bytes]]]) -> bytes:
    """최근 게임의 RP 흐름과 순위, 많이 한 실험체. games는 오래된 순이고 항목은 게임 뒤 RP와 순위. most는 이름, 게임 수, 승률, 얼굴 그림"""
    base = rgb(TIER_COLOURS.get(icon, TIER_COLOURS['0']))
    low, tint = mix(BLACK, base, .09), mix(base, (255, 255, 255), .45)
    dim, columns = mix(low, INK, .80), 10
    rows = (len(games) + columns - 1) // columns
    values = [start] + [rp for rp, _ in games]
    high, least = max(values), min(values)
    chips = 194 if high > least else 72
    split = chips + rows * 46 + 6 if games else 0
    card = Card(split + (164 if most else 0), low)
    if games:
        gain = values[-1] - start
        x = PAD + card.text(PAD, 48, f'최근 {len(games)}게임', 28, dim, 'Medium') + 24
        x += card.text(x, 48, '평균 순위', 28, dim, 'Medium') + 10
        card.text(x, 48, f'{sum(p for _, p in games) / len(games):.1f}위', 32)
        card.text(W - PAD, 48, f'{gain:+,} RP'.replace('-', '−') if gain else '0 RP', 32, align='r')
        if high > least:
            points = [(PAD + 8 + i / (len(values) - 1) * (W - PAD * 2 - 16), 144 - (v - least) / (high - least) * 48)
                      for i, v in enumerate(values)]
            card.shape(tint, lambda d, at: d.line([at(x, y) for x, y in visual._smooth(points)], fill=255,
                                                  width=round(4 * SCALE * 3), joint='curve'))
            card.dot(*points[-1], 8, INK)
            # 마지막 값은 오른쪽 끝에 두고 최고 값은 그 왼쪽까지만
            last = values[-1]
            room = card.text(W - PAD, 82, f'{last:,}', 28, INK, align='r') + 16 if last not in (high, least) else 0
            for value, y, end in ((high, 82, W - PAD - room), (least, 178, W - PAD)):
                half = card.width(f'{value:,}', 28, 'Medium') / 2
                at = points[-1 if value == last else values.index(value)][0]
                card.text(min(max(at, PAD + half), end - half), y, f'{value:,}', 28, INK if value == last else dim, 'Medium', 'm')
        gap = 8
        cell = (W - PAD * 2 - gap * (columns - 1)) / columns
        for i, (_, place) in enumerate(games):
            x, y = PAD + i % columns * (cell + gap), chips + i // columns * 46
            fill, ink = ((tint, low) if place == 1 else (mix(low, base, .50), INK) if place <= 3
                         else (mix(low, base, .17), mix(low, INK, .75)))
            card.rounded(x, y, x + cell, y + 38, 8, fill)
            card.text(x + cell / 2, y + 30, str(place), 30, ink, align='m')
    if most:
        if games:
            card.rect(PAD, split + 6, W - PAD, split + 7, mix(low, INK, .16))
        cell = (W - PAD * 2) / 3
        for i, (name, count, win, face) in enumerate(most):
            x, y = PAD + cell * i, split + 88
            card.dot(x + 34, y, 34, mix(low, base, .25))
            if face:
                card.circle(x + 34, y, 34, face)
            for j, (text, colour) in enumerate(((name, dim), (count, INK), (win, INK))):
                card.text(x + 80, y - 26 + j * 36, text, 28, colour, 'Medium' if not j else 'Bold', limit=cell - 86)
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


def playtime_card(nickname: str, minutes: int, compare: str, stats: Sequence[Tuple[str, str]], modes: Sequence[Tuple[str, str]]) -> bytes:
    base = rgb(COLOURS['playtime'])
    bg, low = mix(BLACK, base, .20), mix(BLACK, base, .10)
    soft, dim, top = mix(bg, INK, .86), mix(low, INK, .80), 238
    card = Card(top + (164 if modes else 112), bg)
    title = card.text(W - PAD, 58, '최근 7일 플레이 시간', 30, soft, 'Medium', 'r')
    card.text(PAD, 58, nickname, 34, limit=W - PAD * 2 - title - 24)
    x = PAD - 4.0
    hours, rest = divmod(minutes, 60)
    for value, unit in ((hours, '시간'), (rest, '분')):
        if value or (unit == '분' and not hours):
            x += card.text(x, 154, str(value), 106, INK, 'ExtraBold') + 4
            x += card.text(x, 154, unit, 44) + 16
    card.text(W - PAD, 208, BRAND, 22, mix(bg, INK, .75), 'Medium', 'r')
    if compare:
        card.text(PAD, 208, compare, 30, INK, 'Medium')
    card.rect(0, top, W, card.image.height / SCALE, low)
    _stats(card, top + 44, stats, dim)
    if modes:
        room, unit, size = W - PAD * 2, '게임', 28

        def total() -> float:
            return sum(card.width(n, size, 'Medium') + card.width(c + unit, size) + 36 for n, c in modes) - 28
        if total() > room:
            unit = ''
        while size > 22 and total() > room:
            size -= 1
        x = float(PAD)
        for name, count in modes:
            x += card.text(x, top + 138, name, size, dim, 'Medium') + 8
            x += card.text(x, top + 138, count + unit, size) + 28
    return card.bytes('WEBP')


def hours_card(rows: Sequence[Tuple[str, Sequence[float], str]]) -> bytes:
    """날짜별 24시간 표. rows는 날짜, 시간대별 초, 하루 합계. 칸이 밝을수록 오래 플레이한 시각"""
    base = rgb(COLOURS['playtime'])
    low = mix(BLACK, base, .10)
    dim, tint = mix(low, INK, .80), mix(base, (255, 255, 255), .62)
    row, gap, left, top, right = 42, 3, 156, 24, W - 196
    bottom = top + row * len(rows)
    card = Card(bottom + 50, low)
    cell = (right - left) / 24
    peak = max(max(values) for _, values, _ in rows) or 1
    for r, (day, values, total) in enumerate(rows):
        y = top + r * row
        card.text(PAD, y + 30, day, 28, dim, 'Medium')
        card.text(W - PAD, y + 30, total, 28, align='r')
        for c, value in enumerate(values):
            x = left + c * cell
            colour = mix(mix(low, base, .45), tint, (value / peak) ** .8) if value > 0 else mix(low, (255, 255, 255), .06)
            card.rounded(x, y, x + cell - gap, y + row - 5, 4, colour)
    for hour in (0, 6, 12, 18):
        card.text(left + hour * cell, bottom + 30, f'{hour}시', 28, dim, 'Medium')
    return card.bytes('WEBP')


def _curve(card: Card, points: Sequence[Tuple[float, float]], colour, width: float = 4) -> None:
    card.shape(colour, lambda d, at: d.line([at(x, y) for x, y in points], fill=255, width=round(width * SCALE * 3), joint='curve'))


def week_chart(points: Sequence[Tuple[datetime, float]]) -> bytes:
    """7일 동시 접속자 선 그래프. 마지막 점이 지금"""
    base = rgb(COLOURS['concurrent'])
    tint, dim, line = mix(base, (255, 255, 255), .38), mix(PANEL, INK, .72), mix(PANEL, INK, .16)
    height, top, bottom, left, right = 350, 28, 250, 116, W - 24
    card = Card(height, PANEL)
    start, now = points[0][0], points[-1][0]
    span = (now - start).total_seconds()
    ticks = visual._ticks(0, max(v for _, v in points), 3)
    high = max(v for _, v in points)

    def at_x(t: datetime) -> float:
        return left + (t - start).total_seconds() / span * (right - left)

    def at_y(v: float) -> float:
        return bottom - v / high * (bottom - top)

    curve = visual._smooth([(at_x(t), at_y(v)) for t, v in points])
    card.shape(mix(PANEL, base, .38), lambda d, at: d.polygon(
        [at(x, y) for x, y in [(left, bottom), *curve, (right, bottom)]], fill=255))
    for v in ticks:
        if v <= high:
            card.rect(left, at_y(v), right, at_y(v) + 2, line)
            card.text(left - 14, at_y(v) + 10, f'{v:,.0f}', 28, dim, 'Medium', 'r')
    day = start.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= now:
        after = day + timedelta(days=1)
        x0, x1 = at_x(max(day, start)), at_x(min(after, now))
        if day > start:
            card.rect(x0, top, x0 + 2, bottom, line)
        if x1 - x0 >= 76:
            card.text((x0 + x1) / 2, bottom + 40, '오늘' if after > now else WEEKDAYS[day.weekday()], 28, dim, 'Medium', 'm')
            card.text((x0 + x1) / 2, bottom + 76, f'{day.month}/{day.day}', 28, dim, 'Medium', 'm')
        elif after > now and x1 - x0 >= 36:
            card.text(right, bottom + 40, '오늘', 28, dim, 'Medium', 'r')
        day = after
    _curve(card, curve, tint)
    x, y = curve[-1]
    card.dot(x, y, 13, PANEL)
    card.dot(x, y, 9, INK)
    return card.bytes()


def season_chart(start: datetime, end: datetime, now: datetime, patches: Sequence[Tuple[datetime, str]],
                 guesses: Sequence[Tuple[datetime, str]]) -> bytes:
    """시즌 기간 막대와 패치 적용일. guesses는 공지 전이라 흐리게 표시"""
    base, dim, faint = rgb(COLOURS['season']), mix(PANEL, INK, .72), mix(PANEL, INK, .5)
    top, bottom, left, right = 72, 108, PAD, W - PAD
    card = Card(168, PANEL)

    def at_x(t: datetime) -> float:
        return left + min(max((t - start) / (end - start), 0), 1) * (right - left)

    today = at_x(now)
    card.rounded(left, top, right, bottom, 18, mix(PANEL, INK, .16))
    if today - left >= 36:
        card.rounded(left, top, today, bottom, 18, base)
    # 뒤에서부터 적어 간격이 좁으면 최근 패치 이름을 남김
    edge = right + 8.0
    for (when, label), known in [*((g, False) for g in reversed(guesses)), *((p, True) for p in reversed(patches))]:
        x, half, colour = at_x(when), card.width(label, 28) / 2, INK if known else faint
        if x + half > right:
            continue
        card.rect(x - 1.5, top - 14, x + 1.5, top - 2, colour)
        if x + half <= edge - 8:
            card.text(x, top - 22, label, 28, colour, 'Bold' if known else 'Medium', 'm')
            edge = x - half
    if start <= now < end:
        card.dot(today, (top + bottom) / 2, 22, PANEL)
        card.dot(today, (top + bottom) / 2, 17, INK)
    y, first, last = bottom + 42, f'{start.month}/{start.day}', f'{end.month}/{end.day}'
    card.text(left, y, first, 28, dim, 'Medium')
    card.text(right, y, last, 28, dim, 'Medium', 'r')
    if start <= now < end:
        half = card.width('오늘', 28) / 2
        lo, hi = left + card.width(first, 28, 'Medium') + 16 + half, right - card.width(last, 28, 'Medium') - 16 - half
        card.text(min(max(today, lo), hi), y, '오늘', 28, align='m')
    return card.bytes()


Outlook = Tuple[str, int, Sequence[Tuple[datetime, float]], Sequence[Tuple[datetime, float, float, float]]]


def cut_chart(rows: Sequence[Outlook], now: datetime) -> bytes:
    """이터컷 기록과 시즌 종료까지의 예상. rows는 이름, 색, 지금으로 끝나는 기록, 날마다 시각, 가운데, 낮은 값, 높은 값"""
    dim = mix(PANEL, INK, .72)
    height, top, bottom, left, right = 440, 96, 376, 108, W - 24
    card = Card(height, PANEL)
    first = min(past[0][0] for _, _, past, _ in rows)
    end = max(future[-1][0] for *_, future in rows)
    values = [v for _, _, past, _ in rows for _, v in past] + [v for *_, future in rows for f in future for v in f[2:]]
    pad = (max(values) - min(values)) * .1
    ticks = visual._ticks(min(values) - pad, max(values) + pad, 4)
    low, high = ticks[0], ticks[-1]

    def at(t: datetime, v: float) -> Tuple[float, float]:
        return left + (t - first) / (end - first) * (right - left), bottom - (v - low) / (high - low) * (bottom - top)

    for v in ticks:
        y = at(now, v)[1]
        card.rect(left, y, right, y + 2, mix(PANEL, INK, .16))
        card.text(left - 14, y + 10, f'{v:,.0f}', 28, dim, 'Medium', 'r')
    x_now = at(now, low)[0]
    card.rect(x_now - 1, top, x_now + 1, bottom, mix(PANEL, INK, .45))
    for _, colour, past, future in rows:
        band = [at(*past[-1])] + [at(t, hi) for t, _, _, hi in future] + [at(t, lo) for t, _, lo, _ in reversed(future)]
        card.shape(mix(PANEL, rgb(colour), .3), lambda d, to: d.polygon([to(x, y) for x, y in band], fill=255))
    x = float(left)
    for name, colour, past, future in rows:
        ink = mix(rgb(colour), (255, 255, 255), .2)
        done, ahead = [at(t, v) for t, v in past], [at(*past[-1])] + [at(t, v) for t, v, _, _ in future]
        if len(done) > 1:
            _curve(card, done, ink, 5)
        for a, b in list(zip(ahead, ahead[1:]))[::2]:
            _curve(card, [a, b], ink, 4)
        for px_, py_ in (done[-1], ahead[-1]):
            card.dot(px_, py_, 11, PANEL)
            card.dot(px_, py_, 8, ink)
        card.dot(x + 10, 46, 10, ink)
        x += 30 + card.text(x + 30, 56, name, 28) + 32
    half = card.width('오늘', 28) / 2
    start_text, end_text = f'{first.astimezone(KST):%-m/%-d}', f'{end.astimezone(KST):%-m/%-d} 종료'
    x_now = min(max(x_now, left + half), right - card.width(end_text, 28, 'Medium') - 16 - half)
    card.text(x_now, bottom + 42, '오늘', 28, align='m')
    if x_now - half - 16 > left + card.width(start_text, 28, 'Medium'):
        card.text(left, bottom + 42, start_text, 28, dim, 'Medium')
    card.text(right, bottom + 42, end_text, 28, dim, 'Medium', 'r')
    return card.bytes()


def spread_chart(values: Sequence[int], cuts: Sequence[Tuple[int, str, int]]) -> bytes:
    """RP 분포 막대. cuts는 컷 RP, 이름, 색. 상위 20명의 긴 꼬리는 마지막 막대에 합침"""
    dim, step = mix(PANEL, INK, .72), 50
    height, top, bottom, left, right = 346, 118, 286, 24, W - 24
    card = Card(height, PANEL)
    low = min(values) // step * step
    cap = sorted(values, reverse=True)[min(19, len(values) - 1)]
    high = low + ((cap - low) // step + 1) * step
    ordered = sorted(cuts, reverse=True)
    bins = [0] * ((high - low) // step)
    for v in values:
        bins[min((v - low) // step, len(bins) - 1)] += 1
    slot, peak = (right - left) / len(bins), max(bins)
    for i, count in enumerate(bins):
        # 컷이 막대 가운데에 걸리면 막대 색은 구간 중앙값 기준
        colour = next((rgb(c) for rp, _, c in ordered if low + (i + .5) * step >= rp), mix(PANEL, INK, .3))
        if count:
            card.rect(left + i * slot + 1, bottom - max(count / peak * (bottom - top), 3), left + (i + 1) * slot - 1, bottom, colour)
    tallest = bins.index(peak)
    label = f'{peak}명'
    card.text(max(left + (tallest + .5) * slot, left + card.width(label, 28) / 2), top - 10, label, 28, align='m')
    x = float(left)
    for name, colour in [(f'{name} {rp:,}~', rgb(c)) for rp, name, c in ordered]:
        card.dot(x + 10, 46, 10, colour)
        x += 30 + card.text(x + 30, 56, name, 28) + 32
    ends = [(left, f'{low:,}', 'l'), (right, f'{high - step:,} 이상' if max(values) >= high else f'{high:,}', 'r')]
    edge = left + card.width(ends[0][1], 28, 'Medium') + 20
    for x, text, align in ends:
        card.text(x, bottom + 42, text, 28, dim, 'Medium', align)
    limit = right - card.width(ends[1][1], 28, 'Medium') - 20
    for v in visual._ticks(low, high, 4):
        middle, half = left + (v - low) / (high - low) * (right - left), card.width(f'{v:,.0f}', 28, 'Medium') / 2
        if middle - half >= edge and middle + half <= limit:
            card.text(middle, bottom + 42, f'{v:,.0f}', 28, dim, 'Medium', 'm')
            edge = middle + half + 20
    return card.bytes()
