"""
이미지 카드. 폭 720으로 그리고 PC 디스코드에서 550px로 표시됨
"""
import asyncio
import io
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, Optional, Sequence, Tuple

import aiohttp
from discord.ext import commands
from PIL import Image, ImageChops, ImageDraw, ImageFont

from utils import visual
from utils.api_client import api_client
from utils.app_emojis import CHARACTER_KEYS
from utils.config import config
from utils.logging_config import get_logger
from utils.visual import COLOURS, GRADE_COLOURS, KST, TIER_COLOURS, _hex as rgb, _mix as mix

logger = get_logger('카드')

ROOT = Path(__file__).resolve().parent.parent
W, SCALE, PAD = 720, 1.5, 28
# PC 디스코드에서 34, 18, 16, 13px. 채팅 글자는 16px
HERO, NAME, VALUE, LABEL = 44, 24, 21, 17
INK = (247, 248, 250)
BLACK = (14, 15, 20)
WEEKDAYS = '월화수목금토일'

# Pretendard에 없는 한자와 가나가 있으면 Noto로 그림
PRETENDARD = re.compile(r'[ -~가-힣ㄱ-ㅣ−]*')

ART_TIMEOUT = 1.5
# 매시 0~2분에는 Labs 검색이 밀려 오래 기다리지 않음
SKIN_TIMEOUT = 2.5
ART_RETRY_SECONDS = 600
_art: Dict[str, Tuple[float, Optional[bytes]]] = {}
# 한 사람이 1분에 Labs로 조회하는 닉네임 수. /랭크, /결산, 닉네임 등록 뒤 조회의 합계
_labs_names = commands.CooldownMapping.from_cooldown(10, 60, lambda interaction: interaction.user.id)

# 메모리 상한 때문에 동시에 1장
_pool = ThreadPoolExecutor(1, thread_name_prefix='cards')


async def render(draw: Callable[..., bytes], *args) -> Optional[bytes]:
    """이벤트 루프가 멈추지 않게 별도 스레드에서 그림. 실패하면 None"""
    try:
        return await asyncio.get_running_loop().run_in_executor(_pool, draw, *args)
    except Exception:
        logger.error("카드 그리기 실패, 글 카드로 표시", exc_info=True)
        return None


async def character_art(code: int, skin: Optional[int] = None) -> Optional[bytes]:
    """반신 그림. 스킨 그림이 없으면 기본 그림"""
    key = CHARACTER_KEYS.get(code)
    return (skin and await labs_image(f'skin-half/{skin}.v1')) or (await labs_image(f'half/{key}.v1') if key else None)


async def character_face(code: int, skin: Optional[int] = None) -> Optional[bytes]:
    key = CHARACTER_KEYS.get(code)
    return (skin and await labs_image(f'skin/{skin}.v2')) or (await labs_image(f'char/{key}.v2') if key else None)


def labs_allowed(interaction) -> bool:
    """Labs에 닉네임을 물어도 되는지. 한도를 넘으면 Labs 값 없이 카드를 만듦"""
    return not _labs_names.update_rate_limit(interaction)


async def player_skins(nickname: str) -> Dict[int, int]:
    """실험체 코드마다 이번 시즌 랭크에서 가장 많이 쓴 스킨. Labs가 답하지 않으면 비움"""
    token = os.getenv('LABS_BOT_TOKEN')
    if not token:
        return {}
    try:
        session = await api_client.get_session()
        async with session.get(f"{config.labs_api_url}/api/bot/skins", params={'n': nickname}, headers={'x-bot-token': token},
                               timeout=aiohttp.ClientTimeout(total=SKIN_TIMEOUT)) as response:
            if response.status == 200:
                return {int(code): int(skin) for code, skin in dict((await response.json())['skins']).items()}
            if response.status != 404:
                logger.warning(f"Labs 스킨 응답 {response.status}")
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as e:
        logger.warning(f"Labs 스킨 조회 실패: {type(e).__name__}")
    return {}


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
    def width(text: str, size: int, weight: str = 'Medium') -> float:
        return font(size, weight, not PRETENDARD.fullmatch(text)).getlength(text) / SCALE

    def text(self, x: float, baseline: float, text: str, size: int, colour=INK, weight: str = 'Medium',
             align: str = 'l', limit: Optional[float] = None) -> float:
        """기준선 위에 한 줄. limit보다 넓으면 글자를 줄임. 그린 폭을 돌려줌"""
        while limit and size > LABEL and self.width(text, size, weight) > limit:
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

    def bytes(self) -> bytes:
        out = io.BytesIO()
        self.image.save(out, 'WEBP', quality=92, method=2)
        return out.getvalue()


