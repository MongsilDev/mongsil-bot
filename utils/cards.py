"""
이미지 카드. 폭 720으로 그리고 PC 디스코드에서 550px로 표시됨
"""
import asyncio
import io
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

import aiohttp
from discord.ext import commands
from PIL import Image, ImageChops, ImageDraw, ImageFont

from utils import visual
from utils.api_client import api_client, labs_response
from utils.app_emojis import CHARACTER_KEYS
from utils.config import config
from utils.logging_config import get_logger
from utils.visual import COLOURS, GRADE_COLOURS, KST, TIER_COLOURS, _hex as rgb, _mix as mix

logger = get_logger('카드')

ROOT = Path(__file__).resolve().parent.parent
W, SCALE, PAD = 720, 3, 28
# PC 디스코드에서 34, 18, 16, 13px. 채팅 글자는 16px
HERO, NAME, VALUE, LABEL = 44, 24, 21, 17
INK = (247, 248, 250)
BLACK = (14, 15, 20)
WEEKDAYS = '월화수목금토일'

# Pretendard에 없는 한자와 가나가 있으면 Noto로 그림
PRETENDARD = re.compile(r'[ -~가-힣ㄱ-ㅣ−\u2026]*')

ART_TIMEOUT = 1.5
# 매시 0~2분에는 Labs 검색이 밀려 오래 기다리지 않음
SKIN_TIMEOUT = 2.5
ART_RETRY_SECONDS = 600
# 연결 실패와 5xx는 Labs 배포나 일시 지연이라 금방 풀림
ART_DOWN_SECONDS = 30
_art: Dict[str, Tuple[float, Optional[bytes]]] = {}
_faces: Dict[str, Sequence[Sequence[float]]] = {}
_faces_until = 0.0
_faces_lock = asyncio.Lock()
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


class Art(NamedTuple):
    """faces는 폭 390 기준 얼굴의 중심 x, y와 반지름. 데비&마를렌은 두 개, 자리를 모르면 비움"""
    data: bytes
    faces: Sequence[Sequence[float]] = ()


async def character_art(code: int, skin: Optional[int] = None) -> Optional[Art]:
    """반신 그림. 스킨 그림이 없으면 기본 그림"""
    return (skin and await _half(f'skin-half/{skin}')) or await art_of(CHARACTER_KEYS.get(code))


async def art_of(key: Optional[str]) -> Optional[Art]:
    return await _half(f'half/{key}') if key else None


async def character_face(code: int, skin: Optional[int] = None) -> Optional[Art]:
    return (skin and await _face(f'skin-half/{skin}', f'skin/{skin}')) or await face_of(CHARACTER_KEYS.get(code))


async def face_of(key: Optional[str]) -> Optional[Art]:
    return await _face(f'half/{key}', f'char/{key}') if key else None


async def _half(name: str) -> Optional[Art]:
    folder, key = name.split('/')
    data, faces = await asyncio.gather(labs_image(f'{folder}-lg/{key}.v1'), labs_faces())
    return Art(data, faces.get(key, ())) if data else None


async def _face(half: str, face: str) -> Optional[Art]:
    """얼굴 자리를 아는 반신 그림. 모르면 팬키트 얼굴 그림"""
    if (await labs_faces()).get(half.split('/')[1]) and (art := await _half(half)):
        return art
    data = await labs_image(f'{face}.v2')
    return Art(data) if data else None


async def loadout_icon(kind: str, code: Optional[int]) -> Optional[bytes]:
    """kind는 핵심 특성 trait, 전술 스킬 tac"""
    return await labs_image(f'{kind}/{code}.v1') if code else None


async def weapon_icons() -> Optional[bytes]:
    """무기 아이콘을 코드 순서로 한 줄에 놓은 그림"""
    return await labs_image('weapons.v2', 'png')


async def labs_faces() -> Dict[str, Sequence[Sequence[float]]]:
    """반신 그림마다 얼굴 자리. 받지 못하면 전에 받은 값을 씀"""
    global _faces, _faces_until
    async with _faces_lock:
        if time.monotonic() < _faces_until:
            return _faces
        _faces_until = time.monotonic() + ART_RETRY_SECONDS
        try:
            session = await api_client.get_session()
            async with labs_response(lambda t: session.get(f"{config.labs_url}/img/er-face.json", timeout=t), ART_TIMEOUT) as response:
                if response.status == 200:
                    _faces = {str(name): [[float(v) for v in face] for face in faces] for name, faces in (await response.json()).items()}
                else:
                    logger.warning(f"얼굴 자리 응답 {response.status}")
                    if response.status >= 500:
                        _faces_until = time.monotonic() + ART_DOWN_SECONDS
        except (aiohttp.ClientError, asyncio.TimeoutError, AttributeError, TypeError, ValueError) as e:
            logger.warning(f"얼굴 자리 받기 실패: {type(e).__name__}")
            _faces_until = time.monotonic() + ART_DOWN_SECONDS
        return _faces


