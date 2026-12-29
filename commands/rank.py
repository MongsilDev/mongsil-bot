import asyncio
from datetime import datetime, timedelta
from urllib.parse import quote

import discord
from discord import ui
from discord.ext import commands
from discord import app_commands
from typing import Any, Awaitable, Dict, List, Optional, Tuple
from client import ERClient

from commands.rating import current_cuts
from commands.season import KST, get_ranked_season, previous_ranked_season, season_period
from utils.config import config, labs_link
from utils.layouts import send_card, CooldownLayoutView
from commands import account
from utils import app_emojis, cards, visual
from utils.errors import handle_errors, NoRankedStatsError, NotFoundError, APIError
from utils.logging_config import get_logger
from utils.character_names import get_character_name
from utils.rank_helpers import RANKING_SERVER, fetch_user_rank, fetch_user_stats_solo, rank_server, rp_after, server_place, tier_and_place
from utils.tier_system import TierSystem

logger = get_logger('랭크')


RECENT_GAMES = 20
# 한 쪽에 모든 모드의 게임 10개. 일반 게임이 많은 유저도 랭크 20게임을 채우는 상한
RECENT_PAGES = 10
# Labs 게임 수가 공식의 절반보다 적거나, 차이가 이 비율과 이 게임 수를 모두 넘으면 Labs 값을 쓰지 않음. 방금 끝난 게임은 한쪽에만 있을 수 있음
OTHER_SHARE, LATE_GAMES = .1, 5
TIER_ICON_URL = "https://cdn.mongsil.dev/mongsilbot/tier2/{icon}.png"


def next_goal(tier: str, mmr: int, cuts: Tuple[Optional[int], Optional[int]]) -> Optional[Tuple[str, int, float]]:
    """다음 목표 이름, 남은 RP, 현재 구간 진행률. 목표가 없으면 None"""
    eternity_cut, demigod_cut = cuts
    if tier == "데미갓":
        target, label = eternity_cut, "이터니티 컷"
        floor = demigod_cut or TierSystem.RANKED_GATE
    elif tier == "미스릴":
        # 컷을 모르면 데미갓 최소 조건 RP를 목표로 씀
        target, label = (demigod_cut, "데미갓 컷") if demigod_cut else (TierSystem.RANKED_GATE, "데미갓 최소 RP")
        floor = TierSystem.TIERS["미스릴"]["base"]
    else:
        step = TierSystem.next_rp_tier(tier)
        if not step:
            return None
        label, target = step
        floor = TierSystem.TIERS[tier]["base"]
    if not target or target <= mmr:
        return None
    ratio = (mmr - floor) / (target - floor) if target > floor else 0.0
    return label, target - mmr, min(max(ratio, 0.0), 1.0)