def _paste_art(card: Card, data: bytes, height: float, clear: float = 0, width: float = 90) -> None:
    """글자가 끝나는 clear까지는 비우고, 잘린 오른쪽 끝은 페이드"""
    art = Image.open(io.BytesIO(data)).convert('RGBA')
    art = art.resize((px(300), round(art.height * px(300) / art.width)), Image.Resampling.LANCZOS)
    # 세로가 짧은 그림은 머리가 위쪽 끝에 닿아 있음
    top = 34 if art.height > art.width * 1.4 else 6
    art = art.crop((0, px(top), art.width, px(top + height)))
    left = W - 280
    clear = max(clear, left)
    fade = Image.new('L', (art.width, 1))
    fade.putdata([round(255 * max(0, min(1, (left + x / SCALE - clear) / width, (W - left - x / SCALE) / 45))) for x in range(art.width)])
    card.image.paste(art, (px(left), 0), ImageChops.multiply(art.getchannel('A'), fade.resize(art.size)))


def _paste_tier(card: Card, icon: str, x: float, y: float, size: float) -> None:
    badge = Image.open(ROOT / f'web/static/tier/{icon}.png').convert('RGBA').resize((px(size), px(size)), Image.Resampling.LANCZOS)
    card.image.paste(badge, (px(x), px(y)), badge)


def _people(card: Card, y: float, people: Sequence[Tuple[str, str, Optional[bytes]]], base, dim, weight: str = 'Medium') -> None:
    """한 줄에 세 명까지. people은 이름, 수치, 얼굴 그림"""
    cell = (W - PAD * 2) / 3
    for i, (name, line, face) in enumerate(people):
        x = PAD + cell * i
        card.dot(x + 23, y, 23, base)
        if face:
            card.circle(x + 23, y, 23, face)
        card.text(x + 56, y - 5, name, LABEL)
        card.text(x + 56, y + 18, line, LABEL, INK if weight == 'Bold' else dim, weight)


def rank_card(nickname: str, season: str, tier: str, icon: str, mmr: int, line: str, ratio: Optional[float],
              stats: Sequence[Tuple[str, str]], art: Optional[bytes], start: int = 0, games: Sequence[Tuple[int, int]] = (),
              most: Sequence[Tuple[str, str, str, Optional[bytes]]] = ()) -> bytes:
    """티어와 RP, 시즌 수치, 최근 게임, 많이 한 실험체. games는 오래된 순이고 항목은 게임 뒤 RP와 순위. most는 이름, 게임 수, 승률, 얼굴 그림"""
    base = rgb(TIER_COLOURS.get(icon, TIER_COLOURS['0']))
    bg, low, tint = mix(BLACK, base, .20), mix(BLACK, base, .09), mix(base, (255, 255, 255), .45)
    dim, top = mix(low, INK, .75), 170
    values = [start] + [rp for rp, _ in games]
    high, least = max(values), min(values)
    flow = high > least and len(games) > 1
    recent = top + 74
    people = recent + ((132 if flow else 74) if games else 0)
    card = Card(people + (74 if most else 0), bg)
    if art:
        _paste_art(card, art, top)
    else:
        _paste_tier(card, icon, W - PAD - 130, (top - 130) / 2, 130)
    card.text(PAD, 42, nickname, NAME, limit=400, weight='Bold')
    card.text(PAD, 67, season, LABEL, mix(bg, INK, .75), limit=400)
    x = float(PAD)
    if art:
        _paste_tier(card, icon, PAD - 5, 81, 36)
        x += 34
    card.text(x, 107, tier, NAME, tint)
    x = PAD + 5 + card.text(PAD - 2, 152, f'{mmr:,}', HERO, INK, 'Bold')
    x += card.text(x, 152, 'RP', VALUE) + 14
    if line:
        card.text(x, 152, line, LABEL, mix(bg, INK, .86))
    card.rect(0, top, W, card.image.height / SCALE, low)
    card.rect(0, top, W, top + 4, mix(bg, base, .35))
    if ratio:
        card.rect(0, top, W * ratio, top + 4, tint)
    _stats(card, top + 32, stats, dim)
    if games:
        card.rect(PAD, recent, W - PAD, recent + 1, mix(low, INK, .16))
        gain = values[-1] - start
        x = PAD + card.text(PAD, recent + 30, f'최근 {len(games)}게임', LABEL, dim) + 18
        x += card.text(x, recent + 30, '평균 순위', LABEL, dim) + 7
        card.text(x, recent + 30, f'{sum(p for _, p in games) / len(games):.1f}위', LABEL, weight='Bold')
        x = W - PAD - card.text(W - PAD, recent + 30, f'{gain:+,} RP'.replace('-', '−') if gain else '0 RP', LABEL, weight='Bold', align='r') - 18
        for name, value in (('최고', high), ('최저', least)) if flow else ():
            x -= card.text(x, recent + 30, f'{value:,}', LABEL, align='r') + 6
            x -= card.text(x, recent + 30, name, LABEL, dim, align='r') + 14
        columns, gap = max(10, len(games)), 5
        cell = (W - PAD * 2 - gap * (columns - 1)) / columns
        chips = people - 34
        if flow:
            # 점마다 바로 아래 칸이 그 게임의 순위
            points = [(PAD + max(0.0, (i - .5) * (cell + gap) - gap / 2), chips - 14 - (v - least) / (high - least) * 32) for i, v in enumerate(values)]
            _curve(card, visual._smooth(points), tint)
            card.dot(*points[-1], 5.5, INK)
        for i, (_, place) in enumerate(games):
            x = PAD + i * (cell + gap)
            fill, ink = ((mix(low, tint, .55), INK) if place == 1 else (mix(low, base, .30), INK) if place <= 3
                         else (mix(low, INK, .05), dim))
            card.rounded(x, chips, x + cell, chips + 22, 5, fill)
            card.text(x + cell / 2, chips + 17, str(place), LABEL, ink, align='m')
    if most:
        card.rect(PAD, people, W - PAD, people + 1, mix(low, INK, .16))
        _people(card, people + 37, [(name, f'{count}  {win}', face) for name, count, win, face in most], mix(low, base, .25), dim)
    return card.bytes()


