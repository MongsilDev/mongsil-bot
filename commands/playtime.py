import math
from collections import OrderedDict
from urllib.parse import quote

import discord
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Dict, List, Optional, NamedTuple, Tuple
from client import ERClient
from discord import app_commands, ui
from discord.ext import commands
from utils.config import config
from utils.layouts import CooldownLayoutView, send_card
from utils.errors import APIError, handle_errors, NotFoundError, UID_ERRORS, ValidationError
from utils.logging_config import get_logger
from commands import account
from utils import accounts, cards, visual

logger = get_logger('플탐')

KST = ZoneInfo('Asia/Seoul')

# 조회 한 번에 bser를 최대 30쪽 부름. 명령, /랭크의 플탐 버튼, 닉네임 등록 뒤 조회에 같은 간격
LOOKUPS = (2, 30)
_button_lookups = commands.CooldownMapping.from_cooldown(*LOOKUPS, lambda interaction: interaction.user.id)


def check_button_lookup(interaction: discord.Interaction) -> None:
    wait = _button_lookups.update_rate_limit(interaction)
    if wait:
        raise ValidationError("플탐 버튼 반복", f"플레이 타임을 너무 자주 조회했습니다.\n{math.ceil(wait)}초 뒤에 다시 시도해주세요.")

class GameStats(NamedTuple):
    """게임 통계 정보를 저장하는 네임드 튜플"""
    date: datetime.date
    play_time: int
    mode: int
    nickname: str
    start: datetime


class PlayTimeStats(NamedTuple):
    """플레이 타임 통계 정보를 저장하는 네임드 튜플"""
    total_seconds: int
    daily_stats: Dict[datetime.date, int]
    games_played: int
    mode_counts: Dict[str, int]
    nickname: str
    hourly: List[List[int]]
    previous_seconds: Optional[int]
    longest: Optional[Tuple[datetime, int]]

# 요일 상수
WEEKDAYS = {
    0: '월',
    1: '화',
    2: '수',
    3: '목',
    4: '금',
    5: '토',
    6: '일'
}

MODE_NAMES = {3: '랭크', 2: '일반', 6: '코발트', 9: '론울프'}

# 게임 사이 대기가 이보다 짧으면 한 번에 이어서 한 것으로 간주
SESSION_GAP = timedelta(minutes=20)


# uid별로 다 읽은 기록. 다음 조회는 새 게임만 받고 나머지는 여기서 씀
GAMES_CACHE_SIZE = 300
_games_cache: "OrderedDict[str, Tuple[datetime.date, List[GameStats]]]" = OrderedDict()


async def get_user_games(client, user_id: str, start_date: datetime.date) -> Tuple[List[GameStats], bool]:
    """start_date 이후 게임 기록과 그 날짜까지 다 읽었는지 여부"""
    cached = _games_cache.get(user_id)
    if cached and cached[0] <= start_date and cached[1]:
        fresh, complete = await _fetch_games(client, user_id, start_date, seen=cached[1][0].start)
        if complete:
            games = fresh + [g for g in cached[1] if g.date >= start_date]
            _remember(user_id, start_date, games)
            return games, True
    games, complete = await _fetch_games(client, user_id, start_date)
    if complete:
        _remember(user_id, start_date, games)
    return games, complete


def _remember(user_id: str, start_date: datetime.date, games: List[GameStats]) -> None:
    _games_cache[user_id] = (start_date, games)
    _games_cache.move_to_end(user_id)
    while len(_games_cache) > GAMES_CACHE_SIZE:
        _games_cache.popitem(last=False)