async def fetch_recent_ranked(client: ERClient, user_id: str, season_id: int, stats: Awaitable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """이번 시즌 최근 랭크 게임, 최신순. stats는 시즌 게임 수를 확인할 통계 요청. 실패하면 빈 목록"""
    games: List[Dict[str, Any]] = []
    url = f"{config.api_url}/user/games/uid/{user_id}"
    try:
        for _ in range(RECENT_PAGES):
            data = await client.api_client.get(url, ttl=300)
            if not data:
                break
            ranked = [g for g in data.get('userGames') or [] if g.get('matchingMode') == 3]
            games += [g for g in ranked if g.get('seasonId') == season_id and g.get('mmrAfter') is not None]
            if len(games) >= RECENT_GAMES or not data.get('next') or any((g.get('seasonId') or season_id) < season_id for g in ranked):
                break
            if len(games) >= int((await stats).get('totalGames', 0)):
                break
            url = f"{config.api_url}/user/games/uid/{user_id}?next={data['next']}"
    except NoRankedStatsError:
        return []
    except Exception as e:
        logger.warning(f"최근 게임 조회 실패, 흐름 없이 표시: {e}")
    return games[:RECENT_GAMES]


def flow(recent: List[Dict[str, Any]]) -> Tuple[List[int], int, int]:
    """최신순 게임 목록에서 오래된 순 순위, 시작 RP, RP 합계"""
    first = recent[-1]
    # 시즌 첫 게임은 mmrBefore가 0
    start_rp = int(rp_after(first) if first.get('mmrBefore') is None else first['mmrBefore'])
    return [int(g.get('gameRank', 0)) for g in reversed(recent)], start_rp, rp_after(recent[0]) - start_rp


def labs_covers(counted: int, games: int) -> bool:
    """Labs가 집계한 랭크 게임 수가 공식 게임 수와 크게 다르지 않은지"""
    return counted * 2 >= games and abs(games - counted) <= max(games * OTHER_SHARE, LATE_GAMES)


def season_stats(stats: Dict[str, Any], averages: Optional[cards.Averages] = None) -> List[Tuple[str, str]]:
    games = int(stats.get('totalGames', 0))
    # 탑1은 솔로 승률과 같은 지표
    return [('게임', f'{games:,}'), ('승률', f"{visual.fixed(int(stats.get('totalWins', 0)) / games * 100 if games else 0, 1)}%"),
            ('평균 순위', f"{visual.fixed(float(stats.get('averageRank', 0)), 1)}위"),
            ('평균 TK', visual.fixed(int(stats.get('totalTeamKills', 0)) / games if games else 0, 1)),
            ('평균 킬', f"{float(stats.get('averageKills', 0)):.1f}"), ('평균 어시', f"{float(stats.get('averageAssistants', 0)):.1f}"),
            *([('평균 딜', f'{int(visual.fixed(averages.damage)):,}')] if averages else [])]


def most_played(stats: Dict[str, Any]) -> List[Tuple[int, int, float]]:
    """많이 한 실험체 3개의 코드, 게임 수, 승률"""
    top = sorted(stats.get('characterStats') or [], key=lambda c: c.get('totalGames', 0), reverse=True)[:3]
    return [(c.get('characterCode', 0), c['totalGames'], c.get('wins', 0) / c['totalGames'] * 100)
            for c in top if c.get('totalGames')]


def most_rows(most: List[Tuple[int, int, float]], averages: Optional[cards.Averages]) -> List[List[Tuple[str, str]]]:
    """실험체마다 이름 아래에 놓는 수치 줄. Labs에 없는 실험체가 하나라도 있으면 TK와 딜 줄을 모두 생략"""
    rows = [[(f'{games:,}게임', f'승률 {visual.fixed(win)}%')] for _, games, win in most]
    if averages and all(code in averages.chars for code, *_ in most):
        for row, (code, *_) in zip(rows, most):
            tk, damage = averages.chars[code]
            row.append((f'TK {visual.fixed(tk, 1)}', f'딜 {int(visual.fixed(damage)):,}'))
    return rows


async def create_rank_card(
    nickname: str,
    stats: Dict[str, Any],
    user_rank: Optional[Dict[str, Any]],
    season_name: str,
    cuts: Tuple[Optional[int], Optional[int]] = (None, None),
    recent: Optional[List[Dict[str, Any]]] = None,
    client: Optional[ERClient] = None,
    skins: Optional[Dict[int, int]] = None,
    averages: Optional[cards.Averages] = None,
) -> Optional[ui.LayoutView]:
    """랭크 이미지 카드. 그리지 못하면 None"""
    mmr = int(stats.get('mmr', 0))
    actual_nickname = stats.get('nickname') or (user_rank or {}).get('nickname') or nickname
    tier, place = tier_and_place(stats, user_rank)
    goal = next_goal(tier, mmr, cuts)
    line, ratio = (f"{goal[0]}까지 {goal[1]:,} RP", goal[2]) if goal else ('', None)
    icon = TierSystem.get_tier_icon(tier)
    most = most_played(stats)
    art, *faces = await asyncio.gather(*([cards.character_art(most[0][0], (skins or {}).get(most[0][0]))] if most else [asyncio.sleep(0)]),
                                       *(cards.character_face(code, (skins or {}).get(code)) for code, *_ in most))
    places, start_rp, _ = flow(recent) if recent else ([], 0, 0)
    image = await cards.render(
        cards.rank_card, actual_nickname, " | ".join(filter(None, [season_name, place])), tier, icon, mmr, line, ratio, season_stats(stats, averages), art,
        start_rp, [(rp_after(g), p) for g, p in zip(reversed(recent or []), places)],
        [(get_character_name(code), rows, face) for (code, *_), rows, face in zip(most, most_rows(most, averages), faces)])
    if not image:
        return None

    view = RankView(client, actual_nickname) if client else ui.LayoutView()
    view.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(view, 'rank.webp', image))))
    view.add_item(link_row(view, actual_nickname))
    return view


