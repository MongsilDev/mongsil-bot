import asyncio
import math
from typing import Awaitable, Callable, List, Optional, Tuple
from urllib.parse import quote

import discord
from discord import app_commands, ui
from discord.ext import commands

from client import ERClient
from utils import accounts, app_emojis, lookups, result_feeds, visual
from utils.config import config
from utils.errors import APIError, DISCORD_ERRORS, InvalidUidError, NoRankedStatsError, NotFoundError, RenamedUidError, UID_ERRORS, ValidationError, handle_errors, validate_nickname
from utils.layouts import create_error_layout, CooldownLayoutView, mark_shown, send_card, sent_message

# 닉네임, uid, 등록한 디스코드 유저 ID
Target = Tuple[str, Optional[str], Optional[int]]
# 컴포넌트 40개 제한. 알림 하나가 3개를 씀
MAX_FEEDS = 5
# 한 사람이 1분에 닉네임을 등록하는 횟수
_registers = commands.CooldownMapping.from_cooldown(5, 60, lambda interaction: interaction.user.id)
AfterRegister = Callable[[discord.Interaction, str, str, int], Awaitable[None]]

async def account_summary(client: ERClient, user_id: int, uid: str, nickname: str):
    """등록 계정의 이번 시즌 요약 텍스트와 티어 아이콘 번호"""
    from commands.season import get_ranked_season
    from utils.character_names import get_character_name
    from utils.rank_helpers import fetch_user_rank, fetch_user_stats_solo, tier_and_place
    from utils.tier_system import TierSystem

    season = await get_ranked_season()
    if not season:
        return "전적을 조회하지 못했습니다.\n잠시 후 다시 시도해주세요.", None
    season_id, season_name = season

    async def load(u):
        return await asyncio.gather(fetch_user_rank(client, u, season_id), fetch_user_stats_solo(client, u, season_id))

    try:
        user_rank, stats = await with_account(client, user_id, nickname, uid, load)
    except NotFoundError as e:
        if e.message == "유저 통계 없음":
            return f"-# {season_name} 랭크 기록 없음", None
        return "등록한 계정을 조회할 수 없습니다.\n게임에서 닉네임을 바꿨다면 닉네임 변경 버튼으로 다시 등록해주세요.", None
    except APIError:
        return "전적을 조회하지 못했습니다.\n잠시 후 다시 시도해주세요.", None

    if user_rank and user_rank.get('nickname'):
        accounts.rename(user_id, user_rank['nickname'])
    mmr = int(stats.get('mmr', 0))
    tier, place = tier_and_place(stats, user_rank)
    games = int(stats.get('totalGames', 0))
    wins = int(stats.get('totalWins', 0))
    lines = [f"{tier} **{mmr:,}** RP" + (f" | {place}" if place else "")]
    detail = [season_name, f"{games:,}게임"]
    if games:
        detail += [f"승률 {visual.fixed(wins / games * 100, 1)}%", f"평균 순위 {visual.fixed(float(stats.get('averageRank', 0.0)), 1)}위"]
    lines.append("-# " + " | ".join(detail))
    most = sorted(stats.get('characterStats') or [], key=lambda c: c.get('totalGames', 0), reverse=True)[:3]
    if most:
        lines.append("  ".join(f"{app_emojis.character(c.get('characterCode', 0))} {get_character_name(c.get('characterCode', 0))} "
                               f"{int(c.get('totalGames', 0)):,}게임".strip() for c in most))
    return "\n".join(lines), TierSystem.get_tier_icon(tier)


async def feed_place(client: ERClient, user_id: int, guild_id: int, channel_id: int, here: Optional[int]) -> str:
    """결과 알림 채널. 다른 서버의 채널 멘션은 이름이 보이지 않아 서버와 채널 이름을 글로 씀"""
    if guild_id == here:
        return f"<#{channel_id}>"
    guild = client.get_guild(guild_id)
    channel = guild and guild.get_channel(channel_id)
    if channel:
        try:
            member = guild.get_member(user_id) or await guild.fetch_member(user_id)
        except DISCORD_ERRORS:
            member = None
        # 알림을 켠 뒤 서버를 나갔거나 채널을 볼 수 없게 된 유저에게 지금 이름을 알리지 않음
        if member and channel.permissions_for(member).view_channel:
            return discord.utils.escape_markdown(f"{guild.name} #{channel.name}")
    return "다른 서버"