def labs_allowed(interaction) -> bool:
    """Labs에 닉네임을 물어도 되는지. 한도를 넘으면 Labs 값 없이 카드를 만듦"""
    return not _labs_names.update_rate_limit(interaction)


class Averages(NamedTuple):
    """Labs가 집계한 이번 시즌 랭크. chars는 실험체 코드마다 평균 TK와 평균 딜"""
    games: int
    damage: float
    chars: Dict[int, Tuple[float, float]]


async def player_record(nickname: str) -> Tuple[Dict[int, int], Optional[Averages]]:
    """실험체 코드마다 이번 시즌 랭크에서 가장 많이 쓴 스킨과 랭크 평균. Labs가 답하지 않으면 비움"""
    token = os.getenv('LABS_BOT_TOKEN')
    if not token:
        return {}, None
    try:
        session = await api_client.get_session()
        async with labs_response(lambda t: session.get(f"{config.labs_api_url}/api/bot/skins", params={'n': nickname},
                                                       headers={'x-bot-token': token}, timeout=t), SKIN_TIMEOUT) as response:
            if response.status == 200:
                body = await response.json()
                average = body.get('average')
                return ({int(code): int(skin) for code, skin in dict(body['skins']).items()},
                        average and Averages(int(average['n']), float(average['dmg']),
                                             {int(code): (float(c['tk']), float(c['dmg'])) for code, c in average['chars'].items()}))
            if response.status != 404:
                logger.warning(f"Labs 스킨 응답 {response.status}")
    except (aiohttp.ClientError, asyncio.TimeoutError, AttributeError, KeyError, TypeError, ValueError) as e:
        logger.warning(f"Labs 스킨 조회 실패: {type(e).__name__}")
    return {}, None


async def player_skins(nickname: str) -> Dict[int, int]:
    return (await player_record(nickname))[0]


async def labs_image(name: str, kind: str = 'webp') -> Optional[bytes]:
    """labs에 있는 실험체 그림. 없는 그림은 10분, 연결 실패와 5xx는 30초 동안 다시 받지 않음"""
    until, data = _art.get(name, (0.0, None))
    if data or time.monotonic() < until:
        return data
    wait = ART_RETRY_SECONDS
    try:
        session = await api_client.get_session()
        async with labs_response(lambda t: session.get(f"{config.labs_url}/img/er/{name}.{kind}", timeout=t), ART_TIMEOUT) as response:
            if response.status == 200 and response.content_type.startswith('image/'):
                data = await response.read()
            else:
                logger.warning(f"실험체 그림 없음: {name} {response.status} {response.content_type}")
                if response.status >= 500:
                    wait = ART_DOWN_SECONDS
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        logger.warning(f"실험체 그림 받기 실패: {name} {type(e).__name__}")
        wait = ART_DOWN_SECONDS
    _art[name] = (time.monotonic() + wait, data)
    return data


def px(v: float) -> int:
    return round(v * SCALE)


@lru_cache(maxsize=64)
def font(size: int, weight: str = 'Bold', noto: bool = False) -> ImageFont.FreeTypeFont:
    if noto:
        return visual.font_px(px(size), weight != 'Medium')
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
        size = (max(1, px(x1) - px(x0)), max(1, px(y1) - px(y0)))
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

    def circle(self, x: float, y: float, radius: float, art: Art) -> None:
        """얼굴을 원 안에 맞춤"""
        size = px(x + radius) - px(x - radius)
        face = Image.open(io.BytesIO(art.data)).convert('RGBA')
        if art.faces:
            left, top, side = _round_box(art.faces)
            unit = face.width / 390
            face = face.crop((round(left * unit), round(top * unit), round((left + side) * unit), round((top + side) * unit)))
        face = face.resize((size, size), Image.Resampling.LANCZOS)
        mask = Image.new('L', (size * 3, size * 3), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size * 3 - 1, size * 3 - 1), fill=255)
        mask = mask.resize((size, size), Image.Resampling.BOX)
        self.image.paste(face, (px(x - radius), px(y - radius)), ImageChops.multiply(face.getchannel('A'), mask))

    def icon(self, x: float, y: float, size: float, data: bytes) -> None:
        picture = Image.open(io.BytesIO(data)).convert('RGBA').resize((px(size), px(size)), Image.Resampling.LANCZOS)
        self.image.paste(picture, (px(x), px(y)), picture)

    def stencil(self, x: float, y: float, size: float, strip: bytes, index: int, colour) -> None:
        """한 줄에 놓인 단색 아이콘 가운데 index번째 자리"""
        alpha = Image.open(io.BytesIO(strip)).convert('RGBA').getchannel('A')
        side = alpha.height
        mask = alpha.crop((side * index, 0, side * (index + 1), side)).resize((px(size), px(size)), Image.Resampling.LANCZOS)
        self.image.paste(colour, (px(x), px(y)), mask)

    def bytes(self) -> bytes:
        out = io.BytesIO()
        self.image.save(out, 'WEBP', quality=92, method=2)
        return out.getvalue()


