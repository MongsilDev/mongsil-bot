import asyncio
from datetime import datetime
from urllib.parse import quote

import discord
from discord import ui
from discord.ext import commands
from discord import app_commands
from typing import Any, Callable, Dict, List, Optional, Tuple
from client import ERClient

from commands.rating import board_cuts
from commands.season import get_ranked_season, previous_ranked_season
from utils.config import config
from utils.layouts import send_card, CooldownLayoutView
from commands import account
from utils import accounts, app_emojis, cards, visual
from utils.errors import handle_errors, NoRankedStatsError, NotFoundError, APIError
from utils.logging_config import get_logger
from utils.character_names import get_character_name
from utils.rank_helpers import RANKING_SERVER, fetch_user_rank, fetch_user_stats_solo, rank_server, server_place, tier_and_place
from utils.tier_system import TierSystem

logger = get_logger('랭크')


RECENT_GAMES = 20
CARD_GAMES = 10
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


async def fetch_recent_ranked(client: ERClient, user_id: str, season_id: int) -> List[Dict[str, Any]]:
    """이번 시즌 최근 랭크 게임, 최신순. 실패하면 빈 목록"""
    games: List[Dict[str, Any]] = []
    url = f"{config.api_url}/user/games/uid/{user_id}"
    try:
        for _ in range(2):
            data = await client.api_client.get(url, ttl=300)
            if not data:
                break
            for game in data.get('userGames', []):
                if game.get('matchingMode') == 3 and game.get('seasonId') == season_id and game.get('mmrAfter'):
                    games.append(game)
            if len(games) >= RECENT_GAMES or not data.get('next'):
                break
            url = f"{config.api_url}/user/games/uid/{user_id}?next={data['next']}"
    except Exception as e:
        logger.warning(f"최근 게임 조회 실패, 흐름 없이 표시: {e}")
    return games[:RECENT_GAMES]


def flow(recent: List[Dict[str, Any]]) -> Tuple[List[int], int, int]:
    """최신순 게임 목록에서 오래된 순 순위, 시작 RP, RP 합계"""
    first = recent[-1]
    start_rp = int(first.get('mmrBefore') or first['mmrAfter'])
    return [int(g.get('gameRank', 0)) for g in reversed(recent)], start_rp, int(recent[0]['mmrAfter']) - start_rp


def season_line(stats: Dict[str, Any]) -> str:
    games = int(stats.get('totalGames', 0))
    win_rate = int(stats.get('totalWins', 0)) / games * 100 if games else 0.0
    # 탑1은 솔로 승률과 같은 지표
    return (
        f"**{games:,}**게임 | 승률 **{win_rate:.0f}%** | "
        f"평균 **{float(stats.get('averageRank', 0.0)):.1f}**등 | "
        f"킬 **{float(stats.get('averageKills', 0.0)):.1f}** | "
        f"어시 **{float(stats.get('averageAssistants', 0.0)):.1f}**"
    )


def most_played(stats: Dict[str, Any]) -> List[Tuple[int, int, float]]:
    """많이 한 실험체 3개의 코드, 게임 수, 승률"""
    top = sorted(stats.get('characterStats') or [], key=lambda c: c.get('totalGames', 0), reverse=True)[:3]
    return [(c.get('characterCode', 0), c['totalGames'], c.get('wins', 0) / c['totalGames'] * 100)
            for c in top if c.get('totalGames')]


async def create_rank_card(
    nickname: str,
    stats: Dict[str, Any],
    user_rank: Optional[Dict[str, Any]],
    season_name: str,
    cuts: Tuple[Optional[int], Optional[int]] = (None, None),
    recent: Optional[List[Dict[str, Any]]] = None,
    client: Optional[ERClient] = None,
) -> Optional[ui.LayoutView]:
    """랭크 이미지 카드. 그리지 못하면 None"""
    mmr = int(stats.get('mmr', 0))
    actual_nickname = stats.get('nickname') or (user_rank or {}).get('nickname') or nickname
    tier, place = tier_and_place(stats, user_rank)
    goal = next_goal(tier, mmr, cuts)
    line, ratio = (f"{goal[0]}까지 {goal[1]:,} RP", goal[2]) if goal else (place, None)
    places, _, gain = flow(recent[:CARD_GAMES]) if recent else ([], 0, 0)
    icon = TierSystem.get_tier_icon(tier)
    most = most_played(stats)
    image = await cards.render(cards.rank_card, actual_nickname, tier, icon, mmr, line, ratio, places, gain,
                               await cards.character_art(most[0][0]) if most else None)
    if not image:
        return None

    view = RankView(client, actual_nickname) if client else ui.LayoutView()
    if isinstance(view, RankView):
        view.record = lambda: create_record_layout(actual_nickname, stats, season_name, place, icon)
    alt = [actual_nickname, tier, f"{mmr:,} RP", line] + ([f"최근 {len(places)}게임 {gain:+,} RP"] if places else [])
    view.add_item(ui.MediaGallery(discord.MediaGalleryItem(
        visual.attach(view, 'rank.webp', image), description=", ".join(filter(None, alt)))))
    view.add_item(link_row(view, actual_nickname))
    return view