async def _fetch_games(client, user_id: str, start_date: datetime.date,
                       seen: Optional[datetime] = None) -> Tuple[List[GameStats], bool]:
    """최신 게임부터 start_date까지, seen이 있으면 이미 받은 그 게임 직전까지"""
    games = []
    next_cursor = None
    # 페이지당 10게임
    max_requests = 30
    request_count = 0

    while request_count < max_requests:
        url = f"{config.api_url}/user/games/uid/{user_id}"
        if next_cursor:
            url += f"?next={next_cursor}"

        data = await client.api_client.get(url, ttl=300)
        if not data:
            logger.warning("게임 기록 조회 실패")
            return games, False
        if data.get('message') in UID_ERRORS:
            client.api_client.uncache(url)
            raise UID_ERRORS[data['message']](
                f"게임 기록 {data['message']}: {user_id}",
                "유저 정보를 찾을 수 없습니다.\n닉네임을 바꿨다면 새 닉네임으로 조회해주세요.")
        if data.get('code') not in (200, 404):
            raise APIError(f"게임 기록 조회 실패: {data.get('code')} {data.get('message')}",
                           "플레이 기록을 불러오지 못했습니다.\n잠시 후 다시 시도해주세요.")
        for game in data.get('userGames', data.get('games', [])):
            try:
                started = datetime.strptime(game['startDtm'], "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(KST)
            except (ValueError, KeyError):
                continue
            if started.date() < start_date or (seen and started <= seen):
                return games, True
            games.append(GameStats(
                date=started.date(),
                play_time=game.get('playTime', 0),
                mode=game.get('matchingMode', 0),
                nickname=game.get('nickname', ''),
                start=started,
            ))

        if not data.get('next'):
            return games, True
        next_cursor = data['next']
        request_count += 1
    return games, False


def _hourly(games: List[GameStats], dates: List[datetime.date]) -> List[List[int]]:
    """날짜별 24시간 칸에 플레이 초를 시간대에 맞게 나눠 담음"""
    rows = {date: [0] * 24 for date in dates}
    for game in games:
        t, left = game.start, game.play_time
        while left > 0:
            chunk = min(left, 3600 - t.minute * 60 - t.second)
            if t.date() in rows:
                rows[t.date()][t.hour] += chunk
            t += timedelta(seconds=chunk)
            left -= chunk
    return [rows[date] for date in sorted(dates)]


def _longest_session(games: List[GameStats]) -> Optional[Tuple[datetime, int]]:
    """게임 사이 대기 시간은 빼고 세션 안 플레이 시간만 합함. 일별 합계와 같은 기준"""
    best = None
    first = end = None
    played = 0
    for game in sorted(games, key=lambda g: g.start):
        if first is None or game.start - end > SESSION_GAP:
            first, played = game.start, 0
        end = max(end or game.start, game.start + timedelta(seconds=game.play_time))
        played += game.play_time
        if best is None or played > best[1]:
            best = (first, played)
    return best


def calculate_play_time_stats(games: List[GameStats], dates: List[datetime.date], nickname: str,
                              previous_seconds: Optional[int] = None) -> PlayTimeStats:
    """플레이 타임 통계를 계산합니다."""
    games = [g for g in games if g.date >= min(dates)]
    daily_stats = {date: 0 for date in dates}
    mode_counts = {name: 0 for name in MODE_NAMES.values()}
    mode_counts['기타'] = 0

    for game in games:
        if game.date in daily_stats:
            daily_stats[game.date] += game.play_time
        mode_counts[MODE_NAMES.get(game.mode, '기타')] += 1

    return PlayTimeStats(
        total_seconds=sum(daily_stats.values()),
        daily_stats=daily_stats,
        games_played=len(games),
        mode_counts={name: count for name, count in mode_counts.items() if count},
        nickname=(games[0].nickname if games else '') or nickname,
        hourly=_hourly(games, dates),
        previous_seconds=previous_seconds,
        longest=_longest_session(games),
    )

def format_duration(seconds: int) -> str:
    """분은 반올림. 히트맵 일별 합계와 같은 기준"""
    if seconds < 60:
        return f"{seconds}초"
    hours, minutes = divmod(round(seconds / 60), 60)
    if not hours:
        return f"{minutes}분"
    return f"{hours}시간 {minutes}분" if minutes else f"{hours}시간"


def _short(seconds: int) -> str:
    if seconds == 0:
        return '-'
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours}시간 {minutes}분" if hours else f"{minutes}분"


def _compare(stats: PlayTimeStats, strong: str = '') -> str:
    """이전 7일과 비교한 문구. 비교할 기록이 없으면 빈 문자열"""
    if stats.previous_seconds is None:
        return ''
    diff = stats.total_seconds - stats.previous_seconds
    if abs(diff) < 60:
        return "이전 7일과 같음"
    return f"이전 7일보다 {strong}{format_duration(abs(diff))}{strong} {'많음' if diff > 0 else '적음'}"