def _round_box(faces: Sequence[Sequence[float]]) -> Tuple[float, float, float]:
    """얼굴과 머리카락이 원에 들어오는 정사각형의 왼쪽, 위, 한 변. 두 명이면 두 얼굴을 감싸는 원"""
    (ax, ay, ar), (bx, by, br) = faces[0], faces[-1]
    gap = math.hypot(ax - bx, ay - by)
    if not gap:
        side = min(230, max(150, ar * 4.2))
        return ax - side / 2, ay - ar * .3 - side / 2, side
    radius = (gap + ar + br) / 2
    near = (radius - ar) / gap
    side = radius * 2.1
    return ax + (bx - ax) * near - side / 2, ay + (by - ay) * near - side / 2, side


def _frame(art: Art, x: float, y: float, width: float, height: float, low: float = 0, size: float = 32) -> Tuple[Image.Image, float, float, float, float]:
    """얼굴 중심이 x, y에 오는 크기의 그림과 왼쪽, 위쪽, 얼굴 위쪽 끝, 턱. 얼굴은 width x height 안에 들어오고 반지름은 size까지. 그림 위쪽 끝은 low보다 내려오지 않음"""
    image = Image.open(io.BytesIO(art.data)).convert('RGBA')
    unit = image.width / 390
    # 자리를 모르는 새 그림은 얼굴이 있을 만한 범위를 넓게 잡음
    faces = art.faces or ((205, 222 if image.height > image.width * 1.4 else 135, 62),)
    left, right = min(f[0] - f[2] for f in faces), max(f[0] + f[2] for f in faces)
    top, chin = min(f[1] - f[2] for f in faces), max(f[1] + f[2] for f in faces)
    scale = min(.8, size / max(f[2] for f in faces), width / (right - left), height / (chin - top))
    image = image.resize((px(390 * scale), px(image.height / unit * scale)), Image.Resampling.LANCZOS)
    start = min(low, y - (top + chin) / 2 * scale)
    return image, x - (left + right) / 2 * scale, start, start + top * scale, start + chin * scale


def _paste_art(card: Card, art: Art, height: float) -> None:
    """오른쪽 위 반신 그림. 글자가 있는 왼쪽과 그림이 끝나는 자리는 페이드"""
    left, width = W - 280, 280
    image, x, y, _, _ = _frame(art, W - 135, height * .52, 200, height * .74)
    end = min(W, x + image.width / SCALE)
    image = image.crop((px(left - x), px(-y), px(left - x) + px(width), px(-y) + px(height)))
    fade = Image.new('L', (image.width, 1))
    fade.putdata([round(255 * max(0, min(1, i / SCALE / 90, (left + i / SCALE - x) / 30, (end - left - i / SCALE) / 45))) for i in range(image.width)])
    card.image.paste(image, (px(left), 0), ImageChops.multiply(image.getchannel('A'), fade.resize(image.size)))