def result_card(nickname: str, place: int, gain: int, played: str, tier: str, mmr: str, icon: str, art: Optional[bytes]) -> bytes:
    """랭크 게임 한 번의 결과. 순위와 RP 증감에 따라 색을 바꾸지 않음"""
    base = rgb(TIER_COLOURS.get(icon, TIER_COLOURS['0']))
    bg, height = mix(BLACK, base, .20), 176
    card = Card(height, bg)
    if art:
        _paste_art(card, art, height)
    else:
        _paste_tier(card, icon, W - PAD - 120, (height - 120) / 2, 120)
    card.text(PAD, 44, nickname, NAME, limit=400, weight='Bold')
    x = PAD - 2 + card.text(PAD - 2, 98, str(place), HERO, INK, 'Bold') + 3
    x += card.text(x, 98, '위', VALUE) + 14
    card.text(x, 98, f'{gain:+,} RP'.replace('-', '−') if gain else '0 RP', VALUE, weight='Bold')
    card.text(PAD, 126, played, LABEL, mix(bg, INK, .86), limit=400)
    x = PAD + (card.text(PAD, 150, tier, LABEL, mix(base, (255, 255, 255), .45)) + 9 if tier else 0)
    card.text(x, 150, mmr, LABEL, mix(bg, INK, .75))
    return card.bytes()


def _stats(card: Card, y: float, stats: Sequence[Tuple[str, str]], dim) -> None:
    """이름과 값을 같은 간격으로 한 줄에. 넘치면 값 글자 축소"""
    size, room = VALUE, W - PAD * 2
    while True:
        cells = [max(card.width(name, LABEL), card.width(value, size, 'Bold')) for name, value in stats]
        gap = (room - sum(cells)) / max(1, len(cells) - 1)
        if gap >= 20 or size <= LABEL:
            break
        size -= 1
    x = float(PAD)
    for (name, value), cell in zip(stats, cells):
        card.text(x, y, name, LABEL, dim)
        card.text(x, y + 26, value, size, weight='Bold')
        x += cell + min(gap, 110)


def _hero(card: Card, y: float, parts: Sequence[Tuple[str, str]]) -> float:
    """큰 숫자와 단위. 끝난 자리를 돌려줌"""
    x = PAD - 2.0
    for value, unit in parts:
        x += card.text(x, y, value, HERO, INK, 'Bold') + 4
        x += card.text(x, y, unit, VALUE) + 11
    return x


