"""
시즌 결산 카드. 티어와 게임 수는 게임 API, 플레이 시간과 무기별 게임 수는 Labs 기록
"""
import asyncio
import os
from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import commands

from client import ERClient
from commands import account
from commands.rank import most_played
from commands.season import KST, get_ranked_season, season_period
from utils import cards, labs_tier, visual
from utils.api_client import api_client, labs_response
from utils.app_emojis import CHARACTER_KEYS
from utils.character_names import get_character_name
from utils.config import config, labs_link
from utils.errors import APIError, NoRankedStatsError, NotFoundError, handle_errors
from utils.logging_config import get_logger
from utils.rank_helpers import fetch_user_rank, fetch_user_stats_solo, tier_and_place
from utils.tier_system import TierSystem

logger = get_logger('시즌 결산')

LABS_TIMEOUT = 6
# 다른 서버 게임이 절반을 넘거나, 이 비율과 이 게임 수를 모두 넘으면 공식 기록만 표시. Labs는 매시 집계라 방금 끝난 게임이 빠질 수 있음
OTHER_SHARE, LATE_GAMES = .1, 5
FAILED = "시즌 결산을 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."


class Played(NamedTuple):
    code: int
    name: str
    games: int
    win: float


async def labs_recap(nickname: str) -> Optional[Dict[str, Any]]:
    """Labs의 아시아1 랭크 기록. 기록이 없거나 답하지 않으면 None"""
    token = os.getenv('LABS_BOT_TOKEN')
    if not token:
        return None
    try:
        session = await api_client.get_session()
        async with labs_response(lambda t: session.get(f"{config.labs_api_url}/api/bot/recap", params={'n': nickname},
                                                       headers={'x-bot-token': token}, timeout=t), LABS_TIMEOUT) as r:
            if r.status == 200:
                return (await r.json()).get('recap')
            if r.status != 404:
                logger.warning(f"Labs 시즌 결산 응답 {r.status}")
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        logger.warning(f"Labs 시즌 결산 조회 실패: {type(e).__name__}")
    return None


def layout_text(head: str, nickname: str, tier: str, mmr: int, stats, most: List[Played]) -> str:
    lines = [f"### {discord.utils.escape_markdown(nickname)}", f"-# {head}", f"{tier} **{mmr:,}** RP",
             " | ".join(f"{name} **{value}**" for name, value in stats)]
    return "\n".join(lines + [f"{p.name} {p.games:,}게임 승률 {visual.fixed(p.win)}%" for p in most])


def combo(c: Dict[str, Any]) -> Played:
    code = next((code for code, key in CHARACTER_KEYS.items() if key == c['key']), 0)
    return Played(code, labs_tier.title_of(code, c['weaponName'], c['name']), c['n'], c['win'])


async def build_recap(client: ERClient, nickname: str, user_id: Optional[str] = None, ask_labs: bool = True) -> ui.LayoutView:
    season = await get_ranked_season()
    if not season:
        raise APIError("시즌 정보를 가져올 수 없습니다.", "현재 시즌 정보를 가져올 수 없습니다.\n잠시 후 다시 시도해주세요.")
    season_id, season_name = season
    start, end = await season_period(season_id)
    user_id = user_id or await client.get_user_nickname(nickname)
    if not user_id:
        raise NotFoundError(f"유저를 찾을 수 없습니다: {nickname}",
                            f"'{nickname}' 유저를 찾을 수 없습니다.\n닉네임을 다시 확인해주세요.")
    try:
        record, user_rank = await asyncio.gather(fetch_user_stats_solo(client, user_id, season_id),
                                                 fetch_user_rank(client, user_id, season_id))
    except NoRankedStatsError as e:
        raise NoRankedStatsError(e.message, f"{season_name} 랭크 기록이 없습니다.") from None

    name = record.get('nickname') or (user_rank or {}).get('nickname') or nickname
    mmr, games = int(record.get('mmr', 0)), int(record.get('totalGames', 0))
    tier, _ = tier_and_place(record, user_rank)
    icon = TierSystem.get_tier_icon(tier)
    labs, skins = await asyncio.gather(labs_recap(name), cards.player_skins(name)) if ask_labs else (None, {})
    # Labs가 아직 지난 시즌을 집계하고 있으면 쓰지 않음
    if labs and (not start or labs['from'] / 1000 < start.timestamp()):
        labs, skins = None, {}
    # Labs 기록은 아시아1 게임뿐이라 다른 서버 게임이 많으면 게임 수와 맞지 않음
    if labs and (labs['n'] * 2 < games or games - labs['n'] > max(games * OTHER_SHARE, LATE_GAMES)):
        labs = None
    head = f"{season_name} {'진행 중' if end and datetime.now(KST) < end else '결산'}"
    stats = [('게임', f'{games:,}'), ('1위', f"{int(record.get('totalWins', 0)):,}회"),
             ('평균 순위', f"{visual.fixed(float(record.get('averageRank', 0)), 1)}위")]
    if labs and labs.get('high'):
        stats.append(('최고 RP', f"{max(labs['high'], mmr):,}"))
    if labs:
        hours = labs['hours']
        stats.append(('플레이 시간', f'{round(hours):,}시간' if hours >= 1 else f'{round(hours * 60)}분'))
    most = ([combo(c) for c in labs['combos']] if labs else
            [Played(code, get_character_name(code), n, win) for code, n, win in most_played(record)])

    art, *faces = await asyncio.gather(cards.character_art(most[0].code, skins.get(most[0].code)) if most else asyncio.sleep(0),
                                       *(cards.character_face(p.code, skins.get(p.code)) for p in most))
    image = await cards.render(cards.rank_card, name, head, tier, icon, mmr, '', None, stats, art, 0, (),
                               [(p.name, f'{p.games:,}게임', f'승률 {visual.fixed(p.win)}%', face) for p, face in zip(most, faces)])
    view = ui.LayoutView(timeout=None)
    view.nickname = name
    if image:
        view.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(view, 'recap.webp', image))))
    else:
        view.add_item(ui.Container(ui.TextDisplay(layout_text(head, name, tier, mmr, stats, most)),
                                   accent_colour=visual.tier_colour(icon)))
    if labs:
        view.add_item(ui.ActionRow(ui.Button(style=discord.ButtonStyle.link, label="Labs 시즌 결산",
                                             url=labs_link(f"/er/search/season?n={quote(name)}", "recap"))))
    return view


class SeasonRecap(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(name="결산", description="랭크 시즌 결산")
    @app_commands.describe(닉네임="이터널 리턴 닉네임, 비우면 내 닉네임")
    @app_commands.checks.cooldown(3, 10)
    @handle_errors(user_message=FAILED)
    async def recap_command(self, interaction: discord.Interaction, 닉네임: Optional[str] = None):
        target = await account.resolve(self.client, interaction, 닉네임, self.show)
        if target:
            await self.show(interaction, *target)

    @handle_errors(user_message=FAILED)
    async def show(self, interaction: discord.Interaction, nickname: str, uid: Optional[str], owner: Optional[int]):
        ask_labs = cards.labs_allowed(interaction)
        await account.show_card(self.client, interaction, nickname, uid, owner, "시즌 결산 조회 중",
                                lambda u: build_recap(self.client, nickname, u, ask_labs), fast_reply=0)

    recap_command.autocomplete('닉네임')(account.suggest_nickname)


async def setup(client: ERClient):
    await client.add_cog(SeasonRecap(client))