def _paste_side(card: Card, art: Art, width: float, height: float) -> None:
    """왼쪽 열을 카드 맨 위부터 채우는 반신 그림. 제목이 놓이는 위쪽과 글자가 놓이는 아래쪽은 흐려짐"""
    # 얼굴은 제목 아래와 순위 글자 위 사이
    head, foot = 44, height - 34
    image, x, y, brow, chin = _frame(art, width / 2, (head + foot) / 2, width - 24, foot - head - 8, 26, max(32, height * .13))
    bottom = min(height, y + image.height / SCALE)
    end = min(width, x + image.width / SCALE)
    image = image.crop((px(-x), px(-y), px(-x) + px(width), px(-y) + px(height)))
    # 그림 위쪽 끝이 카드 안에 있으면 끝선이 보이지 않게 완전히 흐려짐
    start, faint = max(20, y), 0 if y > 0 else .15
    clear, low, end_y = max(start + 20, min(start + 60, brow)), max(bottom - 110, chin + 2), bottom - 12
    fade = Image.new('L', (1, image.height))
    fade.putdata([round(255 * max(0, min(1, faint + (1 - faint) * (i / SCALE - start) / (clear - start) if i / SCALE > start else faint,
                                         (end_y - i / SCALE) / (end_y - low)))) for i in range(image.height)])
    side = Image.new('L', (image.width, 1))
    side.putdata([round(255 * max(0, min(1, 1 if x <= 0 else (i / SCALE - x) / 30, 1 if end == width else (end - i / SCALE) / 30))) for i in range(image.width)])
    mask = ImageChops.multiply(fade.resize(image.size), side.resize(image.size))
    card.image.paste(image, (0, 0), ImageChops.multiply(image.getchannel('A'), mask))


def _paste_tier(card: Card, icon: str, x: float, y: float, size: float) -> None:
    badge = Image.open(ROOT / f'assets/tier/{icon}.webp').convert('RGBA').resize((px(size), px(size)), Image.Resampling.LANCZOS)
    card.image.paste(badge, (px(x), px(y)), badge)


def _people(card: Card, y: float, people: Sequence[Tuple[str, str, Optional[Art]]], base) -> None:
    """한 줄에 세 명까지. people은 이름, 수치, 얼굴 그림"""
    cell = (W - PAD * 2) / 3
    for i, (name, line, face) in enumerate(people):
        x = PAD + cell * i
        card.dot(x + 23, y, 23, base)
        if face:
            card.circle(x + 23, y, 23, face)
        card.text(x + 56, y - 5, name, LABEL)
        card.text(x + 56, y + 18, line, LABEL, weight='Bold')


def _most(card: Card, y: float, people: Sequence[Tuple[str, Sequence[Tuple[str, str]], Optional[Art]]], base, dim) -> None:
    """한 줄에 세 명까지. people은 이름, 이름 아래에 두 칸씩 놓는 수치 줄, 얼굴 그림"""
    cell = (W - PAD * 2) / 3
    second = 66 + max(card.width(left, LABEL) for _, rows, _ in people for left, _ in rows)
    for i, (name, rows, face) in enumerate(people):
        x = PAD + cell * i
        card.dot(x + 23, y, 23, base)
        if face:
            card.circle(x + 23, y, 23, face)
        line = y + (6 if len(rows) > 1 else 7) - 12 * len(rows)
        card.text(x + 56, line, name, LABEL)
        for left, right in rows:
            line += 24
            card.text(x + 56, line, left, LABEL, dim)
            card.text(x + second, line, right, LABEL, dim)


def rank_card(nickname: str, season: str, tier: str, icon: str, mmr: int, line: str, ratio: Optional[float],
              stats: Sequence[Tuple[str, str]], art: Optional[Art], start: int = 0, games: Sequence[Tuple[int, int]] = (),
              most: Sequence[Tuple[str, Sequence[Tuple[str, str]], Optional[Art]]] = ()) -> bytes:
    """티어와 RP, 시즌 수치, 최근 게임, 많이 한 실험체. games는 오래된 순이고 항목은 게임 뒤 RP와 순위. most는 이름, 두 칸씩 놓는 수치 줄, 얼굴 그림"""
    base = rgb(TIER_COLOURS.get(icon, TIER_COLOURS['0']))
    bg, low, tint = mix(BLACK, base, .20), mix(BLACK, base, .09), mix(base, (255, 255, 255), .45)
    dim, top = mix(low, INK, .75), 150
    values = [start] + [rp for rp, _ in games]
    high, least = max(values), min(values)
    flow = high > least and len(games) > 1
    recent = top + 74
    people = recent + ((128 if flow else 74) if games else 0)
    bottom = 50 + 24 * len(most[0][1]) if most else 0
    card = Card(people + bottom, bg)
    if art:
        _paste_art(card, art, top)
    else:
        _paste_tier(card, icon, W - PAD - 116, (top - 116) / 2, 116)
    card.text(PAD, 43, nickname, NAME, limit=400, weight='Bold')
    x = float(PAD)
    if art:
        _paste_tier(card, icon, PAD - 5, 53, 32)
        x += 30
    x += card.text(x, 76, tier, VALUE, tint) + 14
    card.text(x, 76, season, LABEL, mix(bg, INK, .75))
    x = PAD + 5 + card.text(PAD - 2, 127, f'{mmr:,}', HERO, INK, 'Bold')
    x += card.text(x, 127, 'RP', VALUE) + 14
    if line:
        card.text(x, 127, line, LABEL, mix(bg, INK, .86))
    card.rect(0, top, W, card.image.height / SCALE, low)
    card.rect(0, top, W, top + 4, mix(bg, base, .35))
    if ratio:
        card.rect(0, top, W * ratio, top + 4, tint)
    _stats(card, top + 32, stats, dim)
    if games:
        card.rect(PAD, recent, W - PAD, recent + 1, mix(low, INK, .16))
        gain = values[-1] - start
        x = PAD + card.text(PAD, recent + 28, f'최근 {len(games)}게임', LABEL, dim) + 18
        x += card.text(x, recent + 28, '평균 순위', LABEL, dim) + 7
        card.text(x, recent + 28, f'{visual.fixed(sum(p for _, p in games) / len(games), 1)}위', LABEL, weight='Bold')
        x = W - PAD - card.text(W - PAD, recent + 28, f'{gain:+,} RP'.replace('-', '−') if gain else '0 RP', LABEL, weight='Bold', align='r') - 18
        for name, value in (('최고', high), ('최저', least)) if flow else ():
            x -= card.text(x, recent + 28, f'{value:,}', LABEL, align='r') + 6
            x -= card.text(x, recent + 28, name, LABEL, dim, align='r') + 14
        columns, gap = max(10, len(games)), 5
        cell = (W - PAD * 2 - gap * (columns - 1)) / columns
        chips = people - 34
        if flow:
            # 점마다 바로 아래 칸이 그 게임의 순위
            points = [(PAD + max(0.0, (i - .5) * (cell + gap) - gap / 2), chips - 13 - (v - least) / (high - least) * 30) for i, v in enumerate(values)]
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
        _most(card, people + bottom / 2, most, mix(low, base, .25), dim)
    return card.bytes()