def character_card(title: str, line: str, grade: str, stats: Sequence[Tuple[str, str]], loadout: Sequence[Tuple[str, str]],
                   art: Optional[bytes], season: str = '', mates: Sequence[Tuple[str, str, Optional[bytes]]] = ()) -> bytes:
    """티어와 수치, 잘 맞는 실험체. loadout은 가장 많이 쓰는 특성과 전술 스킬. mates는 이름, 함께한 게임의 평균 순위 문구, 얼굴 그림"""
    base = rgb(GRADE_COLOURS.get(grade, GRADE_COLOURS['D']))
    bg, low, tint = mix(BLACK, base, .20), mix(BLACK, base, .09), mix(base, (255, 255, 255), .25)
    dim, top, split = mix(low, INK, .75), 176, 252
    card = Card(split + (114 if mates else 0), bg)
    if art:
        _paste_art(card, art, top)
    card.text(PAD, 44, title, NAME, limit=400, weight='Bold')
    card.text(PAD, 70, line, LABEL, mix(bg, INK, .75))
    width = card.text(PAD - 1, 146, grade, HERO, tint, 'Bold')
    card.text(PAD + 6 + width, 146, '티어', VALUE)
    card.rect(0, top, W, card.image.height / SCALE, low)
    _stats(card, top + 32, [*stats, *loadout], dim)
    if mates:
        card.rect(PAD, split, W - PAD, split + 1, mix(low, INK, .16))
        card.text(PAD, split + 30, '잘 맞는 실험체', LABEL, dim)
        card.text(W - PAD, split + 30, season, LABEL, dim, align='r')
        _people(card, split + 74, mates, mix(low, base, .25), dim, 'Bold')
    return card.bytes()


def playtime_card(nickname: str, minutes: int, compare: str, stats: Sequence[Tuple[str, str]], modes: Sequence[Tuple[str, str]],
                  rows: Sequence[Tuple[str, Sequence[float], str]]) -> bytes:
    """7일 합계와 날짜별 24시간 표. rows는 날짜, 시간대별 초, 하루 합계. 칸이 밝을수록 오래 플레이한 시각"""
    base = rgb(COLOURS['playtime'])
    bg, low = mix(BLACK, base, .20), mix(BLACK, base, .10)
    dim, tint, head = mix(low, INK, .75), mix(base, (255, 255, 255), .62), 116
    row, gap, left, right = 25, 3, 108, W - 130
    split = head + (104 if modes else 74)
    top = split + 20
    bottom = top + row * len(rows)
    card = Card(bottom + 36, bg)
    title = card.text(W - PAD, 42, '최근 7일 플레이 시간', LABEL, mix(bg, INK, .75), align='r')
    card.text(PAD, 42, nickname, NAME, limit=W - PAD * 2 - title - 24, weight='Bold')
    hours, rest = divmod(minutes, 60)
    x = _hero(card, 96, [(str(v), unit) for v, unit in ((hours, '시간'), (rest, '분')) if v or (unit == '분' and not hours)])
    if compare:
        card.text(x + 6, 96, compare, LABEL, mix(bg, INK, .86))
    card.rect(0, head, W, card.image.height / SCALE, low)
    _stats(card, head + 30, stats, dim)
    x = float(PAD)
    for name, count in modes:
        x += card.text(x, head + 87, name, LABEL, dim) + 6
        x += card.text(x, head + 87, f'{count}게임', LABEL, weight='Bold') + 22
    card.rect(PAD, split, W - PAD, split + 1, mix(low, INK, .16))
    cell = (right - left) / 24
    peak = max(max(values) for _, values, _ in rows) or 1
    for r, (day, values, total) in enumerate(rows):
        y = top + r * row
        card.text(PAD, y + 17, day, LABEL, dim)
        card.text(W - PAD, y + 17, total, LABEL, align='r')
        for c, value in enumerate(values):
            x = left + c * cell
            colour = mix(mix(low, base, .45), tint, (value / peak) ** .8) if value > 0 else mix(low, (255, 255, 255), .06)
            card.rounded(x, y, x + cell - gap, y + row - 4, 3, colour)
    for hour in (0, 6, 12, 18):
        card.text(left + hour * cell, bottom + 18, f'{hour}시', LABEL, dim)
    return card.bytes()