async def account_view(client: ERClient, user_id: int, guild_id: Optional[int] = None) -> ui.LayoutView:
    view = CooldownLayoutView(timeout=config.view_timeout_interactive)
    account = accounts.get(user_id)
    # 바뀐 카드를 이전 뷰의 만료 처리가 덮어쓰지 않게, 교체한 뷰는 멈춤
    replaced = [view]

    async def keep(interaction: discord.Interaction):
        await interaction.response.defer()
        card = await account_view(client, interaction.user.id, interaction.guild_id)
        card.message = await interaction.edit_original_response(view=card)
        for old in replaced:
            old.stop()

    async def clear_lookups(interaction: discord.Interaction):
        if not lookups.clear(interaction.user.id):
            await interaction.response.send_message(
                view=create_error_layout("조회한 닉네임을 지우지 못했습니다.\n잠시 후 다시 시도해주세요."), ephemeral=True)
            return
        await keep(interaction)

    clear = []
    if lookups.names(user_id):
        clear = [ui.Button(style=discord.ButtonStyle.secondary, label="조회한 닉네임 지우기")]
        clear[0].callback = clear_lookups
    if not account:
        register = ui.Button(style=discord.ButtonStyle.primary, label="닉네임 등록")
        register.callback = lambda i: i.response.send_modal(RegisterModal(client, opener=view))
        view.add_item(ui.Container(
            ui.TextDisplay("### 내 계정\n등록한 닉네임이 없습니다."),
            ui.ActionRow(register, *clear),
            accent_colour=visual.colour('info'),
        ))
        return view

    uid, nickname, _ = account
    summary, icon = await account_summary(client, user_id, uid, nickname)
    nickname = (accounts.get(user_id) or account)[1]
    header = ui.TextDisplay(f"### {nickname}\n{summary}")
    top = (ui.Section(header, accessory=ui.Thumbnail(media=f"https://cdn.mongsil.dev/mongsilbot/tier2/{icon}.png"))
           if icon else header)

    change = ui.Button(style=discord.ButtonStyle.secondary, label="닉네임 변경")
    change.callback = lambda i: i.response.send_modal(RegisterModal(client, opener=view))
    remove = ui.Button(style=discord.ButtonStyle.secondary, label="등록 해제")

    async def unregister(interaction: discord.Interaction):
        if not accounts.delete(interaction.user.id):
            await interaction.response.send_message(
                view=create_error_layout("등록을 해제하지 못했습니다.\n잠시 후 다시 시도해주세요."), ephemeral=True)
            return
        result_feeds.remove_user(interaction.user.id)
        await keep(interaction)

    async def confirm(interaction: discord.Interaction):
        ask = CooldownLayoutView(timeout=config.view_timeout_interactive)
        ask.message, ask.origin = view.message, view.origin
        yes = ui.Button(style=discord.ButtonStyle.danger, label="해제")
        no = ui.Button(style=discord.ButtonStyle.secondary, label="취소")
        yes.callback, no.callback = unregister, keep
        ask.add_item(ui.Container(ui.TextDisplay(f"**{nickname}** 등록을 해제하시겠습니까?"), ui.ActionRow(yes, no),
                                  accent_colour=visual.colour('info')))
        await interaction.response.edit_message(view=ask)
        view.stop()
        replaced.append(ask)

    remove.callback = confirm

    async def feed(guild: int, channel: int, mode: str) -> ui.Section:
        off = ui.Button(style=discord.ButtonStyle.secondary, label="끄기")

        async def stop(interaction: discord.Interaction):
            if not result_feeds.remove(channel, interaction.user.id):
                await interaction.response.send_message(
                    view=create_error_layout("설정을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요."), ephemeral=True)
                return
            await keep(interaction)

        off.callback = stop
        place = await feed_place(client, user_id, guild, channel, guild_id)
        return ui.Section(ui.TextDisplay(f"**경기 결과 알림** {place}\n-# {result_feeds.MODES[mode]}"), accessory=off)

    dakgg = ui.Button(style=discord.ButtonStyle.link, label="DAK.GG",
                      url=f"https://dak.gg/er/players/{quote(nickname)}")
    view.add_item(ui.Container(
        top,
        ui.Separator(),
        *[await feed(row['guild_id'], row['channel_id'], row['mode']) for row in result_feeds.of_user(user_id)[:MAX_FEEDS]],
        ui.ActionRow(change, *clear, remove, dakgg),
        accent_colour=visual.tier_colour(icon) if icon else visual.colour('info'),
    ))
    return view


def prompt_view(client: ERClient, after: AfterRegister, text: str = "닉네임을 입력하거나 내 닉네임을 등록해주세요.") -> ui.LayoutView:
    view = CooldownLayoutView(timeout=config.view_timeout_interactive)
    register = ui.Button(style=discord.ButtonStyle.primary, label="닉네임 등록")
    register.callback = lambda i: i.response.send_modal(RegisterModal(client, after, view))
    view.add_item(ui.Container(
        ui.TextDisplay(text),
        ui.ActionRow(register),
        accent_colour=visual.colour('info'),
    ))
    return view