class Standing(NamedTuple):
    """순위표 한 줄. change는 '▲2', '▼1', '신규'. games가 0이면 전적 없음. member와 place는 서버 순위에서 이름 아래 둘째 줄"""
    rank: int
    name: str
    mmr: int
    games: int
    wins: int
    avg_rank: float
    icon: str
    change: str = ''
    member: str = ''
    place: str = ''
    face: Optional[Art] = None


UP, DOWN = (94, 200, 130), (236, 104, 112)


class Usage(NamedTuple):
    """한 서버의 최근 30일. days는 오래된 날부터 오늘까지의 명령어 횟수고 기록이 없으면 비움"""
    days: Sequence[int]
    since: str
    top: Sequence[Tuple[str, int]]
    features: Sequence[str]


def _fit(text: str, size: int, room: float, weight: str = 'Medium') -> str:
    if Card.width(text, size, weight) <= room:
        return text
    while text and Card.width(text + '…', size, weight) > room:
        text = text[:-1]
    return text.rstrip() + '…'


def _change(card: Card, x: float, y: float, change: str, dim) -> None:
    if change[:1] not in ('▲', '▼'):
        card.text(x, y, change, LABEL, dim)
        return
    up = change[0] == '▲'
    corners = [(x, y - 1), (x + 10, y - 1), (x + 5, y - 10)] if up else [(x, y - 10), (x + 10, y - 10), (x + 5, y - 1)]
    card.shape(UP if up else DOWN, lambda d, at: d.polygon([at(*p) for p in corners], fill=255), (x - 1, y - 13, x + 12, y + 2))
    card.text(x + 14, y, change[1:], LABEL, UP if up else DOWN)