def _curve(card: Card, points: Sequence[Tuple[float, float]], colour, width: float = 3) -> None:
    card.shape(colour, lambda d, at: d.line([at(x, y) for x, y in points], fill=255, width=round(width * SCALE * 3), joint='curve'))


def concurrent_card(count: int, stats: Sequence[Tuple[str, str]], points: Sequence[Tuple[datetime, float]]) -> bytes:
    """지금 접속자와 7일 선 그래프. 마지막 점이 지금"""
    base = rgb(COLOURS['concurrent'])
    bg, low = mix(BLACK, base, .20), mix(BLACK, base, .09)
    tint, dim, line = mix(base, (255, 255, 255), .38), mix(low, INK, .75), mix(low, INK, .14)
    head, top, bottom, left, right = 122, 218, 352, 96, W - PAD
    card = Card(bottom + 38, bg)
    card.text(PAD, 44, '이터널 리턴 동시 접속자', NAME, weight='Bold')
    _hero(card, 98, [(f'{count:,}', '명')])
    card.rect(0, head, W, card.image.height / SCALE, low)
    _stats(card, head + 32, stats, dim)
    start, now = points[0][0], points[-1][0]
    span = (now - start).total_seconds()
    high = max(v for _, v in points)

    def at_x(t: datetime) -> float:
        return left + (t - start).total_seconds() / span * (right - left)

    def at_y(v: float) -> float:
        return bottom - v / high * (bottom - top)

    curve = visual._smooth([(at_x(t), at_y(v)) for t, v in points])
    card.shape(mix(low, base, .22), lambda d, at: d.polygon(
        [at(x, y) for x, y in [(left, bottom), *curve, (right, bottom)]], fill=255))
    for v in visual._ticks(0, high, 3):
        if v <= high:
            card.rect(left, at_y(v), right, at_y(v) + 1, line)
            card.text(left - 12, at_y(v) + 6, f'{v:,.0f}', LABEL, dim, align='r')
    day = start.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= now:
        after = day + timedelta(days=1)
        x0, x1 = at_x(max(day, start)), at_x(min(after, now))
        name = '오늘' if after > now else f'{day.month}/{day.day} {WEEKDAYS[day.weekday()]}'
        if day > start:
            card.rect(x0, top, x0 + 1, bottom, line)
        if x1 - x0 >= card.width(name, LABEL) + 8:
            card.text((x0 + x1) / 2, bottom + 24, name, LABEL, dim, align='m')
        elif after > now and x1 - x0 >= 26:
            card.text(right, bottom + 24, name, LABEL, dim, align='r')
        day = after
    _curve(card, curve, tint)
    card.dot(*curve[-1], 8.5, low)
    card.dot(*curve[-1], 5.5, INK)
    return card.bytes()


def season_card(title: str, left_text: Tuple[str, str], stats: Sequence[Tuple[str, str]], start: datetime, end: datetime, now: datetime,
                patches: Sequence[Tuple[datetime, str]], guesses: Sequence[Tuple[datetime, str]]) -> bytes:
    """남은 날과 시즌 기간 막대. 막대 위는 패치 적용일이고 guesses는 공지 전이라 흐리게 표시"""
    base = rgb(COLOURS['season'])
    bg, low = mix(BLACK, base, .20), mix(BLACK, base, .09)
    dim, faint = mix(low, INK, .75), mix(low, INK, .5)
    head, top, bottom, left, right = 122, 246, 260, PAD, W - PAD
    card = Card(bottom + 44, bg)
    card.text(PAD, 44, title, NAME, weight='Bold', limit=W - PAD * 2)
    _hero(card, 98, [left_text])
    card.rect(0, head, W, card.image.height / SCALE, low)
    _stats(card, head + 32, stats, dim)

    def at_x(t: datetime) -> float:
        return left + min(max((t - start) / (end - start), 0), 1) * (right - left)

    today = at_x(now)
    card.rounded(left, top, right, bottom, 7, mix(low, INK, .16))
    if today - left >= 14:
        card.rounded(left, top, today, bottom, 7, base)
    # 뒤에서부터 적어 간격이 좁으면 최근 패치 이름을 남김
    edge = right + 8.0
    for (when, label), known in [*((g, False) for g in reversed(guesses)), *((p, True) for p in reversed(patches))]:
        x, half, colour = at_x(when), card.width(label, LABEL) / 2, INK if known else faint
        if x + half > right:
            continue
        card.rect(x - .7, top - 9, x + .7, top - 3, colour)
        middle = max(x, left + half)
        if middle + half <= edge - 8:
            card.text(middle, top - 15, label, LABEL, colour, align='m')
            edge = middle - half
    if start <= now < end:
        card.dot(today, (top + bottom) / 2, 12, low)
        card.dot(today, (top + bottom) / 2, 9, INK)
        half = card.width('오늘', LABEL) / 2
        card.text(min(max(today, left + half), right - half), bottom + 28, '오늘', LABEL, align='m')
    return card.bytes()