class RegisterModal(ui.Modal, title="닉네임 등록"):
    nickname = ui.TextInput(label="이터널 리턴 닉네임", min_length=2, max_length=20)

    def __init__(self, client: ERClient, after: Optional[AfterRegister] = None, opener: Optional[ui.LayoutView] = None):
        super().__init__()
        self.client = client
        self.opener = opener
        self.after = after

    @handle_errors(user_message="닉네임을 등록하지 못했습니다.\n잠시 후 다시 시도해주세요.")
    async def on_submit(self, interaction: discord.Interaction):
        name = validate_nickname(self.nickname.value)
        wait = _registers.update_rate_limit(interaction)
        if wait:
            raise ValidationError("닉네임 등록 반복", f"닉네임 등록을 너무 자주 시도했습니다.\n{math.ceil(wait)}초 뒤에 다시 시도해주세요.")
        await interaction.response.defer()
        uid = await self.client.get_user_nickname(name)
        current = await check_account(self.client, uid) if uid else None
        if current is None:
            await interaction.followup.send(
                view=create_error_layout(f"'{name}' 유저를 찾을 수 없습니다.\n닉네임을 다시 확인해주세요."), ephemeral=True)
            return
        name = current or name
        before = accounts.get(interaction.user.id)
        if not accounts.save(interaction.user.id, uid, name):
            await interaction.followup.send(
                view=create_error_layout("닉네임을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요."), ephemeral=True)
            return
        if before and before[0] != uid:
            result_feeds.restart(interaction.user.id)
        card = await account_view(self.client, interaction.user.id, interaction.guild_id)
        card.message = await interaction.edit_original_response(view=card)
        if self.opener:
            self.opener.stop()
        if self.after:
            await self.after(interaction, name, uid, interaction.user.id)


REREGISTER = "게임에서 닉네임을 바꿨다면 /계정에서 다시 등록해주세요."


async def with_account(client: ERClient, owner: Optional[int], nickname: str, uid: Optional[str], run):
    """uid가 만료됐으면 닉네임으로 uid를 다시 찾아 한 번 더 조회. 등록 계정은 닉네임을 바꿨거나 그래도 안 되면 재등록 안내"""
    try:
        return await run(uid)
    except InvalidUidError as e:
        renamed = isinstance(e, RenamedUidError)
        # 직접 입력한 닉네임은 그 이름을 지금 쓰는 유저가 조회 대상
        fresh = None if owner and renamed else await client.renew_uid(nickname, uid)
        if not owner:
            if not fresh:
                raise
            return await run(fresh)
    if fresh:
        try:
            result = await run(fresh)
        except InvalidUidError:
            pass
        else:
            accounts.relink(owner, fresh)
            return result
    raise NotFoundError(f"등록 계정 조회 실패: {nickname}", f"등록한 '{nickname}' 계정을 조회할 수 없습니다.\n{REREGISTER}")


async def check_account(client: ERClient, uid: str) -> Optional[str]:
    """등록 전 확인. 조회되는 계정이면 최근 게임의 닉네임, 없으면 빈 문자열. 무효 계정이면 None"""
    url = f"{config.api_url}/user/games/uid/{uid}"
    data = await client.api_client.get(url, ttl=300)
    if not data or data.get('message') in UID_ERRORS:
        client.api_client.uncache(url)
        return None
    if data.get('code') not in (200, 404):
        raise APIError(f"계정 확인 실패: {data.get('message')}", "닉네임을 확인하지 못했습니다.\n잠시 후 다시 시도해주세요.")
    games = data.get('userGames') or []
    return games[0].get('nickname', '') if games else ''


async def resolve(client: ERClient, interaction: discord.Interaction, nickname: Optional[str],
                  after: AfterRegister) -> Optional[Target]:
    """입력한 닉네임, 없으면 내 등록 닉네임. 둘 다 없으면 등록 안내"""
    if nickname:
        return validate_nickname(nickname), None, None
    account = accounts.get(interaction.user.id)
    if account:
        return account[1], account[0], interaction.user.id
    prompt = prompt_view(client, after)
    prompt.message = await sent_message(interaction, await interaction.response.send_message(view=prompt, ephemeral=True))
    return None


async def show_card(client: ERClient, interaction: discord.Interaction, nickname: str, uid: Optional[str], owner: Optional[int],
                    loading: str, build, fast_reply: Optional[float] = None) -> None:
    """닉네임으로 조회한 카드를 보냄. 등록 계정은 바뀐 닉네임을 반영하고, 입력한 닉네임은 자동 완성에 남김"""
    try:
        view, message = await send_card(interaction, loading, lambda: with_account(client, owner, nickname, uid, build),
                                        fast_reply=fast_reply)
    except NotFoundError as e:
        if not owner and not isinstance(e, NoRankedStatsError):
            lookups.forget(interaction.user.id, nickname)
        raise
    if view is None:
        return
    view.message = message
    name = getattr(view, 'nickname', None)
    if not owner:
        # /플탐의 이름은 최근 게임 당시 닉네임이라 그 뒤에 바꾼 이름과 다를 수 있음
        same = name and name.casefold() == nickname.casefold()
        lookups.add(interaction.user.id, name if same else nickname)
    elif name:
        accounts.rename(owner, name)


async def suggest_nickname(interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
    account = accounts.get(interaction.user.id)
    # 내 닉네임은 칸을 비우면 조회됨
    mine = account[1].casefold() if account else None
    return [app_commands.Choice(name=n, value=n) for n in lookups.search(interaction.user.id, current) if n.casefold() != mine]


class Account(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(name="계정", description="내 닉네임 등록")
    @handle_errors(user_message="계정 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def account_command(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        card = await account_view(self.client, interaction.user.id, interaction.guild_id)
        card.message = await interaction.followup.send(view=card, ephemeral=True, wait=True)
        mark_shown(interaction)


async def setup(client: ERClient):
    await client.add_cog(Account(client))
