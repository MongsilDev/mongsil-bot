import asyncio
import time
from datetime import datetime, timezone

import discord
from discord import ui
from discord.ext import commands
from discord import app_commands
from typing import Dict, List, Optional, Sequence, Tuple
from client import ERClient
from commands.season import get_ranked_season

from utils.config import config, labs_link
from utils.layouts import send_card, CooldownLayoutView
from utils.errors import handle_errors, validate_nickname, NotFoundError, ServiceDownError
from commands import account
from utils import accounts, app_emojis, cards, labs_cut, rank_history, visual
from utils.logging_config import get_logger
from utils.rank_helpers import RANKING_SERVER, SERVER_NAMES, fetch_user_rank, fetch_user_stats_solo, rank_server, server_place
from utils.tier_system import TierSystem

logger = get_logger('레이팅')

def board_cuts(season_id: int) -> Tuple[Optional[int], ...]:
    """labs가 정각에 받은 순위표의 300등과 1000등 RP. 시즌 초 순위권 점수가 RANKED_GATE보다 낮으면 GATE가 실제 컷"""
    tiers = (labs_cut.cut(season_id) or {}).get('tiers') or {}
    boards = (tiers.get(key, {}).get('board') for key in ('eternity', 'demigod'))
    return tuple(max(int(b), TierSystem.RANKED_GATE) if b else None for b in boards)


def _day_ago(history, index: int) -> Optional[int]:
    now = time.time()
    # 봇이 멈춰 기록이 비면 며칠 전 값과 비교하지 않게 28시간까지만
    old = [h for h in history if 20 * 3600 <= now - h[0] <= 28 * 3600 and h[index]]
    return min(old, key=lambda h: abs(now - h[0] - 86400))[index] if old else None


def tier_cuts(data: Optional[dict]) -> List[tuple]:
    """labs cut.json의 티어마다 이름, 아이콘, 순위, 기록 열, 휴면 강등 컷 결과, 표시 컷, 날마다 예상"""
    tiers = []
    for key, tier, icon, place, official in (('eternity', '이터니티', '10', 300, 1), ('demigod', '데미갓', '9', 1000, 2)):
        t = ((data or {}).get('tiers') or {}).get(key) or {}
        found = (t['cut'], t['dropped'], t.get('estimated')) if t.get('dropped') is not None else None
        future = [(datetime.fromtimestamp(f[0], timezone.utc), f[1], f[2], f[3]) for f in t.get('forecast') or []]
        tiers.append((tier, icon, t.get('place', place), official, found, t.get('cut'), future))
    return tiers


def season_end_of(data: Optional[dict]) -> Optional[datetime]:
    end = ((data or {}).get('season') or {}).get('end')
    return datetime.fromtimestamp(end, timezone.utc) if end else None