def ranking_card(title: str, notes: Sequence[str], rows: Sequence[Standing], lead: int, art: Optional[Art], mark: bool = False,
                 tiers: bool = False) -> bytes:
    """왼쪽은 lead번째 유저의 실험체와 RP, 오른쪽은 순위표. mark는 lead 줄 강조, tiers는 순위 변동 대신 티어와 둘째 줄"""
    slate, base = (128, 142, 178), rgb(visual.COLOURS['ranking'])
    bg, low = mix(BLACK, slate, .26), mix(BLACK, slate, .09)
    dim, soft, side, head = mix(low, INK, .68), mix(bg, INK, .75), 208, 44
    line = 46 if tiers else 38
    height = max(head + line * len(rows) + 12, 276 + 24 * len(notes))
    # 줄이 적으면 간격을 넓히고 표를 세로 가운데에
    line = min(line + 10, (height - head - 12) / len(rows))
    head += (height - head - 12 - line * len(rows)) / 2
    card, top = Card(height, low), rows[lead]
    card.rect(0, 0, side, height, bg)
    foot = height - 28 - 24 * len(notes)
    if art:
        _paste_side(card, art, side, foot - 54)
    else:
        size = min(120, foot - 130)
        _paste_tier(card, top.icon, (side - size) / 2, (foot - 54 - size) / 2, size)
    name, _, kind = title.rpartition(' ')
    name = _fit(name, LABEL, side - 36 - card.width(kind, LABEL, 'Bold'), 'Bold')
    card.text(20, 34, f'{name} {kind}', VALUE, weight='Bold', limit=side - 32)
    x = 20 + card.text(20, foot - 66, f'{top.rank:,}위', VALUE, weight='Bold')
    if tiers:
        _paste_tier(card, top.icon, x + 4, foot - 88, 28)
    else:
        _change(card, x + 10, foot - 67, top.change, soft)
    card.text(20, foot - 36, _fit(top.name, LABEL, side - 32, 'Bold'), NAME, weight='Bold', limit=side - 32)
    x = 20 + card.text(20, foot, f'{top.mmr:,}', 32, weight='Bold')
    card.text(x + 6, foot, 'RP', LABEL)
    for i, note in enumerate(notes):
        card.text(20, foot + 30 + 24 * i, note, LABEL, soft)

    columns = (534, 588, 638, W - 20)
    for name, x in zip(('RP', '게임', '승률', '평균'), columns):
        card.text(x, head - 14, name, LABEL, dim, align='r')
    # 순위 변동 기록은 상위 100명뿐이라 그 아래에서는 네 자리 순위까지 변동 자리를 씀
    large = max(r.rank for r in rows) > 99
    changed = max(card.width(r.change.lstrip('▲▼'), LABEL) + 14 * r.change.startswith(('▲', '▼')) for r in rows)
    right = 36 if tiers or not large else 38 if changed else 48
    face = side + max(92, right + 26 + changed)
    for i, r in enumerate(rows):
        y = head + line * i
        middle, chosen = y + line / 2, mark and i == lead
        base_y = middle + 6
        if chosen:
            card.rect(side, y, W, y + line, mix(low, base, .38))
        elif i:
            card.rect(side + 14, y, W - 20, y + 1, mix(low, INK, .08))
        card.text(side + (right if r.rank > 9 else 30), base_y, str(r.rank), LABEL,
                  (240, 196, 104) if r.rank < 4 else INK if chosen else dim, 'Bold', align='r')
        if tiers:
            _paste_tier(card, r.icon, side + 38, middle - 14, 28)
        else:
            _change(card, side + right + 6, base_y, r.change, dim)
        card.dot(face, middle, 14, mix(low, INK, .16))
        if r.face:
            card.circle(face, middle, 14, r.face)
        line_y = base_y - 10 if tiers else base_y
        room = columns[0] - Card.width(f'{r.mmr:,}', LABEL, 'Bold') - face - 29
        size = LABEL if card.width(r.name, LABEL, 'Bold') <= room else LABEL - 1
        card.text(face + 21, line_y, _fit(r.name, size, room, 'Bold'), size, weight='Bold')
        if tiers:
            x = face + 21 + card.text(face + 21, base_y + 11, _fit(r.member, LABEL, 220), LABEL, dim) + 10
            card.text(x, base_y + 11, r.place, LABEL, dim)
        stats = (f'{r.games:,}', f'{visual.fixed(r.wins / r.games * 100)}%', f'{visual.fixed(r.avg_rank, 1)}위') if r.games else ('-',) * 3
        card.text(columns[0], line_y, f'{r.mmr:,}', LABEL, weight='Bold', align='r')
        for x, value in zip(columns[1:], stats):
            card.text(x, line_y, value, LABEL, mix(low, INK, .88), align='r')
    return card.bytes()


def _wrap(items: Sequence[str], size: int, room: float) -> List[str]:
    """쉼표로 잇되 room을 넘으면 다음 줄로 넘김"""
    lines: List[str] = []
    for item in items:
        if lines and Card.width(f'{lines[-1]}, {item}', size) <= room:
            lines[-1] += f', {item}'
        else:
            lines.append(item)
    return [f'{line},' for line in lines[:-1]] + lines[-1:]