def create_rank_layout(
    nickname: str,
    stats: Dict[str, Any],
    user_rank: Optional[Dict[str, Any]],
    season_name: str,
    cuts: Tuple[Optional[int], Optional[int]] = (None, None),
    recent: Optional[List[Dict[str, Any]]] = None,
    client: Optional[ERClient] = None,
    averages: Optional[cards.Averages] = None,
) -> ui.LayoutView:
    """이미지 카드를 그리지 못했을 때 보내는 글 카드"""
    mmr = int(stats.get('mmr', 0))
    actual_nickname = stats.get('nickname') or (user_rank or {}).get('nickname') or nickname

    tier, place = tier_and_place(stats, user_rank)
    icon = TierSystem.get_tier_icon(tier)

    view = RankView(client, actual_nickname) if client else ui.LayoutView()
    icon_url = TIER_ICON_URL.format(icon=icon)
    header_lines = [
        f"## {actual_nickname}",
        f"{tier} **{mmr:,}** RP",
        f"-# {season_name}" + (f" | {place}" if place else ""),
    ]
    goal = next_goal(tier, mmr, cuts)
    if goal:
        label, left, ratio = goal
        header_lines.append(f"`{visual.gauge(ratio, 10)}` {label}까지 **{left:,}** RP")
    container_items = [ui.Section(ui.TextDisplay("\n".join(header_lines)), accessory=ui.Thumbnail(media=icon_url))]

    container_items += [ui.Separator(), ui.TextDisplay(" | ".join(f"{name} **{value}**" for name, value in season_stats(stats, averages)))]

    if recent:
        places, start_rp, gain = flow(recent)
        chart = visual.rp_chart(
            start_rp,
            [(rp_after(g), p) for g, p in zip(reversed(recent), places)],
            visual.TIER_COLOURS.get(icon, visual.TIER_COLOURS['0']),
        )
        container_items.append(ui.TextDisplay(
            f"-# 최근 {len(recent)}게임 | 평균 {visual.fixed(sum(places) / len(places), 1)}위 | RP {gain:+,}"
        ))
        if chart:
            url = visual.attach(view, 'rank.png', chart)
            container_items.append(ui.MediaGallery(discord.MediaGalleryItem(url)))

    most = [f"{app_emojis.character(code) or f'**{get_character_name(code)}**'} {games}게임 승률 {visual.fixed(win_rate)}%"
            for code, games, win_rate in most_played(stats)]
    if most:
        container_items.append(ui.Separator())
        container_items.append(ui.TextDisplay(" | ".join(most)))

    view.add_item(ui.Container(*container_items, accent_colour=visual.tier_colour(icon)))
    view.add_item(link_row(view, actual_nickname))
    return view


def create_previous_layout(nickname: str, stats: Dict[str, Any], user_rank: Optional[Dict[str, Any]],
                           season_name: str, client: Optional[ERClient] = None) -> ui.LayoutView:
    """지난 시즌 티어만 보여 주는 LayoutView를 생성합니다."""
    actual_nickname = stats.get('nickname') or (user_rank or {}).get('nickname') or nickname
    tier, place = tier_and_place(stats, user_rank)
    icon = TierSystem.get_tier_icon(tier)
    view = RankView(client, actual_nickname) if client else ui.LayoutView()
    lines = [
        f"## {actual_nickname}",
        f"{season_name} {tier}",
        f"**{int(stats.get('mmr', 0)):,}** RP" + (f" | {place}" if place else ""),
    ]
    view.add_item(ui.Container(
        ui.Section(ui.TextDisplay("\n".join(lines)), accessory=ui.Thumbnail(media=TIER_ICON_URL.format(icon=icon))),
        ui.TextDisplay("이번 시즌 랭크 기록이 없습니다."),
        accent_colour=visual.tier_colour(icon)))
    view.add_item(link_row(view, actual_nickname))
    return view