async def create_rating_layout(data: dict, season_name: str, season_id: Optional[int] = None,
                         client: Optional[ERClient] = None, top: Optional[List[Dict]] = None) -> ui.LayoutView:
    """labs cut.json으로 이터컷 카드를 만듭니다. top은 labs가 같은 회차에 받은 아시아1 상위 목록이고 있으면 RP 분포도 표시"""
    history = rank_history.cut_history(season_id) if season_id else []
    ranked = [r for r in top or [] if r.get('mmr')]
    now = datetime.now(timezone.utc)
    season_end = season_end_of(data)
    tiers = tier_cuts(data)
    view = RatingView(client, season_id) if client and season_id else ui.LayoutView()

    race = labs_cut.race(season_id)

    def race_block(icon) -> str:
        lines = [f"{app_emojis.tier(icon)} 이터니티 {TierSystem.RANKED_GATE:,} 달성 **{race['count']:,}**명".strip()]
        # 도달한 계정은 도달 시각을, 아직 못 닿은 계정은 남은 RP를 붙임
        for i, r in enumerate(race['list'][:5], 1):
            at = datetime.fromtimestamp(r['at'], rank_history.KST) if r.get('at') else None
            if at:
                tail = f" `{at.month}월 {at.day}일 {at:%H:%M}`"
            elif r['rp'] < TierSystem.RANKED_GATE:
                tail = f" `{TierSystem.RANKED_GATE - r['rp']:,} 남음`"
            else:
                tail = ""
            lines.append(f"`{i}` **{discord.utils.escape_markdown(r['nickname'])}** {r['rp']:,} RP{tail}")
        return "\n".join(lines)

    def figures(tier, icon, place, official, found, start, outlook) -> cards.Cut:
        """이름, 아이콘, 컷, 하루 증감, 종료 예상, 예상 범위"""
        if not start:
            return f"{tier} {place:,}위", icon, "", "", "", ""
        before = _day_ago(history, official + 2 if found else official)
        change = "" if not before else f"{start - before:+,}" if start != before else "0"
        final, low, high = (f"{round(max(v, TierSystem.RANKED_GATE), -1):,.0f}" for v in outlook[-1][1:]) if outlook and season_end else ("",) * 3
        return f"{tier} {place:,}위", icon, f"{'약 ' if found and found[2] else ''}{start:,}", change, final, f"{low}~{high}" if low != high else ""

    def block(name, icon, value, change, final, span) -> str:
        head = f"{app_emojis.tier(icon)} {name}".strip()
        if not value:
            return f"{head} 정보 없음"
        return f"{head} **{value}** RP" + (f" `24시간 {change}`" if change else "") + (f"\n-# 종료 예상 **{final}** {span}".rstrip() if final else "")

    sub = [season_name, SERVER_NAMES[RANKING_SERVER]]
    # 프리 시즌에는 labs가 직전 정규 시즌을 종료 시각 없이 over로 표시
    if (data.get('season') or {}).get('over') or (season_end and season_end <= now):
        sub[0] += " 종료"
    elif season_end:
        season_end = season_end.astimezone(rank_history.KST)
        days = (season_end.date() - datetime.now(rank_history.KST).date()).days
        sub[0] += f" D-{days}" if days else " D-day"
    sub.append(datetime.fromtimestamp(data.get('updatedAt', 0), rank_history.KST).strftime('%H')+':00 기준')
    cuts = [figures(*t) for t in tiers]
    if labs_cut.stale(data):
        sub[-1] += ", 갱신 지연"
    # 시즌 초 300위가 8,300을 넘기 전에는 이터니티 컷이 늘 8,300이라 그 자리에 도달 순서를 글로 보여 줌
    drawn = not race and all(c[2] for c in cuts)
    by_rank = {r['rank']: int(r['mmr']) for r in ranked}
    tops = [(f'{rank}위', f'{by_rank[rank]:,}') for rank in (1, 100, 500) if rank in by_rank]
    image = await _image(" | ".join(sub), cuts if drawn else (), history, tiers, now, ranked, tops)
    children = [] if image and drawn else [
        ui.TextDisplay("### 이터컷\n-# " + " | ".join(sub)),
        ui.TextDisplay("\n".join(race_block(t[1]) if race and t[0] == '이터니티' else block(*c) for t, c in zip(tiers, cuts))),
    ]
    if tops and not image:
        children.append(ui.TextDisplay(" | ".join(f"{rank} **{rp}**" for rank, rp in tops)))
    if children:
        view.add_item(ui.Container(*children, accent_colour=visual.colour('cut')))
    if image:
        view.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(view, 'cut.webp', image))))
    labs = ui.Button(style=discord.ButtonStyle.link, label="Labs 이터컷 예측", url=labs_link("/er/cut", "cut"))
    if isinstance(view, RatingView):
        view.add_item(ui.ActionRow(view.compare_button, labs))
    else:
        view.add_item(ui.ActionRow(labs))
    return view


async def _image(sub: str, cuts: Sequence[cards.Cut], history, tiers, now: datetime, ranked: List[Dict],
                 tops: List[Tuple[str, str]]) -> Optional[bytes]:
    """컷, 최근 2주 기록과 날마다 오전 9시 예상 범위, 상위 1,000명 RP 분포를 한 장으로. 그릴 자료가 없으면 None"""
    rows, edges = [], []
    for tier, icon, _, official, found, start, outlook in tiers:
        if start:
            edges.append((start, visual.TIER_COLOURS[icon]))
            past = [p for p in rank_history.at_nine(history, official + 2 if found else official)[-14:] if p[0] < now]
            if outlook or len(past) > 1:
                rows.append((tier, visual.TIER_COLOURS[icon], past + [(now, start)],
                             [(t, *(max(v, TierSystem.RANKED_GATE) for v in vals)) for t, *vals in outlook]))
    values = [int(r['mmr']) for r in ranked[:1000]]
    return await cards.render(cards.cut_card, sub, cuts, rows, now, values, tops, edges) if rows or values else None


class RatingView(CooldownLayoutView):
    def __init__(self, client: ERClient, season_id: int):
        super().__init__(timeout=config.view_timeout_interactive)
        self.client = client
        self.season_id = season_id
        self.compare_button = ui.Button(style=discord.ButtonStyle.secondary, label="내 RP와 비교")
        self.compare_button.callback = self.open_modal

    async def open_modal(self, interaction: discord.Interaction):
        account = accounts.get(interaction.user.id)
        if account:
            await compare(self.client, self.season_id, interaction, account[1], account[0], interaction.user.id)
        else:
            await interaction.response.send_modal(CompareModal(self.client, self.season_id))


class CompareModal(ui.Modal, title="내 RP와 비교"):
    nickname = ui.TextInput(label="닉네임", max_length=20)

    def __init__(self, client: ERClient, season_id: int):
        super().__init__()
        self.client = client
        self.season_id = season_id

    async def on_submit(self, interaction: discord.Interaction):
        await compare(self.client, self.season_id, interaction, self.nickname.value)