Cut = Tuple[str, str, str, str, str, str]
Outlook = Tuple[str, int, Sequence[Tuple[datetime, float]], Sequence[Tuple[datetime, float, float, float]]]


def cut_card(sub: str, cuts: Sequence[Cut], rows: Sequence[Outlook], now: datetime, values: Sequence[int] = (),
             tops: Sequence[Tuple[str, str]] = (), edges: Sequence[Tuple[int, str]] = ()) -> bytes:
    """이터컷 기록, 시즌 종료까지의 예상, 상위권 RP 분포. cuts는 이름, 아이콘, RP, 하루 증감, 종료 예상, 예상 범위.
    rows는 이름, 색, 지금으로 끝나는 기록, 날마다 시각, 가운데, 낮은 값, 높은 값. tops는 주요 순위 RP, edges는 컷 RP와 색. 비어 있는 자료는 자리를 만들지 않음"""
    base = rgb(COLOURS['cut'])
    bg, low = mix(BLACK, base, .20), mix(BLACK, base, .09)
    dim, soft, head = mix(low, INK, .75), mix(bg, INK, .75), 0 if not cuts else 160 if any(cut[4] for cut in cuts) else 136
    top, bottom = head + 52, head + 220
    card = Card(bottom + (76 if tops else 38), bg)
    card.rect(0, head, W, card.image.height / SCALE, low)
    if cuts:
        card.text(PAD, 40, '이터컷', NAME, weight='Bold')
        card.text(W - PAD, 40, sub, LABEL, soft, align='r')
    for i, (name, icon, value, change, final, span) in enumerate(cuts):
        x = PAD + i * (W - PAD * 2) / 2
        _paste_tier(card, icon, x - 5, 51, 34)
        card.text(x + 32, 74, name, VALUE)
        about, number = value.startswith('약 '), value.removeprefix('약 ')
        at = x + (card.text(x, 117, '약', VALUE) + 6 if about else -1)
        at += card.text(at, 117, number, HERO, weight='Bold') + 7
        at += card.text(at, 117, 'RP', VALUE) + 14
        for at, y, label, number in ((at, 117, '24시간', change), (x, 143, '종료 예상', final)):
            if number:
                at += card.text(at, y, label, LABEL, soft) + 6
                at += card.text(at, y, number, LABEL, weight='Bold') + 8
        if span:
            card.text(at, 143, span, LABEL, soft)
    split = 446 if rows and values else W - PAD if rows else PAD - 30
    if rows:
        _outlook(card, rows, now, PAD + 58, split, top, bottom, low)
        _legend(card, head + 31, [(name, mix(rgb(colour), (255, 255, 255), .2)) for name, colour, *_ in rows])
    if values:
        _spread(card, values, edges, split + 30, W - PAD, top, bottom, low)
        card.text(W - PAD, head + 31, f'상위 {len(values):,}명', LABEL, dim, align='r')
    x = float(PAD)
    if tops:
        card.rect(PAD, bottom + 38, W - PAD, bottom + 39, mix(low, INK, .16))
    for name, value in tops:
        x += card.text(x, bottom + 63, name, LABEL, dim) + 7
        x += card.text(x, bottom + 63, value, LABEL, weight='Bold') + 28
    return card.bytes()