def link_row(view: ui.LayoutView, nickname: str) -> ui.ActionRow:
    row = ui.ActionRow()
    if isinstance(view, RankView):
        row.add_item(view.playtime_button)
    row.add_item(ui.Button(style=discord.ButtonStyle.link, label="Labs 전적",
                           url=labs_link(f"/er/search?n={quote(nickname)}", "rank")))
    row.add_item(ui.Button(style=discord.ButtonStyle.link, label="DAK.GG",
                           url=f"https://dak.gg/er/players/{quote(nickname)}"))
    return row


class RankView(CooldownLayoutView):
    """플레이 시간 버튼이 있는 랭크 카드"""

    def __init__(self, client: ERClient, nickname: str):
        super().__init__(timeout=config.view_timeout_interactive)
        self.client = client
        self.nickname = nickname
        self.uid: Optional[str] = None
        self.playtime_button = ui.Button(style=discord.ButtonStyle.secondary, label="플레이 시간")
        self.playtime_button.callback = self.show_playtime

    @handle_errors(user_message="플레이 시간 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def show_playtime(self, interaction: discord.Interaction):
        from commands.playtime import build_playtime_view, check_button_lookup
        check_button_lookup(interaction)
        await send_card(interaction, "플레이 시간 조회 중", lambda: build_playtime_view(self.client, self.nickname, self.uid))


async def build_rank_view(client: ERClient, nickname: str, buttons: bool = True,
                          user_id: Optional[str] = None, ask_labs: bool = True) -> ui.LayoutView:
    """닉네임으로 랭크 카드를 만든다. 명령과 웹 미리보기가 같이 씀"""
    season = await get_ranked_season()
    if not season:
        raise APIError("시즌 정보를 가져올 수 없습니다.", "현재 시즌 정보를 가져올 수 없습니다.\n잠시 후 다시 시도해주세요.")
    season_id, season_name = season

    user_id = user_id or await client.get_user_nickname(nickname)
    if not user_id:
        raise NotFoundError(
            f"유저를 찾을 수 없습니다: {nickname}",
            f"'{nickname}' 유저를 찾을 수 없습니다.\n닉네임을 다시 확인해주세요."
        )

    try:
        loading = asyncio.ensure_future(fetch_user_stats_solo(client, user_id, season_id))
        stats, user_rank, recent, (skins, averages) = await asyncio.gather(
            loading,
            fetch_user_rank(client, user_id, season_id),
            fetch_recent_ranked(client, user_id, season_id, loading),
            cards.player_record(nickname) if ask_labs else asyncio.sleep(0, ({}, None)),
        )
    except NoRankedStatsError:
        view = await build_previous_view(client, nickname, user_id, season_id, buttons)
        if not view:
            raise
        return view

    # 순위 컷은 아시아1 목록만 있어 다른 서버 유저는 컷 목표를 생략
    cuts = (None, None)
    if (rank_server(user_rank) == RANKING_SERVER
            and int(stats.get('mmr', 0)) >= TierSystem.TIERS["미스릴"]["base"]):
        cuts = current_cuts(season_id)

    if averages and not labs_covers(averages.games, int(stats.get('totalGames', 0))):
        averages = None
    if averages:
        # 시즌 첫날에는 Labs가 아직 지난 시즌을 집계하고 있을 수 있음
        start, _ = await season_period(season_id)
        if start and datetime.now(KST) - start < timedelta(days=1):
            averages = None
    card = (nickname, stats, user_rank, season_name, cuts, recent, client if buttons else None)
    view = await create_rank_card(*card, skins, averages) or create_rank_layout(*card, averages)
    if isinstance(view, RankView):
        view.uid = user_id
    return view


async def build_previous_view(client: ERClient, nickname: str, user_id: str, season_id: int,
                              buttons: bool) -> Optional[ui.LayoutView]:
    """이번 시즌 기록이 없는 유저의 지난 정규 시즌 카드. 지난 시즌도 기록이 없거나 조회에 실패하면 None"""
    season = await previous_ranked_season(season_id)
    if not season:
        return None
    previous_id, season_name = season
    try:
        stats = await fetch_user_stats_solo(client, user_id, previous_id)
    except (APIError, NotFoundError) as e:
        logger.warning(f"지난 시즌 통계 없이 안내: {e.message}")
        return None
    # 이터니티와 데미갓만 서버 순위로 갈려 그 RP에서만 순위를 받음
    user_rank = None
    if int(stats.get('mmr', 0)) >= TierSystem.RANKED_GATE:
        user_rank = await fetch_user_rank(client, user_id, previous_id)
    view = create_previous_layout(nickname, stats, user_rank, season_name, client if buttons else None)
    if isinstance(view, RankView):
        view.uid = user_id
    return view


async def _recent_games(client: ERClient, user_id: str) -> Optional[Dict[str, Any]]:
    """최근 증감만 빠지고 티어는 보이도록 실패를 삼킴"""
    try:
        return await client.api_client.get(f"{config.api_url}/user/games/uid/{user_id}", ttl=60)
    except APIError as e:
        logger.warning(f"티어 오버레이 최근 게임 조회 실패: {e}")
        return None


async def tier_snapshot(client: ERClient, nickname: str) -> Optional[Dict[str, Any]]:
    """labs 티어 오버레이용 값. 없는 닉네임은 None, 조회 실패는 예외. 방송 중 갱신이라 공식 API 캐시는 60초"""
    season = await get_ranked_season()
    if not season:
        raise APIError("시즌 정보를 가져올 수 없습니다.", "현재 시즌 정보를 가져올 수 없습니다.")
    season_id, _ = season

    async def load(uid: Optional[str]):
        uid = uid or await client.get_user_nickname(nickname)
        return uid and await asyncio.gather(
            fetch_user_stats_solo(client, uid, season_id, ttl=60),
            fetch_user_rank(client, uid, season_id, ttl=60),
            _recent_games(client, uid),
        )

    try:
        found = await account.with_account(client, None, nickname, None, load)
        if not found:
            return None
        stats, user_rank, games = found
    except NotFoundError:
        # 이번 시즌 랭크 게임이 없는 유저
        stats, user_rank, games = {'nickname': nickname, 'mmr': 0}, None, None
    tier, place = tier_and_place(stats, user_rank)
    last = None
    recent = []
    for g in (games or {}).get('userGames') or []:
        if g.get('matchingMode') == 3 and g.get('seasonId') == season_id and g.get('mmrAfter') is not None:
            if last is None:
                at = datetime.fromisoformat(g['startDtm']).timestamp() if g.get('startDtm') else None
                last = {'gain': rp_after(g) - int(g['mmrBefore']) if g.get('mmrBefore') is not None else int(g.get('mmrGain') or 0), 'at': at}
            if g.get('gameRank'):
                recent.append(int(g['gameRank']))
    return {
        'nickname': stats.get('nickname') or nickname,
        'tier': tier,
        'mmr': int(stats.get('mmr', 0)),
        'place': place,
        'serverRank': server_place(user_rank, season_id) or None,
        'serverCode': rank_server(user_rank),
        'last': last,
        'recent': recent[:10],
    }


class Rank(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(name="랭크", description="시즌 랭크 전적")
    @app_commands.describe(닉네임="이터널 리턴 닉네임, 비우면 내 닉네임")
    # 한 사람이 bser 호출을 몰아 쓰지 못하게 함
    @app_commands.checks.cooldown(3, 10)
    @handle_errors(user_message="랭크 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def rank_command(self, interaction: discord.Interaction,
                           닉네임: Optional[str] = None):
        """유저의 랭크 정보를 조회합니다."""
        target = await account.resolve(self.client, interaction, 닉네임, self.show)
        if target:
            await self.show(interaction, *target)

    @handle_errors(user_message="랭크 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def show(self, interaction: discord.Interaction, nickname: str, uid: Optional[str], owner: Optional[int]):
        ask_labs = cards.labs_allowed(interaction)
        # 첨부가 붙은 첫 응답 전송이 느려 로딩 카드를 먼저 보냄(장부 518)
        await account.show_card(self.client, interaction, nickname, uid, owner, "랭크 조회 중",
                                lambda u: build_rank_view(self.client, nickname, user_id=u, ask_labs=ask_labs), fast_reply=0)

    rank_command.autocomplete('닉네임')(account.suggest_nickname)


async def setup(client: ERClient):
    """명령어를 등록합니다."""
    await client.add_cog(Rank(client))