@handle_errors(user_message="RP를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
async def compare(client: ERClient, season_id: int, interaction: discord.Interaction,
                  name: str, user_id: Optional[str] = None, owner: Optional[int] = None):
    name = name if user_id else validate_nickname(name)
    await interaction.response.defer(ephemeral=True, thinking=True)

    async def load(uid: Optional[str]):
        uid = uid or await client.get_user_nickname(name)
        if not uid:
            raise NotFoundError(f"유저를 찾을 수 없습니다: {name}", f"'{name}' 유저를 찾을 수 없습니다.\n닉네임을 다시 확인해주세요.")
        return (uid, *await asyncio.gather(
            fetch_user_stats_solo(client, uid, season_id),
            fetch_user_rank(client, uid, season_id),
        ))

    user_id, stats, user_rank = await account.with_account(client, owner, name, user_id, load)
    data = labs_cut.cut(season_id)
    ranked = [r for r in labs_cut.top(season_id) or [] if r.get('mmr')]
    mmr = int(stats.get('mmr', 0))
    current = stats.get('nickname') or (user_rank or {}).get('nickname') or name
    mine = accounts.get(interaction.user.id)
    if mine and mine[0] == user_id:
        accounts.rename(interaction.user.id, current)
    place = server_place(user_rank, season_id)
    lines = [f"### {current}\n**{mmr:,}** RP" + (f" | {place:,}위" if place else "")]
    board = [int(r['mmr']) for r in ranked]
    other = rank_server(user_rank) not in (None, RANKING_SERVER)
    rows: List[cards.Gap] = []
    tiers = tier_cuts(data)
    for tier, icon, _, _, _, cut, outlook in tiers:
        if not cut:
            continue
        gap = cut - mmr
        text = f"{app_emojis.tier(icon)} {tier} " + (f"컷까지 **{gap:,}** RP" if gap > 0 else f"컷보다 **{-gap:,}** RP 위")
        # 순위표가 1000위까지라 그 아래 RP는 사이 인원을 셀 수 없음
        between = sum(1 for v in board if min(mmr, cut) < v < max(mmr, cut)) if board and min(mmr, cut) >= min(board) else None
        if between is not None:
            text += f", 사이에 {between:,}명"
        # 보이는 종료 예상이 10 단위라 차이도 같은 값으로 계산
        final = int(round(max(outlook[-1][1], TierSystem.RANKED_GATE), -1)) if outlook else None
        rows.append((tier, icon, int(cut), between, final))
        if final:
            text += f"\n-# 종료 예상 컷 {final:,.0f}" + (f"까지 {final - mmr:,.0f} RP" if final > mmr else f"보다 {mmr - final:,.0f} RP 위")
        lines.append(text.strip())
    if other:
        lines.append(f"-# 컷은 {SERVER_NAMES[RANKING_SERVER]} 기준")
    view = ui.LayoutView()
    # 서버를 모르는 계정에는 서버 이름을 쓰지 않음
    sub = " ".join(filter(None, (SERVER_NAMES.get(rank_server(user_rank)), f"{place:,}위" if place else "")))
    if other:
        sub = f"{sub} | 컷은 {SERVER_NAMES[RANKING_SERVER]} 기준"
    image = await cards.render(cards.compare_card, current, sub, mmr, rows) if rows else None
    if image:
        view.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(view, 'compare.webp', image))))
    else:
        view.add_item(ui.Container(ui.TextDisplay("\n".join(lines)), accent_colour=visual.colour('cut')))
    # labs 진단 칸은 0~20000만 받음
    query = f"?rp={mmr}" if 0 < mmr <= 20000 else ""
    view.add_item(ui.ActionRow(ui.Button(style=discord.ButtonStyle.link, label="Labs 이터컷 예측",
                                         url=labs_link(f"/er/cut{query}#check-h", "cut"))))
    await interaction.followup.send(view=view, files=visual.files_of(view), ephemeral=True)


class Rating(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(name="이터컷", description="이터니티와 데미갓 컷")
    @handle_errors(user_message="이터컷을 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def rating_command(self, interaction: discord.Interaction):
        """현재 시즌의 이터니티/데미갓 컷을 확인합니다."""
        async def build():
            season = await get_ranked_season()
            if not season:
                raise ServiceDownError("현재 시즌 조회 실패", "현재 시즌 정보를 가져올 수 없습니다.\n잠시 후 다시 시도해주세요.")
            season_id, season_name = season

            data = labs_cut.cut(season_id)
            if not data:
                raise ServiceDownError(f"{season_name} 이터컷 자료 없음",
                                       f"{season_name} 이터컷을 가져올 수 없습니다.\n잠시 후 다시 시도해주세요.")
            return await create_rating_layout(data, season_name, season_id, self.client, labs_cut.top(season_id))

        view, message = await send_card(interaction, "이터컷 조회 중", build)
        if view:
            view.message = message

async def setup(client: ERClient):
    """명령어를 등록합니다."""
    await client.add_cog(Rating(client))