def _shown_minutes(stats: PlayTimeStats) -> int:
    """날짜별로 보여 주는 분을 더한 값이라 합계가 1분 어긋나지 않음"""
    return sum(round(v / 60) for v in stats.daily_stats.values())


def _detail(stats: PlayTimeStats) -> str:
    lines = [f"하루 평균 **{format_duration(_shown_minutes(stats) * 60 // len(stats.daily_stats))}**"]
    if stats.games_played:
        lines[0] += f" | 게임당 **{format_duration(stats.total_seconds // stats.games_played)}**"
    if stats.longest and stats.longest[1] >= 1800:
        start, length = stats.longest
        lines.append(f"최장 연속 **{format_duration(length)}** {start.month}/{start.day}")
    if len(stats.mode_counts) > 1:
        lines.append("-# " + " | ".join(f"{name} {count}게임" for name, count in stats.mode_counts.items()))
    return "\n".join(lines)


class PlaytimeView(CooldownLayoutView):
    """시간대 버튼이 있는 플탐 카드"""

    def __init__(self, stats: PlayTimeStats):
        super().__init__(timeout=config.view_timeout_interactive)
        self.stats = stats
        self.hours_button = ui.Button(style=discord.ButtonStyle.secondary, label="시간대")
        self.hours_button.callback = self.show_hours

    async def show_hours(self, interaction: discord.Interaction):
        view = await create_hours_layout(self.stats)
        await interaction.response.send_message(view=view, files=visual.files_of(view), ephemeral=True)


async def create_playtime_card(stats: PlayTimeStats) -> ui.LayoutView:
    """플레이 타임 이미지 카드. 그리지 못하면 글 카드"""
    dates = sorted(stats.daily_stats)
    days = [('오늘' if d == dates[-1] else WEEKDAYS[d.weekday()], stats.daily_stats[d], _short(stats.daily_stats[d]))
            for d in dates]
    minutes, compare = _shown_minutes(stats), _compare(stats)
    image = await cards.render(cards.playtime_card, stats.nickname, minutes, compare, days)
    if not image:
        return create_playtime_layout(stats)
    view = PlaytimeView(stats)
    alt = [stats.nickname, f"최근 7일 플레이 시간 {format_duration(minutes * 60)}", compare]
    view.add_item(ui.MediaGallery(discord.MediaGalleryItem(
        visual.attach(view, 'playtime.png', image), description=", ".join(filter(None, alt)))))
    view.add_item(ui.ActionRow(view.hours_button, *dakgg_row(stats.nickname).children))
    return view


async def create_hours_layout(stats: PlayTimeStats) -> ui.LayoutView:
    """「시간대」 버튼으로 보여 주는 날짜별 플레이 시각과 평균"""
    view = ui.LayoutView()
    items = [ui.TextDisplay(f"### {stats.nickname}\n-# 최근 7일 | {stats.games_played}게임")]
    days = [WEEKDAYS[d.weekday()] for d in sorted(stats.daily_stats)]
    image = await cards.render(cards.hours_chart, stats.hourly, days[:-1] + ['오늘'])
    if image:
        items.append(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(view, 'hours.png', image))))
    items.append(ui.TextDisplay(_detail(stats)))
    view.add_item(ui.Container(*items, accent_colour=visual.colour('playtime')))
    return view


def create_playtime_layout(stats: PlayTimeStats) -> ui.LayoutView:
    """이미지 카드를 그리지 못했을 때 보내는 글 카드"""
    view = ui.LayoutView()
    dates = sorted(stats.daily_stats)

    sub = " | ".join(filter(None, ["최근 7일", _compare(stats, '**'), f"{stats.games_played}게임"]))
    children = [ui.TextDisplay(f"### {stats.nickname}\n# {format_duration(_shown_minutes(stats) * 60)}\n-# {sub}")]

    labels = [f"{d.month}/{d.day} {WEEKDAYS[d.weekday()]}" for d in dates]
    totals = [_short(stats.daily_stats[d]) for d in dates]
    chart = visual.heatmap(stats.hourly, labels, visual.COLOURS['playtime'], totals)
    url = visual.attach(view, 'playtime.png', chart)
    children.append(ui.MediaGallery(discord.MediaGalleryItem(url)))

    children.append(ui.TextDisplay(_detail(stats)))

    view.add_item(ui.Container(*children, accent_colour=visual.colour('playtime')))
    view.add_item(dakgg_row(stats.nickname))
    return view