def _outlook(card: Card, rows: Sequence[Outlook], now: datetime, left: float, right: float, top: float, bottom: float, bg) -> None:
    """지난 컷과 예상 범위"""
    dim = mix(bg, INK, .75)
    first = min(past[0][0] for _, _, past, _ in rows)
    end = max(points[-1][0] for *_, past, future in rows for points in (past, future) if points)
    values = [v for _, _, past, _ in rows for _, v in past] + [v for *_, future in rows for f in future for v in f[2:]]
    pad = max(10, (max(values) - min(values)) * .1)
    ticks = visual._ticks(min(values) - pad, max(values) + pad, 4)
    low, high = ticks[0], ticks[-1]

    def at_point(t: datetime, v: float) -> Tuple[float, float]:
        return left + (t - first) / (end - first) * (right - left), bottom - (v - low) / (high - low) * (bottom - top)

    for v in ticks:
        y = at_point(now, v)[1]
        card.rect(left, y, right, y + 1, mix(bg, INK, .14))
        card.text(left - 12, y + 6, f'{v:,.0f}', LABEL, dim, align='r')
    x_now = at_point(now, low)[0]
    card.rect(x_now - .7, top, x_now + .7, bottom, mix(bg, INK, .45))
    for _, colour, past, future in (row for row in rows if row[3]):
        band = [at_point(*past[-1])] + [at_point(t, hi) for t, _, _, hi in future] + [at_point(t, lo) for t, _, lo, _ in reversed(future)]
        card.shape(mix(bg, rgb(colour), .3), lambda d, to: d.polygon([to(x, y) for x, y in band], fill=255))
    for _, colour, past, future in rows:
        ink = mix(rgb(colour), (255, 255, 255), .2)
        done, ahead = [at_point(t, v) for t, v in past], [at_point(*past[-1])] + [at_point(t, v) for t, v, _, _ in future]
        if len(done) > 1:
            _curve(card, done, ink)
        for a, b in list(zip(ahead, ahead[1:]))[::2]:
            _curve(card, [a, b], ink)
        for px_, py_ in (done[-1], ahead[-1]):
            card.dot(px_, py_, 7.5, bg)
            card.dot(px_, py_, 5.5, ink)
    half = card.width('오늘', LABEL) / 2
    start_text, end_text = f'{first.astimezone(KST):%-m/%-d}', f'{end.astimezone(KST):%-m/%-d} 종료' if end > now else ''
    x_now = min(max(x_now, left + half), right - (card.width(end_text, LABEL) + 16 if end_text else 0) - half)
    card.text(x_now, bottom + 24, '오늘', LABEL, align='m')
    if x_now - half - 16 > left + card.width(start_text, LABEL):
        card.text(left, bottom + 24, start_text, LABEL, dim)
    card.text(right, bottom + 24, end_text, LABEL, dim, align='r')


Gap = Tuple[str, str, int, Optional[int], Optional[int]]


def compare_card(name: str, sub: str, mmr: int, rows: Sequence[Gap]) -> bytes:
    """내 RP와 티어별 컷. rows는 이름, 아이콘, 지금 컷, 사이 인원, 종료 예상 컷. 모든 줄에 없는 값은 열을 만들지 않음"""
    base = rgb(COLOURS['cut'])
    bg, low = mix(BLACK, base, .20), mix(BLACK, base, .09)
    dim, soft, line = mix(low, INK, .75), mix(bg, INK, .75), mix(low, INK, .14)
    head, track, table = 92, 26, 92 + 26 * len(rows) + 58
    card = Card(table + 20 + 44 * len(rows), low)
    card.rect(0, 0, W, head, bg)
    end = W - PAD - card.text(W - PAD, 62, 'RP', VALUE, align='r') - 7
    end -= card.text(end, 62, f'{mmr:,}', HERO, weight='Bold', align='r')
    card.text(PAD, 40, name, NAME, weight='Bold', limit=end - PAD - 20)
    card.text(PAD, 69, sub, LABEL, soft)

    values = [mmr, *(v for row in rows for v in (row[2], row[4]) if v)]
    first, span = min(values), max(max(values) - min(values), 1)

    def at(value: int) -> float:
        return PAD + 12 + (value - first) / span * (W - PAD * 2 - 24)

    def ring(x: float, y: float, colour) -> None:
        card.dot(x, y, 8, colour)
        card.dot(x, y, 6, low)

    for i, (_, icon, cut, _, final) in enumerate(rows):
        y, colour = head + 24 + track * i, mix(rgb(TIER_COLOURS[icon]), (255, 255, 255), .2)
        card.rect(PAD, y - .5, W - PAD, y + .5, mix(low, INK, .22))
        if final:
            card.rect(min(at(cut), at(final)), y - 1.5, max(at(cut), at(final)), y + 1.5, mix(low, colour, .45))
            ring(at(final), y, colour)
        card.dot(at(cut), y, 4.5, colour)
    me, foot = at(mmr), head + 24 + track * len(rows) - 14
    card.rect(me - 1, head + 12, me + 1, foot, INK)
    half = card.width('나', LABEL, 'Bold') / 2
    card.text(min(max(me - half, PAD), W - PAD - half * 2), foot + 17, '나', LABEL, weight='Bold')

    def signed(value: int) -> str:
        return f'{mmr - value:+,}'.replace('-', '−') if mmr != value else '0'

    people, finals = any(row[3] is not None for row in rows), any(row[4] for row in rows)
    titles = ['지금 컷', '차이'] + ['사이 인원'] * people + ['종료 예상 컷', '차이'] * finals
    columns = {2: (420, W - PAD), 3: (330, 510, W - PAD), 4: (290, 400, 580, W - PAD), 5: (262, 350, 448, 592, W - PAD)}[len(titles)]
    for title, x in zip(titles, columns):
        left = x - card.text(x, table, title, LABEL, dim, align='r') - 13
        if title == '지금 컷':
            card.dot(left, table - 6, 4.5, dim)
        elif title == '종료 예상 컷':
            card.dot(left, table - 6, 6.5, dim)
            card.dot(left, table - 6, 4.5, low)
    for i, (tier, icon, cut, between, final) in enumerate(rows):
        y = table + 40 + 44 * i
        card.rect(PAD, y - 28, W - PAD, y - 27, line)
        _paste_tier(card, icon, PAD - 4, y - 22, 32)
        card.text(PAD + 34, y, tier, VALUE, weight='Bold')
        cells = [(f'{cut:,}', 'Medium'), (signed(cut), 'Bold')]
        if people:
            cells.append(('-' if between is None else f'{between:,}명', 'Medium'))
        if finals:
            cells += [(f'{final:,}', 'Medium'), (signed(final), 'Bold')] if final else [('-', 'Medium')] * 2
        for (text, weight), x in zip(cells, columns):
            card.text(x, y, text, VALUE, weight=weight, align='r')
    return card.bytes()


