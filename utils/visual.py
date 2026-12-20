"""
카드 색과 차트 이미지. 명령어 카드와 웹 미리보기 공용
"""
import io
import math
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

import discord
from discord import ui
from PIL import Image, ImageDraw, ImageFont

KST = timezone(timedelta(hours=9))

# 티어 아이콘 번호별 카드 색. 아이콘의 주조색을 어두운 배경에서 보이게 밝힘
TIER_COLOURS = {
    '0': 0x6B7280, '1': 0x8A9199, '2': 0xC0773A, '3': 0x8EA7C4, '4': 0xE0B356,
    '5': 0x4FC2B4, '6': 0xA78BDB, '7': 0x8C9BE8, '8': 0x5BB6E0, '9': 0xD9A24A, '10': 0xE84C7D,
}

# 명령어별 고정 색
COLOURS = {
    'concurrent': 0x3BA55C,
    'season': 0xF0B232,
    'cut': 0xE84C7D,
    'tournament': 0x26F1F6,
    'playtime': 0x5865F2,
    'ranking': 0xD9A24A,
    'info': 0x5865F2,
    'animal': 0xF47B67,
    'join': 0x3BA55C,
    'new_account': 0xF0B232,
    'leave': 0x80848E,
    'kick': 0xE8833A,
    'ban': 0xED4245,
}

# 차트 배경은 디스코드 다크 모드 카드색. 라이트 모드에서도 한 패널로 보임
BG = (43, 45, 49)
GRID = (63, 65, 71)
TEXT = (219, 222, 225)
SUBTEXT = (148, 155, 164)

FONT_FILES = [
    ('/usr/share/fonts/opentype/noto/NotoSansCJK-{w}.ttc', 1),
    ('data/NanumGothic.ttf', 0),
]
_fonts: Dict[Tuple[int, bool], ImageFont.FreeTypeFont] = {}

# 2배로 그린 뒤 줄여 계단 현상 제거
SCALE = 2


def colour(name: str) -> discord.Colour:
    return discord.Colour(COLOURS[name])


def tier_colour(icon: str) -> discord.Colour:
    return discord.Colour(TIER_COLOURS.get(str(icon), TIER_COLOURS['0']))


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = (size, bold)
    if key not in _fonts:
        for path, index in FONT_FILES:
            try:
                _fonts[key] = ImageFont.truetype(path.format(w='Bold' if bold else 'Regular'), size * SCALE, index=index)
                break
            except OSError:
                continue
        else:
            _fonts[key] = ImageFont.load_default(size * SCALE)
    return _fonts[key]


def attach(view: ui.LayoutView, name: str, data: bytes) -> str:
    """뷰에 이미지 파일을 붙이고 컴포넌트용 attachment 주소 반환"""
    files = view.__dict__.setdefault('_card_files', {})
    files[name] = data
    return f'attachment://{name}'


def attached(view: ui.LayoutView) -> Dict[str, bytes]:
    return view.__dict__.get('_card_files', {})


def files_of(view: ui.LayoutView) -> List[discord.File]:
    return [discord.File(io.BytesIO(data), filename=name) for name, data in attached(view).items()]


def gauge(ratio: float, width: int = 12) -> str:
    """텍스트 게이지. 0이 아니면 최소 한 칸"""
    ratio = min(max(ratio, 0.0), 1.0)
    filled = max(1, round(ratio * width)) if ratio > 0 else 0
    return '▰' * filled + '▱' * (width - filled)


def _canvas(w: int, h: int) -> Tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new('RGB', (w * SCALE, h * SCALE), BG)
    return img, ImageDraw.Draw(img)