def dakgg_row(nickname: str) -> ui.ActionRow:
    return ui.ActionRow(
        ui.Button(style=discord.ButtonStyle.link, label="DAK.GG",
                  url=f"https://dak.gg/er/players/{quote(nickname)}")
    )


async def get_playtime_info(client: ERClient, nickname: str, user_id: Optional[str] = None) -> Optional[PlayTimeStats]:
    """플레이어의 플레이 타임 정보를 가져옵니다.

    없는 닉네임은 NotFoundError, 유저는 있는데 기록이 없으면 None.
    API 오류는 전파해 handle_errors가 안내한다.
    """
    user_id = user_id or await client.get_user_nickname(nickname)
    if not user_id:
        raise NotFoundError(
            f"유저를 찾을 수 없습니다: {nickname}",
            f"'{nickname}' 유저를 찾을 수 없습니다.\n닉네임을 다시 확인해주세요."
        )

    # 게임 날짜(startDtm)가 KST라 버킷도 KST 기준이어야 자정~오전 게임이 누락되지 않는다
    today = datetime.now(KST).date()
    dates = [(today - timedelta(days=i)) for i in range(7)]
    previous_start = today - timedelta(days=13)

    # 지난 7일 비교용으로 14일치를 읽되, 페이지 한도에 걸리면 비교는 생략
    games, complete = await get_user_games(client, user_id, previous_start)
    # 이번 7일은 오늘 지금까지라 이전 7일도 같은 시각에서 끊음
    cutoff = datetime.now(KST) - timedelta(days=7)
    previous = [g for g in games if g.date < dates[-1] and g.start < cutoff]
    if not any(g.date >= dates[-1] for g in games):
        return None

    return calculate_play_time_stats(
        games, dates, nickname, sum(g.play_time for g in previous) if complete else None)


def no_playtime_layout(nickname: str) -> ui.LayoutView:
    view = ui.LayoutView()
    view.add_item(ui.Container(
        ui.TextDisplay(f"### {nickname}\n최근 7일 플레이 기록 없음"),
        accent_colour=visual.colour('playtime'),
    ))
    view.add_item(dakgg_row(nickname))
    return view


async def build_playtime_view(client: ERClient, nickname: str, user_id: Optional[str] = None) -> ui.LayoutView:
    """명령과 /랭크의 플탐 버튼이 같이 씀"""
    stats = await get_playtime_info(client, nickname, user_id)
    view = await create_playtime_card(stats) if stats else no_playtime_layout(nickname)
    view.nickname = stats.nickname if stats else None
    return view

class Playtime(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(name="플탐", description="최근 7일 플레이 타임")
    @app_commands.describe(닉네임="이터널 리턴 닉네임, 비우면 내 닉네임")
    @app_commands.checks.cooldown(*LOOKUPS)
    @handle_errors(user_message="플레이 타임 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def playtime(self, interaction: discord.Interaction,
                       닉네임: Optional[str] = None):
        """플레이어의 최근 7일 플레이 타임을 조회합니다."""
        target = await account.resolve(self.client, interaction, 닉네임, self.show_registered)
        if target:
            await self.show(interaction, *target)

    @handle_errors(replace=False)
    async def show_registered(self, interaction: discord.Interaction, *target):
        """등록 창은 여러 개를 띄워 둘 수 있어 명령의 간격이 적용되지 않음"""
        check_button_lookup(interaction)
        await self.show(interaction, *target)

    @handle_errors(user_message="플레이 타임 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def show(self, interaction: discord.Interaction, nickname: str, uid: Optional[str], owner: Optional[int]):
        view, message = await send_card(interaction, "플레이 타임 조회 중",
                                        lambda: account.with_account(self.client, owner, nickname, uid,
                                                                     lambda u: build_playtime_view(self.client, nickname, u)))
        if view is None:
            return
        view.message = message
        if owner and view.nickname:
            accounts.rename(owner, view.nickname)

async def setup(client: ERClient):
    """명령어를 등록합니다."""
    await client.add_cog(Playtime(client))