def _legend(card: Card, y: float, items: Sequence[Tuple[str, Tuple[int, int, int]]]) -> None:
    x = float(PAD)
    for name, colour in items:
        card.dot(x + 5.5, y - 6, 5.5, colour)
        x += 18 + card.text(x + 18, y, name, LABEL) + 20


def _spread(card: Card, values: Sequence[int], edges: Sequence[Tuple[int, str]], left: float, right: float, top: float, bottom: float, bg) -> None:
    """RP 분포 막대. 상위 20명의 긴 꼬리는 마지막 막대에 합침"""
    dim, step = mix(bg, INK, .75), 50 if right - left > 400 else 100
    low = min(values) // step * step
    cap = sorted(values, reverse=True)[min(19, len(values) - 1)]
    high = low + ((cap - low) // step + 1) * step
    ordered = sorted(edges, reverse=True)
    bins = [0] * ((high - low) // step)
    for v in values:
        bins[min((v - low) // step, len(bins) - 1)] += 1
    slot, peak = (right - left) / len(bins), max(bins)
    top += 20
    for i, count in enumerate(bins):
        # 컷이 막대 가운데에 걸리면 막대 색은 구간 중앙값 기준
        colour = next((rgb(c) for rp, c in ordered if low + (i + .5) * step >= rp), mix(bg, INK, .3))
        if count:
            card.rect(left + i * slot + .7, bottom - max(count / peak * (bottom - top), 2), left + (i + 1) * slot - .7, bottom, colour)
    tallest, label = bins.index(peak), f'{peak}명'
    card.text(max(left + (tallest + .5) * slot, left + card.width(label, LABEL) / 2), top - 7, label, LABEL, align='m')
    ends = [(left, f'{low:,}', 'l'), (right, f'{high - step:,} 이상' if max(values) >= high else f'{high:,}', 'r')]
    edge = left + card.width(ends[0][1], LABEL) + 20
    for x, text, align in ends:
        card.text(x, bottom + 24, text, LABEL, dim, align=align)
    limit = right - card.width(ends[1][1], LABEL) - 20
    for v in visual._ticks(low, high, 4):
        middle, half = left + (v - low) / (high - low) * (right - left), card.width(f'{v:,.0f}', LABEL) / 2
        if middle - half >= edge and middle + half <= limit:
            card.text(middle, bottom + 24, f'{v:,.0f}', LABEL, dim, align='m')
            edge = middle + half + 20