def info_card(name: str, sub: str, picture: Optional[bytes], facts: Sequence[Tuple[str, str]], usage: Optional[Usage] = None) -> bytes:
    """서버의 30일 사용량과 켜진 기능, 몽실봇 현황. facts는 세 개씩 한 줄이고 usage가 없으면 DM"""
    base = rgb(COLOURS['info'])
    bg, low = mix(BLACK, base, .24), mix(BLACK, base, .09)
    soft, dim, rule = mix(bg, INK, .75), mix(low, INK, .7), mix(low, INK, .16)
    # 명령어 종류가 적은 서버는 빈 자리가 커지지 않게 그래프도 낮춤
    head, plot = 84, 64 + 38 * min(4, max(2, len(usage.top) - 1)) if usage and usage.days else 0
    features = _wrap(usage.features, LABEL, W - PAD * 2 - 80) if usage else []
    grid = head + plot + (16 + 23 * len(features) if features else 0)
    height = grid + 10 + 25 * math.ceil(len(facts) / 3) + 11
    card = Card(height, low)
    card.rect(0, 0, W, head, bg)
    if picture:
        card.circle(PAD + 28, head / 2, 28, Art(picture))
    else:
        card.dot(PAD + 28, head / 2, 28, mix(BLACK, base, .75))
        card.text(PAD + 28, head / 2 + 10, name[:1], 28, weight='Bold', align='m')
    room = W - PAD * 2 - 72
    if usage:
        total = sum(usage.days)
        unit = card.text(W - PAD, 65, '회', LABEL, align='r')
        card.text(W - PAD - unit - 4, 65, f'{total:,}', 36, weight='Bold', align='r')
        card.text(W - PAD, 30, '최근 30일 명령어', LABEL, soft, align='r')
        room -= 170
    card.text(PAD + 72, 38, _fit(name, NAME, room, 'Bold'), NAME, weight='Bold')
    card.text(PAD + 72, 63, sub, LABEL, soft)
    if plot:
        _days(card, usage, PAD, 390, head + 34, head + plot - 44, mix(low, base, .95), rule, dim)
        for i, (command, count) in enumerate(usage.top):
            y = head + 38 + 38 * i
            card.text(430, y, f'/{command}', LABEL)
            card.text(W - PAD, y, f'{count:,}회', LABEL, weight='Bold', align='r')
            card.rect(430, y + 8, W - PAD, y + 11, mix(low, INK, .1))
            card.rect(430, y + 8, 430 + (W - PAD - 430) * count / usage.top[0][1], y + 11, mix(low, base, .9))
        card.rect(PAD, head + plot, W - PAD, head + plot + 1, rule)
    if features:
        card.text(PAD, head + plot + 26, '켜진 기능', LABEL, dim)
        for i, line in enumerate(features):
            card.text(PAD + 80, head + plot + 26 + 23 * i, line, LABEL)
        card.rect(PAD, grid, W - PAD, grid + 1, rule)
    columns = [facts[i::3] for i in range(3)]
    labels = [max(card.width(k, LABEL) for k, _ in c) + 8 for c in columns]
    widths = [a + max(card.width(v, LABEL, 'Bold') for _, v in c) for a, c in zip(labels, columns)]
    x = PAD
    if usage:
        card.text(x, grid + 28, '몽실봇', LABEL, dim)
        x += 80
    gap = (W - PAD - x - sum(widths)) / 2
    for column, label, width in zip(columns, labels, widths):
        for i, (key, value) in enumerate(column):
            card.text(x, grid + 28 + 25 * i, key, LABEL, dim)
            card.text(x + label, grid + 28 + 25 * i, value, LABEL, weight='Bold')
        x += width + gap
    return card.bytes()


def _days(card: Card, usage: Usage, left: float, right: float, top: float, bottom: float, colour, rule, dim) -> None:
    """하루 막대. 가장 많은 날에만 횟수를 적고, 적은 횟수가 꽉 찬 막대가 되지 않게 눈금은 3회부터"""
    step, most = (right - left) / len(usage.days), max(usage.days)
    thick = min(step / 2 - 1.5, 11)
    for i, count in enumerate(usage.days):
        if count:
            tall = max(3, (bottom - top) * count / max(3, most))
            x = left + step * (i + .5)
            card.rounded(x - thick, bottom - tall, x + thick, bottom, 2, colour, bottom=False)
    x = left + step * (usage.days.index(most) + .5)
    half = card.width(f'{most:,}회', LABEL) / 2
    card.text(min(max(x, left + half), right - half), bottom - (bottom - top) * most / max(3, most) - 7, f'{most:,}회', LABEL, dim, align='m')
    card.rect(left, bottom, right, bottom + 1, rule)
    card.text(left, bottom + 22, usage.since, LABEL, dim)
    card.text(right, bottom + 22, '오늘', LABEL, dim, align='r')


def result_card(nickname: str, place: int, gain: int, played: str, tier: str, mmr: str, icon: str, art: Optional[Art]) -> bytes:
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