def _png(img: Image.Image) -> bytes:
    out = io.BytesIO()
    img.resize((img.width // SCALE, img.height // SCALE), Image.LANCZOS).save(out, 'PNG', optimize=True)
    return out.getvalue()


def _hex(value: int) -> Tuple[int, int, int]:
    return (value >> 16) & 255, (value >> 8) & 255, value & 255


def _mix(a: Tuple[int, int, int], b: Tuple[int, int, int], t: float) -> Tuple[int, int, int]:
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _smooth(line: Sequence[Tuple[float, float]], steps: int = 10) -> List[Tuple[float, float]]:
    """단조 3차 보간. 점 사이를 곡선으로 잇되 최고와 최저를 넘지 않음"""
    n = len(line)
    if n < 3:
        return list(line)
    xs, ys = [p[0] for p in line], [p[1] for p in line]
    h = [max(xs[i + 1] - xs[i], 1e-9) for i in range(n - 1)]
    d = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]
    m = [d[0]] + [0.0 if d[i - 1] * d[i] <= 0 else (d[i - 1] + d[i]) / 2 for i in range(1, n - 1)] + [d[-1]]
    for i in range(n - 1):
        if d[i] == 0:
            m[i] = m[i + 1] = 0.0
            continue
        a, b = m[i] / d[i], m[i + 1] / d[i]
        if a * a + b * b > 9:
            t = 3 / math.sqrt(a * a + b * b)
            m[i], m[i + 1] = t * a * d[i], t * b * d[i]
    out = []
    for i in range(n - 1):
        for k in range(steps):
            t = k / steps
            h00, h10 = 2 * t ** 3 - 3 * t ** 2 + 1, t ** 3 - 2 * t ** 2 + t
            h01, h11 = -2 * t ** 3 + 3 * t ** 2, t ** 3 - t ** 2
            out.append((xs[i] + t * h[i],
                        h00 * ys[i] + h10 * h[i] * m[i] + h01 * ys[i + 1] + h11 * h[i] * m[i + 1]))
    out.append(line[-1])
    return out


def _ticks(lo: float, hi: float, count: int = 5) -> List[float]:
    # 값이 모두 같으면 위아래로 넓혀 서로 다른 정수 눈금이 생기게 함
    if hi <= lo:
        lo = max(lo - count / 2, 0) if lo >= 0 else lo - count / 2
        hi = lo + count
    raw = max(hi - lo, 1) / count
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    ticks = [start]
    while ticks[-1] < hi:
        ticks.append(ticks[-1] + step)
    return ticks


def line_chart(points: Sequence[Tuple[datetime, float]], accent: int, *, hours: int = 24,
               mark_extremes: bool = True, width: int = 720, height: int = 240) -> Optional[bytes]:
    """시간 축 선 그래프. 아래 채움, 최고와 최저 표시"""
    return lines_chart([(points, accent)], hours=hours, mark_extremes=mark_extremes, fill=True,
                       label_low=mark_extremes, end_labels=True, width=width, height=height)


def lines_chart(series: Sequence[Tuple[Sequence[Tuple[datetime, float]], int]], *, hours: int = 24,
                mark_extremes: bool = False, fill: bool = False, end_labels: bool = False,
                legend: Sequence[str] = (), label_low: bool = False,
                width: int = 720, height: int = 240) -> Optional[bytes]:
    colours = [accent for _, accent in series]
    series = [([(t, v) for t, v in pts if v is not None], accent) for pts, accent in series]
    series = [(pts, accent) for pts, accent in series if len(pts) >= 2]
    if not series:
        return None
    img, d = _canvas(width, height)
    s = SCALE
    left, right, top, bottom = 56 * s, (width - (64 if end_labels else 16)) * s, (32 if legend else 16) * s, (height - 30) * s
    everything = [p for pts, _ in series for p in pts]
    t0, t1 = min(t for t, _ in everything), max(t for t, _ in everything)
    span = max((t1 - t0).total_seconds(), 1)
    lo, hi = min(v for _, v in everything), max(v for _, v in everything)
    low_pad = 0.2 if label_low else 0.08
    ticks = _ticks(max(lo - (hi - lo) * low_pad, 0) if lo >= 0 else lo, hi + (hi - lo) * 0.08)
    lo, hi = ticks[0], ticks[-1]

    def xy(t: datetime, v: float) -> Tuple[float, float]:
        return (left + (t - t0).total_seconds() / span * (right - left),
                bottom - (v - lo) / (hi - lo) * (bottom - top))

    small = font(11)
    for v in ticks:
        y = bottom - (v - lo) / (hi - lo) * (bottom - top)
        d.line([(left, y), (right, y)], fill=GRID, width=s)
        d.text((left - 8 * s, y), f'{v:,.0f}', font=small, fill=SUBTEXT, anchor='rm')
    tick = (t0.astimezone(KST) + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    while tick <= t1:
        if hours <= 48 and tick.hour % 6 == 0:
            d.text((xy(tick, lo)[0], bottom + 8 * s), f'{tick.hour}시', font=small, fill=SUBTEXT, anchor='mt')
        elif hours > 48 and tick.hour == 0:
            d.text((xy(tick, lo)[0], bottom + 8 * s), f'{tick.month}/{tick.day}', font=small, fill=SUBTEXT, anchor='mt')
        tick += timedelta(hours=1)

    for pts, accent in series:
        line = [xy(t, v) for t, v in pts]
        curve = _smooth(line)
        rgb = _hex(accent)
        if fill:
            layer = Image.new('RGB', img.size, _mix(BG, rgb, 0.28))
            mask = Image.new('L', img.size, 0)
            ImageDraw.Draw(mask).polygon(curve + [(line[-1][0], bottom), (line[0][0], bottom)], fill=255)
            fade = Image.linear_gradient('L').resize(img.size)
            mask = Image.composite(mask, Image.new('L', img.size, 0), fade.point(lambda p: 255 - p))
            img.paste(layer, (0, 0), mask)
        d.line(curve, fill=rgb, width=3 * s, joint='curve')

        if mark_extremes:
            hi_pt = max(range(len(pts)), key=lambda i: pts[i][1])
            lo_pt = min(range(len(pts)), key=lambda i: pts[i][1] if pts[i][1] > 0 else float('inf'))
            for i, col in ((hi_pt, rgb), (lo_pt, SUBTEXT)):
                # 끝점과 값이 같으면 끝점 표시로 충분
                if pts[i][1] == pts[-1][1]:
                    continue
                x, y = line[i]
                d.ellipse([x - 5 * s, y - 5 * s, x + 5 * s, y + 5 * s], fill=col, outline=BG, width=2 * s)
            x, y = line[hi_pt]
            x = min(max(x, left + 30 * s), right - 30 * s)
            if pts[hi_pt][1] != pts[-1][1]:
                d.text((x, y - 10 * s), f'{pts[hi_pt][1]:,.0f}', font=font(12, bold=True), fill=TEXT, anchor='mb')
            if label_low and pts[lo_pt][1] != pts[hi_pt][1] and pts[lo_pt][1] != pts[-1][1]:
                x, y = line[lo_pt]
                x = min(max(x, left + 30 * s), right - 30 * s)
                # 최저점 아래는 선이 지나가지 않음. 바닥이 가까우면 옆 아래로
                if y + 26 * s <= bottom:
                    pos, anchor = (x, y + 10 * s), 'mt'
                elif x < right - 60 * s:
                    pos, anchor = (x + 8 * s, y + 1 * s), 'lt'
                else:
                    pos, anchor = (x - 8 * s, y + 1 * s), 'rt'
                d.text(pos, f'{pts[lo_pt][1]:,.0f}', font=font(12, bold=True), fill=SUBTEXT, anchor=anchor)
        x, y = line[-1]
        d.ellipse([x - 6 * s, y - 6 * s, x + 6 * s, y + 6 * s], fill=(255, 255, 255), outline=rgb, width=3 * s)
        if end_labels:
            d.text((x + 10 * s, y), f'{pts[-1][1]:,.0f}', font=font(12, bold=True), fill=rgb, anchor='lm')
    x = left + 10 * s
    for label, accent in zip(legend, colours):
        d.ellipse([x, 8 * s, x + 10 * s, 18 * s], fill=_hex(accent))
        d.text((x + 16 * s, 13 * s), label, font=font(12, bold=True), fill=TEXT, anchor='lm')
        x += (30 + len(label) * 13) * s
    return _png(img)


def forecast_chart(series: Sequence[Tuple[Sequence[Tuple[datetime, float]], int]],
                   bands: Sequence[Tuple[datetime, float, Sequence[Tuple[datetime, float, float, float]], int]],
                   *, refs: Sequence[Sequence[Tuple[datetime, float]]] = (), legend: Sequence[str] = (),
                   width: int = 640, height: int = 320) -> Optional[bytes]:
    """기록 선과 그 끝에서 시즌 종료까지 이어지는 예상 범위. bands는 (시작 시각, 시작 값, 날마다 (시각, 가운데, 낮은 값, 높은 값), 색).
    종료 예상 값은 위쪽 범례에 적어 시간축이 가로를 거의 다 씀. refs는 흐린 회색 참고 선. 기록이 한 점뿐인 선은 점만 찍음"""
    series = [([(t, v) for t, v in pts if v is not None], accent) for pts, accent in series]
    series = [(pts, accent) for pts, accent in series if pts]
    refs = [[(t, v) for t, v in pts if v is not None] for pts in refs]
    refs = [pts for pts in refs if len(pts) >= 2]
    if not series or not bands:
        return None
    s = SCALE
    img = Image.new('RGBA', (width * s, height * s), BG + (255,))
    over = Image.new('RGBA', img.size, (0, 0, 0, 0))
    d, o = ImageDraw.Draw(img), ImageDraw.Draw(over)
    # 휴대폰에서 이미지가 절반쯤으로 줄어 글자를 크게
    left, right, top, bottom = 50 * s, (width - 16) * s, 62 * s, (height - 36) * s
    t0 = min([pts[0][0] for pts, _ in series] + [pts[0][0] for pts in refs])
    t1 = max(b[2][-1][0] for b in bands)
    now = max(b[0] for b in bands)
    span = max((t1 - t0).total_seconds(), 1)
    values = ([v for pts, _ in series for _, v in pts] + [v for pts in refs for _, v in pts]
              + [x for b in bands for f in b[2] for x in f[2:]])
    lo, hi = min(values), max(values)
    ticks = _ticks(lo - (hi - lo) * 0.1, hi + (hi - lo) * 0.1, 5)
    lo, hi = ticks[0], ticks[-1]

    def xy(t: datetime, v: float) -> Tuple[float, float]:
        return (left + (t - t0).total_seconds() / span * (right - left),
                bottom - (v - lo) / (hi - lo) * (bottom - top))

    small, bold = font(13), font(13, bold=True)
    for v in ticks:
        y = xy(t0, v)[1]
        d.line([(left, y), (right, y)], fill=_mix(BG, GRID, 0.6), width=s)
        d.text((left - 8 * s, y), f'{v:,.0f}', font=small, fill=SUBTEXT, anchor='rm')

    x_now, x_end = xy(now, lo)[0], xy(t1, lo)[0]
    for x in (x_now, x_end):
        for y in range(int(top - 6 * s), int(bottom), 7 * s):
            d.line([(x, y), (x, y + 3 * s)], fill=_mix(BG, SUBTEXT, 0.55), width=s)
    end = t1.astimezone(KST)
    d.text((x_now, bottom + 10 * s), '오늘', font=bold, fill=TEXT, anchor='mt')
    d.text((x_end, bottom + 10 * s), f'{end.month}/{end.day} 종료', font=bold, fill=TEXT, anchor='rt')
    day = (t0.astimezone(KST) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    while day < t1:
        x = xy(day, lo)[0]
        if abs(x - x_now) > 48 * s and x_end - x > 90 * s:
            d.text((x, bottom + 10 * s), f'{day.month}/{day.day}', font=small, fill=SUBTEXT, anchor='mt')
        day += timedelta(days=7)

    for start_t, start_v, future, accent in bands:
        rgb = _hex(accent)
        o.polygon([xy(start_t, start_v)] + [xy(t, hi) for t, _, _, hi in future]
                  + [xy(t, lo) for t, _, lo, _ in reversed(future)], fill=rgb + (56,))
    img = Image.alpha_composite(img, over)
    d = ImageDraw.Draw(img)

    labels = []
    for start_t, start_v, future, accent in bands:
        rgb = _hex(accent)
        end_t, b_mid, b_lo, b_hi = future[-1]
        path = [xy(start_t, start_v)] + [xy(t, mid) for t, mid, _, _ in future]
        b = path[-1]
        walked = 0.0
        for p0, p1 in zip(path, path[1:]):
            length = math.dist(p0, p1)
            at = 0.0
            while at < length:
                phase = (walked + at) % (10 * s)
                step = min((5 * s - phase) if phase < 5 * s else (10 * s - phase), length - at)
                if phase < 5 * s:
                    f0, f1 = at / length, (at + step) / length
                    d.line([(p0[0] + (p1[0] - p0[0]) * f0, p0[1] + (p1[1] - p0[1]) * f0),
                            (p0[0] + (p1[0] - p0[0]) * f1, p0[1] + (p1[1] - p0[1]) * f1)], fill=rgb, width=2 * s)
                at += step
            walked += length
        labels.append((f'{round(b_mid, -1):,.0f}', f'{round(b_lo, -1):,.0f}~{round(b_hi, -1):,.0f}', rgb))
        d.ellipse([b[0] - 4 * s, b[1] - 4 * s, b[0] + 4 * s, b[1] + 4 * s], fill=rgb)
    ref_colour = _mix(BG, SUBTEXT, 0.7)
    for pts in refs:
        d.line(_smooth([xy(t, v) for t, v in pts]), fill=ref_colour, width=2 * s, joint='curve')
    for pts, accent in series:
        rgb = _hex(accent)
        if len(pts) >= 2:
            d.line(_smooth([xy(t, v) for t, v in pts]), fill=rgb, width=3 * s, joint='curve')
        x, y = xy(*pts[-1])
        d.ellipse([x - 6 * s, y - 6 * s, x + 6 * s, y + 6 * s], fill=(255, 255, 255), outline=rgb, width=3 * s)
        d.text((x, y - 11 * s), f'{pts[-1][1]:,.0f}', font=font(16, bold=True), fill=TEXT, anchor='mb',
               stroke_width=3 * s, stroke_fill=BG)

    x = left
    name_font, mid_font, range_font = font(14, bold=True), font(17, bold=True), font(13)
    for label, (mid, span, rgb) in zip(legend, labels):
        d.rounded_rectangle([x, 22 * s, x + 14 * s, 26 * s], radius=2 * s, fill=rgb)
        x += 20 * s
        for text, f, colour in ((f'{label} 종료', name_font, TEXT), (mid, mid_font, _mix(rgb, (255, 255, 255), 0.35)), (span, range_font, SUBTEXT)):
            d.text((x, 24 * s), text, font=f, fill=colour, anchor='lm')
            x += d.textlength(text, font=f) + 8 * s
        x += 16 * s
    if refs:
        d.rounded_rectangle([x, 15 * s, x + 14 * s, 17 * s], radius=1 * s, fill=ref_colour)
        d.text((x + 20 * s, 16 * s), '순위표 컷', font=font(12), fill=SUBTEXT, anchor='lm')
    return _png(img.convert('RGB'))


def heatmap(grid: Sequence[Sequence[float]], row_labels: Sequence[str], accent: int,
            right_labels: Optional[Sequence[str]] = None, width: int = 720) -> bytes:
    """행 x 24시간 히트맵. 칸 색이 진할수록 큰 값"""
    rows, cols = len(grid), len(grid[0])
    cell, gap = 22, 4
    left, top, right = 64, 6, 96 if right_labels else 12
    height = top + rows * (cell + gap) + 24
    img, d = _canvas(width, height)
    s = SCALE
    cell_w = (width - left - right) / cols
    peak = max((max(r) for r in grid), default=0) or 1
    rgb = _hex(accent)
    empty = _mix(BG, (255, 255, 255), 0.05)
    small, bold = font(12), font(12, bold=True)
    for r in range(rows):
        y = (top + r * (cell + gap)) * s
        mid = y + cell * s / 2
        d.text((8 * s, mid), row_labels[r], font=small, fill=SUBTEXT, anchor='lm')
        for c in range(cols):
            x = (left + c * cell_w) * s
            v = grid[r][c]
            col = _mix(_mix(BG, rgb, 0.3), rgb, (v / peak) ** 0.6) if v > 0 else empty
            d.rounded_rectangle([x, y, x + (cell_w - gap) * s, y + cell * s], radius=4 * s, fill=col)
        if right_labels:
            d.text(((width - 8) * s, mid), right_labels[r], font=bold,
                   fill=TEXT if right_labels[r] != '-' else SUBTEXT, anchor='rm')
    for c in range(0, cols + 1, 6):
        x = (left + c * cell_w - (gap / 2 if c else 0)) * s
        d.text((x, (top + rows * (cell + gap) + 4) * s), f'{c}시', font=small, fill=SUBTEXT,
               anchor='ma' if c else 'la')
    return _png(img)


PLACE_COLOURS = [(1, (240, 178, 50)), (3, (79, 194, 180)), (6, (138, 145, 153)), (99, (229, 72, 77))]


def place_colour(place: int) -> Tuple[int, int, int]:
    return next(col for limit, col in PLACE_COLOURS if place <= limit)


def rp_chart(start_rp: int, games: Sequence[Tuple[int, int]], accent: int,
             width: int = 720, height: int = 210) -> Optional[bytes]:
    """최근 게임 RP 흐름. games는 오래된 순 (게임 후 RP, 순위), 아래 줄에 순위 칩"""
    if not games:
        return None
    img, d = _canvas(width, height)
    s = SCALE
    values = [start_rp] + [rp for rp, _ in games]
    pad = max((max(values) - min(values)) * 0.18, 20)
    ticks = _ticks(min(values) - pad, max(values) + pad, 4)
    lo, hi = ticks[0], ticks[-1]
    left, right, top, bottom = 56, width - 64, 14, height - 52
    n = len(values)

    def xy(i: int, v: float) -> Tuple[float, float]:
        return ((left + i / (n - 1) * (right - left)) * s,
                (bottom - (v - lo) / (hi - lo) * (bottom - top)) * s)

    small = font(11)
    for v in ticks:
        _, y = xy(0, v)
        d.line([(left * s, y), (right * s, y)], fill=GRID, width=s)
        d.text(((left - 8) * s, y), f'{v:,.0f}', font=small, fill=SUBTEXT, anchor='rm')

    rgb = _hex(accent)
    line = [xy(i, v) for i, v in enumerate(values)]
    d.line(_smooth(line), fill=rgb, width=3 * s, joint='curve')
    chip = font(11, bold=True)
    radius = min(11, (right - left) / n / 2 - 1)
    for i, (_, place) in enumerate(games, start=1):
        x, y = line[i]
        col = place_colour(place)
        d.ellipse([x - 5 * s, y - 5 * s, x + 5 * s, y + 5 * s], fill=col, outline=BG, width=2 * s)
        cy = (height - 22) * s
        d.rounded_rectangle([x - radius * s, cy - radius * s, x + radius * s, cy + radius * s], radius=4 * s, fill=col)
        d.text((x, cy), str(place), font=chip, fill=BG, anchor='mm')
    x, y = line[0]
    d.ellipse([x - 4 * s, y - 4 * s, x + 4 * s, y + 4 * s], fill=SUBTEXT)
    x, y = line[-1]
    d.text((x + 10 * s, y), f'{values[-1]:,}', font=font(12, bold=True), fill=TEXT, anchor='lm')
    top_i = max(range(n), key=lambda i: values[i])
    low_i = min(range(n), key=lambda i: values[i])
    label = font(11, bold=True)
    for i, above in ((top_i, True), (low_i, False)):
        if values[i] == values[-1] or values[top_i] == values[low_i]:
            continue
        x, y = line[i]
        x = min(max(x, (left + 20) * s), (right - 20) * s)
        d.text((x, y - 9 * s if above else y + 9 * s), f'{values[i]:,}', font=label,
               fill=TEXT if above else SUBTEXT, anchor='mb' if above else 'mt')
    return _png(img)


def season_timeline(start: datetime, end: datetime, now: datetime, marks: Sequence[Tuple[datetime, str]],
                    accent: int, guesses: Sequence[Tuple[datetime, str]] = (),
                    width: int = 720, height: int = 126) -> bytes:
    """시즌 기간 막대. 지난 구간 채움과 지난 일수, 남은 일수, 패치 적용일 눈금, 예상 패치일은 회색, 오늘 표시"""
    img, d = _canvas(width, height)
    s = SCALE
    left, right, cy, bar = 28, width - 28, 66, 12
    span = max((end - start).total_seconds(), 1)

    def x_of(t: datetime) -> float:
        return (left + min(max((t - start).total_seconds() / span, 0), 1) * (right - left)) * s

    rgb = _hex(accent)
    d.rounded_rectangle([left * s, (cy - bar) * s, right * s, (cy + bar) * s], radius=bar * s, fill=GRID)
    today = x_of(now)
    if today > left * s:
        d.rounded_rectangle([left * s, (cy - bar) * s, today, (cy + bar) * s], radius=bar * s, fill=rgb)

    small, bold = font(11), font(12, bold=True)
    running = start <= now < end
    passed, left_days = (now.date() - start.date()).days, (end.date() - now.date()).days
    if not running:
        text = f'시작까지 {(start.date() - now.date()).days}일' if now < start else '시즌 종료'
        d.text((((left + right) / 2) * s, cy * s), text, font=bold, fill=BG if now >= end else TEXT, anchor='mm')
    else:
        # 좁은 쪽 폭을 넘는 표기는 넓은 쪽에 합침
        segments = [[f'{passed}일 지남' if passed else '오늘 시작', left * s, today - 16 * s, BG], [f'{left_days}일 남음' if left_days else '오늘 종료', today + 16 * s, right * s, TEXT]]
        fits = [x1 - x0 > d.textlength(t, font=bold) + 12 * s for t, x0, x1, _ in segments]
        if not all(fits) and any(fits):
            wide = fits.index(True)
            segments[wide][0] = ' | '.join(seg[0] for seg in segments)
        for (text, x0, x1, col), ok in zip(segments, fits):
            if ok:
                d.text(((x0 + x1) / 2, cy * s), text, font=bold, fill=col, anchor='mm')
    for when, label in marks:
        x = x_of(when)
        past = when <= now
        d.line([(x, (cy - bar - 12) * s), (x, (cy - bar - 2) * s)], fill=TEXT if past else rgb, width=2 * s)
        d.text((x, (cy - bar - 15) * s), label, font=bold if not past else small,
               fill=TEXT if past else rgb, anchor='mb')
    x = right * s
    d.line([(x, (cy - bar - 12) * s), (x, (cy - bar - 2) * s)], fill=TEXT, width=2 * s)
    d.text((x, (cy - bar - 15) * s), '종료', font=small, fill=TEXT, anchor='mb')
    for when, label in guesses:
        x = x_of(when)
        if x > (right - 36) * s:
            continue
        for y in range(cy - bar - 12, cy - bar - 2, 4):
            d.line([(x, y * s), (x, (y + 2) * s)], fill=SUBTEXT, width=2 * s)
        d.text((x, (cy - bar - 15) * s), label, font=small, fill=SUBTEXT, anchor='mb')

    y = (cy + bar + 10) * s
    ampm = lambda t: f"{'오전' if t.hour < 12 else '오후'} {t.hour % 12 or 12}시"
    start_text = f'{start.month}/{start.day} {ampm(start)} 시작'
    end_text = f'{end.month}/{end.day} {ampm(end)} 종료'
    d.text((left * s, y), start_text, font=small, fill=SUBTEXT, anchor='lt')
    d.text((right * s, y), end_text, font=small, fill=SUBTEXT, anchor='rt')
    if running:
        d.ellipse([today - 13 * s, (cy - 13) * s, today + 13 * s, (cy + 13) * s], fill=(255, 255, 255), outline=BG, width=3 * s)
        label = f'오늘 {now.month}/{now.day}'
        half = d.textlength(label, font=bold) / 2
        lo = left * s + d.textlength(start_text, font=small) + 10 * s + half
        hi = right * s - d.textlength(end_text, font=small) - 10 * s - half
        d.text((min(max(today, lo), hi), y), label, font=bold, fill=TEXT, anchor='mt')
    return _png(img)


def rp_histogram(values: Sequence[int], cuts: Sequence[Tuple[int, str, int]], step: int = 50,
                 width: int = 640, height: int = 260) -> Optional[bytes]:
    """상위권 RP 분포 막대. cuts는 (컷 RP, 이름, 색), 각 유저를 자기 구간 색으로 쌓음.
    상위 20명 위쪽 꼬리는 마지막 막대에 합쳐 컷 주변을 넓게 보임"""
    if not values:
        return None
    img, d = _canvas(width, height)
    s = SCALE
    left, right, top, bottom = 48, width - 16, 40, height - 34
    lo = min(values) // step * step
    cap = sorted(values, reverse=True)[min(19, len(values) - 1)]
    hi = lo + ((cap - lo) // step + 1) * step
    ordered = sorted(cuts, key=lambda c: -c[0])
    other = _mix(BG, (255, 255, 255), 0.25)
    bins: List[Dict[Tuple[int, int, int], int]] = [dict() for _ in range((hi - lo) // step)]
    for v in values:
        col = next((_hex(c) for rp, _, c in ordered if v >= rp), other)
        cell = bins[min((v - lo) // step, len(bins) - 1)]
        cell[col] = cell.get(col, 0) + 1
    peak = max((sum(b.values()) for b in bins), default=0) or 1
    slot = (right - left) / len(bins)

    def x_of(rp: float) -> float:
        return (left + (rp - lo) / (hi - lo) * (right - left)) * s

    small, bold = font(13), font(15, bold=True)
    for count in _ticks(0, peak, 3):
        if count <= peak:
            y = (bottom - count / peak * (bottom - top)) * s
            d.line([(left * s, y), (right * s, y)], fill=GRID, width=s)
            d.text(((left - 6) * s, y), f'{count:,.0f}', font=small, fill=SUBTEXT, anchor='rm')
    rank_of = {_hex(c): i for i, (_, _, c) in enumerate(sorted(cuts, key=lambda c: c[0]))}
    for i, cell in enumerate(bins):
        base = bottom
        x0 = (left + i * slot) * s + s
        for col, count in sorted(cell.items(), key=lambda kv: rank_of.get(kv[0], -1)):
            h = count / peak * (bottom - top)
            d.rectangle([x0, (base - h) * s, x0 + (slot - 2) * s, base * s], fill=col)
            base -= h
    for rp, name, c in cuts:
        # 컷이 분포의 최저값이면 선이 세로축에 겹쳐 색으로만 구분
        if rp <= lo:
            continue
        x = x_of(rp)
        for y in range(top - 6, bottom, 6):
            d.line([(x, y * s), (x, (y + 3) * s)], fill=_hex(c), width=2 * s)
        d.text((x + 6 * s, (top - 12) * s), f'{name} {rp:,}', font=bold, fill=_hex(c), anchor='lm')
    clipped = max(values) >= hi
    if clipped:
        d.text((right * s, (bottom + 8) * s), f'{hi - step:,}+', font=small, fill=SUBTEXT, anchor='rt')
    for tick in _ticks(lo, hi, 4):
        if lo < tick <= hi:
            x = x_of(tick)
            if clipped and x > (right - 70) * s:
                continue
            anchor = 'rt' if x > (right - 24) * s else 'mt'
            d.text((x, (bottom + 8) * s), f'{tick:,.0f}', font=small, fill=SUBTEXT, anchor=anchor)
    return _png(img)