def create_record_layout(nickname: str, stats: Dict[str, Any], season_name: str, place: str, icon: str) -> ui.LayoutView:
    """「시즌 기록」 버튼으로 보여 주는 이번 시즌 통계와 많이 한 실험체"""
    items = [ui.TextDisplay(f"### {nickname}\n-# {season_name}" + (f" | {place}" if place else "")),
             ui.TextDisplay(season_line(stats))]
    most = [f"{app_emojis.character(code)} **{get_character_name(code)}** {games}게임 | 승률 **{win_rate:.0f}%**".strip()
            for code, games, win_rate in most_played(stats)]
    if most:
        items += [ui.Separator(), ui.TextDisplay("\n".join(most))]
    view = ui.LayoutView()
    view.add_item(ui.Container(*items, accent_colour=visual.tier_colour(icon)))
    return view


def create_rank_layout(
    nickname: str,
    stats: Dict[str, Any],
    user_rank: Optional[Dict[str, Any]],
    season_name: str,
    cuts: Tuple[Optional[int], Optional[int]] = (None, None),
    recent: Optional[List[Dict[str, Any]]] = None,
    client: Optional[ERClient] = None,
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

    container_items += [ui.Separator(), ui.TextDisplay(season_line(stats))]

    if recent:
        places, start_rp, gain = flow(recent)
        chart = visual.rp_chart(
            start_rp,
            [(int(g['mmrAfter']), p) for g, p in zip(reversed(recent), places)],
            visual.TIER_COLOURS.get(icon, visual.TIER_COLOURS['0']),
        )
        container_items.append(ui.TextDisplay(
            f"-# 최근 {len(recent)}게임 | 평균 {sum(places) / len(places):.1f}등 | RP {gain:+,}"
        ))
        if chart:
            url = visual.attach(view, 'rank.png', chart)
            container_items.append(ui.MediaGallery(discord.MediaGalleryItem(url)))

    most = [f"{app_emojis.character(code) or f'**{get_character_name(code)}**'} {games}게임 승률 {win_rate:.0f}%"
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
        if view.record:
            row.add_item(view.record_button)
        row.add_item(view.playtime_button)
    row.add_item(ui.Button(style=discord.ButtonStyle.link, label="Labs 전적",
                           url=f"{config.labs_url}/er/search?n={quote(nickname)}"))
    row.add_item(ui.Button(style=discord.ButtonStyle.link, label="DAK.GG",
                           url=f"https://dak.gg/er/players/{quote(nickname)}"))
    return row


class RankView(CooldownLayoutView):
    """시즌 기록과 플탐 버튼이 있는 랭크 카드"""

    def __init__(self, client: ERClient, nickname: str):
        super().__init__(timeout=config.view_timeout_interactive)
        self.client = client
        self.nickname = nickname
        self.uid: Optional[str] = None
        self.record: Optional[Callable[[], ui.LayoutView]] = None
        self.record_button = ui.Button(style=discord.ButtonStyle.secondary, label="시즌 기록")
        self.record_button.callback = self.show_record
        self.playtime_button = ui.Button(style=discord.ButtonStyle.secondary, label="플탐")
        self.playtime_button.callback = self.show_playtime

    async def show_record(self, interaction: discord.Interaction):
        await interaction.response.send_message(view=self.record(), ephemeral=True)

    @handle_errors(user_message="플레이 타임 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def show_playtime(self, interaction: discord.Interaction):
        from commands.playtime import build_playtime_view, check_button_lookup
        check_button_lookup(interaction)
        view, message = await send_card(interaction, "플레이 타임 조회 중",
                                        lambda: build_playtime_view(self.client, self.nickname, self.uid))
        if view is not None:
            view.message = message


async def build_rank_view(client: ERClient, nickname: str, buttons: bool = True,
                          user_id: Optional[str] = None) -> ui.LayoutView:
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
        stats, user_rank, recent = await asyncio.gather(
            fetch_user_stats_solo(client, user_id, season_id),
            fetch_user_rank(client, user_id, season_id),
            fetch_recent_ranked(client, user_id, season_id),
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
        cuts = board_cuts(season_id)

    card = (nickname, stats, user_rank, season_name, cuts, recent, client if buttons else None)
    view = await create_rank_card(*card) or create_rank_layout(*card)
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
    user_id = await client.get_user_nickname(nickname)
    if not user_id:
        return None
    try:
        stats, user_rank, games = await asyncio.gather(
            fetch_user_stats_solo(client, user_id, season_id, ttl=60),
            fetch_user_rank(client, user_id, season_id, ttl=60),
            _recent_games(client, user_id),
        )
    except NotFoundError:
        # 이번 시즌 랭크 게임이 없는 유저
        stats, user_rank, games = {'nickname': nickname, 'mmr': 0}, None, None
    tier, place = tier_and_place(stats, user_rank)
    last = None
    recent = []
    for g in (games or {}).get('userGames') or []:
        if g.get('matchingMode') == 3 and g.get('seasonId') == season_id and g.get('mmrAfter'):
            if last is None:
                at = datetime.fromisoformat(g['startDtm']).timestamp() if g.get('startDtm') else None
                last = {'gain': int(g.get('mmrGain') or 0), 'at': at}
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
        # 첨부가 붙은 첫 응답 전송이 느려 로딩 카드를 먼저 보냄(장부 518)
        view, message = await send_card(interaction, "랭크 조회 중",
                                        lambda: account.with_account(self.client, owner, nickname, uid,
                                                                     lambda u: build_rank_view(self.client, nickname, user_id=u)),
                                        fast_reply=0)
        if view is None:
            return
        view.message = message
        if owner and getattr(view, 'nickname', None):
            accounts.rename(owner, view.nickname)

async def setup(client: ERClient):
    """명령어를 등록합니다."""
    await client.add_cog(Rank(client))