ICON = 22


def _facts(card: Card, y: float, facts: Sequence[Tuple[str, str, str, Optional[bytes]]], dim) -> None:
    """이름, 값, 값 아래 보조 수치를 같은 간격으로 한 줄에. 아이콘은 값 앞"""
    size = VALUE
    while True:
        cells = [max(card.width(name, LABEL), card.width(value, size, 'Bold') + (ICON + 6 if icon else 0), card.width(note, LABEL))
                 for name, value, note, icon in facts]
        gap = (W - PAD * 2 - sum(cells)) / max(1, len(cells) - 1)
        if gap >= 20 or size <= LABEL:
            break
        size -= 1
    x = float(PAD)
    for (name, value, note, icon), cell in zip(facts, cells):
        card.text(x, y, name, LABEL, dim)
        if icon:
            card.icon(x, y + 26 - size * .36 - ICON / 2, ICON, icon)
        card.text(x + (ICON + 6 if icon else 0), y + 26, value, size, weight='Bold')
        card.text(x, y + 49, note, LABEL, dim)
        x += cell + min(gap, 110)


def _hero(card: Card, y: float, parts: Sequence[Tuple[str, str]]) -> float:
    """큰 숫자와 단위. 끝난 자리를 돌려줌"""
    x = PAD - 2.0
    for value, unit in parts:
        x += card.text(x, y, value, HERO, INK, 'Bold') + 4
        x += card.text(x, y, unit, VALUE) + 11
    return x


def character_card(title: str, line: str, grade: str, rank: Tuple[int, int], stats: Sequence[Tuple[str, str, str]],
                   loadout: Sequence[Tuple[str, str, str, Optional[bytes]]], art: Optional[Art], season: str = '',
                   mates: Sequence[Tuple[str, str, Optional[Art]]] = (), weapon: Optional[Tuple[bytes, int]] = None) -> bytes:
    """티어와 수치, 잘 맞는 팀원. rank는 전체 조합 수와 그 가운데 순위, stats는 이름, 값, 순위. loadout은 가장 많이 쓰는 특성과 전술 스킬의
    이름, 비율, 아이콘. mates는 이름, 함께한 게임의 평균 순위 문구, 얼굴 그림. weapon은 무기 아이콘 줄과 그 안의 자리"""
    base = rgb(GRADE_COLOURS.get(grade, GRADE_COLOURS['D']))
    bg, low, tint = mix(BLACK, base, .20), mix(BLACK, base, .09), mix(base, (255, 255, 255), .25)
    dim, soft, top, split = mix(low, INK, .75), mix(bg, INK, .75), 176, 276
    card = Card(split + (114 if mates else 0), bg)
    if art:
        _paste_art(card, art, top)
    if weapon:
        card.stencil(PAD - 2, 23, 26, *weapon, soft)
    card.text(PAD + (30 if weapon else 0), 44, title, NAME, limit=370, weight='Bold')
    card.text(PAD, 70, line, LABEL, soft)
    x = PAD + 6 + card.text(PAD - 1, 146, grade, HERO, tint, 'Bold')
    x += card.text(x, 146, '티어', VALUE) + 18
    x += card.text(x, 146, f'{rank[0]}개 중', LABEL, soft) + 6
    card.text(x, 146, f'{rank[1]}위', VALUE, weight='Bold')
    card.rect(0, top, W, card.image.height / SCALE, low)
    _facts(card, top + 32, [*((*stat, None) for stat in stats), *loadout], dim)
    if mates:
        card.rect(PAD, split, W - PAD, split + 1, mix(low, INK, .16))
        card.text(PAD, split + 30, '잘 맞는 팀원', LABEL, dim)
        card.text(W - PAD, split + 30, season, LABEL, dim, align='r')
        _people(card, split + 74, mates, mix(low, base, .25))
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
    card.shape(colour, lambda d, at: d.line([at(x, y) for x, y in points], fill=255, width=round(width * SCALE * 3), joint='curve'),
               _around(points, width))


def _around(points: Sequence[Tuple[float, float]], margin: float = 0) -> Tuple[float, float, float, float]:
    """점을 모두 담는 자리"""
    xs, ys = zip(*points)
    return min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin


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
    area = [(left, bottom), *curve, (right, bottom)]
    card.shape(mix(low, base, .22), lambda d, at: d.polygon([at(x, y) for x, y in area], fill=255), _around(area))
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
        card.shape(mix(bg, rgb(colour), .3), lambda d, to: d.polygon([to(x, y) for x, y in band], fill=255), _around(band))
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
