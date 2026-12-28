"""
/결과알림을 켠 멤버의 랭크 게임 결과를 관리자가 켠 채널에 올림
"""
import asyncio
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

from client import ERClient
from commands import account
from utils import accounts, cards, guild_settings, labs_tier, result_feeds, visual
from utils.character_names import get_character_name
from utils.config import config, labs_link
from utils.errors import APIError, DISCORD_ERRORS, NotFoundError, ServiceDownError, UID_ERRORS, handle_errors
from utils.layouts import CooldownLayoutView, create_error_layout, mark_shown, sent_message
from utils.logging_config import get_logger
from utils.rank_helpers import fetch_user_rank, rp_after, server_place
from utils.result_feeds import MODES, Feed
from utils.tier_system import TierSystem

logger = get_logger('경기 결과')

# 봇이 멈춘 동안 끝난 게임의 게시 한도
RECENT = 3600
MAX_PAUSE = 600
# 한 계정의 확인이 길어져도 다른 서버의 결과가 밀리지 않게 하는 시간 제한
CHECK_LIMIT = 300
NO_CHANNEL = "이 서버에는 경기 결과 알림을 켠 채널이 없습니다.\n서버 관리자에게 /설정에서 켜 달라고 요청해주세요."
SAVE_FAILED = "설정을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요."


def closed(interaction: discord.Interaction) -> Optional[str]:
    """명령을 쓴 채널이 꺼져 있으면 안내 문구"""
    allowed = guild_settings.result_channels(interaction.guild_id)
    if interaction.channel_id in allowed:
        return None
    seen = [c for i in allowed if (c := interaction.guild.get_channel(i)) and c.permissions_for(interaction.user).view_channel]
    if not seen:
        return NO_CHANNEL
    return f"{' '.join(c.mention for c in seen[:5])} 채널에서 사용해주세요."


def ended(game: Dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(game['startDtm']).timestamp() + int(game.get('playTime') or 0)
    except (KeyError, TypeError, ValueError):
        return 0.0


def interval(last: float) -> int:
    """마지막 랭크 게임이 끝난 시각에 따른 확인 간격"""
    idle = time.time() - last
    return 300 if idle < 2 * 3600 else 900 if idle < 7 * 86400 else 1800


async def fetch_ranked(client: ERClient, uid: str) -> List[Dict[str, Any]]:
    """최근 랭크 게임, 최신순"""
    data = await client.api_client.get(f"{config.api_url}/user/games/uid/{uid}")
    message = data.get('message') if data else 'No response'
    if message in UID_ERRORS:
        raise UID_ERRORS[message](f"결과 알림 계정 조회 실패: {message}")
    if not data or data.get('code') not in (200, 404):
        raise APIError(f"결과 알림 게임 조회 실패: {message}")
    return [g for g in data.get('userGames') or [] if g.get('matchingMode') == 3 and g.get('mmrAfter') is not None and g.get('gameRank')]


async def tier_after(client: ERClient, uid: str, game: Dict[str, Any]) -> str:
    """게임이 끝난 뒤의 티어. 이터니티와 데미갓은 순위로 정해져 순위를 모르면 빈 문자열"""
    mmr, place = rp_after(game), 0
    if mmr >= TierSystem.RANKED_GATE:
        season = game.get('seasonId')
        place = server_place(await fetch_user_rank(client, uid, season, ttl=60), season)
        if not place:
            return ''
    return TierSystem.get_tier(mmr, place)


async def result_layout(nickname: str, game: Dict[str, Any], tier: str) -> ui.LayoutView:
    char, place, mmr = int(game.get('characterNum') or 0), int(game['gameRank']), rp_after(game)
    before = game.get('mmrBefore')
    gain = 0 if before is None else mmr - int(before)
    weapon = next((c.weapon_name for c in labs_tier.combos() if c.weapon == game.get('bestWeapon')), '')
    played = (labs_tier.title_of(char, weapon, get_character_name(char))
              + f", {int(game.get('playerKill') or 0)}킬 {int(game.get('playerAssistant') or 0)}어시")
    after = f"{mmr:,} RP"
    icon = TierSystem.get_tier_icon(tier or '미스릴')
    art = await cards.character_art(char, game.get('skinCode'))
    image = await cards.render(cards.result_card, nickname, place, gain, played, tier, after, icon, art)
    view = ui.LayoutView(timeout=None)
    if image:
        view.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(view, 'result.webp', image))))
    else:
        view.add_item(ui.Container(ui.TextDisplay(
            f"### {discord.utils.escape_markdown(nickname)}\n**{place}위** {gain:+,} RP\n{played}\n-# {f'{tier} | ' if tier else ''}{after}"),
            accent_colour=visual.tier_colour(icon)))
    view.add_item(ui.ActionRow(ui.Button(style=discord.ButtonStyle.link, label="Labs 전적",
                                         url=labs_link(f"/er/search?n={quote(nickname)}", "results"))))
    return view


class ResultView(CooldownLayoutView):
    def __init__(self, guild_id: int, channel_id: int, user_id: int, nickname: str, lost: bool = False):
        super().__init__(timeout=config.view_timeout_interactive)
        self.guild_id, self.channel_id, self.user_id, self.nickname, self.lost = guild_id, channel_id, user_id, nickname, lost
        self.build()

    def build(self):
        self.clear_items()
        mode = result_feeds.get(self.channel_id, self.user_id)
        text = f"### 경기 결과 알림\n**{discord.utils.escape_markdown(self.nickname)}** "
        text += f"조회할 수 없음\n{account.REREGISTER}" if mode and self.lost else MODES[mode] if mode else "꺼짐"
        buttons = []
        if mode and not self.lost:
            buttons = [self.button(name, discord.ButtonStyle.secondary, lambda k=key: self.put(k), disabled=key == mode)
                       for key, name in MODES.items()]
        if mode:
            buttons.append(self.button("끄기", discord.ButtonStyle.secondary,
                                       lambda: result_feeds.remove(self.channel_id, self.user_id), off=True))
        else:
            buttons.append(self.button("켜기", discord.ButtonStyle.success, lambda: self.put('all')))
        self.add_item(ui.Container(ui.TextDisplay(text), ui.ActionRow(*buttons), accent_colour=visual.colour('info')))

    def put(self, mode: str) -> bool:
        return result_feeds.put(self.guild_id, self.channel_id, self.user_id, mode)

    def button(self, label: str, style: discord.ButtonStyle, save, disabled: bool = False, off: bool = False) -> ui.Button:
        item = ui.Button(style=style, label=label, disabled=disabled)

        async def press(interaction: discord.Interaction):
            error = None if off else closed(interaction)
            if not error and not off and not accounts.get(self.user_id):
                error = "등록한 닉네임이 없습니다.\n/결과알림을 다시 실행해주세요."
            if not error and not off and result_feeds.full(self.channel_id, self.user_id):
                error = f"결과 알림은 채널 {result_feeds.MAX_CHANNELS}개까지 켤 수 있습니다.\n다른 채널의 결과 알림을 꺼주세요."
            if not error and not save():
                error = SAVE_FAILED
            if error:
                await interaction.response.send_message(view=create_error_layout(error), ephemeral=True)
                return
            self.build()
            await interaction.response.edit_message(view=self)

        item.callback = press
        return item


class Results(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client
        # 계정별 다음 확인 시각
        self.due: Dict[str, float] = {}
        # 재등록해야 조회되는 계정
        self.lost: set = set()
        self.resume = 0.0
        self.errors = 0

    async def cog_load(self):
        self.poll.start()

    async def cog_unload(self):
        self.poll.cancel()

    @app_commands.command(name="결과알림", description="랭크 게임이 끝날 때마다 이 채널에 내 결과 올리기")
    @app_commands.guild_only()
    @handle_errors(user_message="결과 알림을 불러오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def results_command(self, interaction: discord.Interaction):
        if error := closed(interaction):
            view = create_error_layout(error)
        elif found := accounts.get(interaction.user.id):
            view = ResultView(interaction.guild_id, interaction.channel_id, interaction.user.id, found[1], found[0] in self.lost)
        else:
            view = account.prompt_view(self.client, self.registered, "닉네임을 등록해주세요.")
        message = await sent_message(interaction, await interaction.response.send_message(view=view, ephemeral=True))
        if isinstance(view, CooldownLayoutView):
            view.message = message
        mark_shown(interaction)

    async def registered(self, interaction: discord.Interaction, nickname: str, uid: str, owner: int):
        view = ResultView(interaction.guild_id, interaction.channel_id, owner, nickname)
        view.message = await interaction.followup.send(view=view, ephemeral=True, wait=True)

    # 게임 API를 초당 0.5회 넘게 부르지 않도록 한 번에 한 계정만 확인
    @tasks.loop(seconds=2)
    async def poll(self):
        now = time.monotonic()
        if now < self.resume:
            return
        try:
            watched = result_feeds.active()
            self.due = {uid: at for uid, at in self.due.items() if uid in watched or at > now}
            self.lost &= watched.keys() | self.due.keys()
            # 새 계정도 이미 기다리던 계정 뒤에 확인
            for new in watched:
                self.due.setdefault(new, now)
            uid = min(watched, key=self.due.get, default=None)
            if uid is None or self.due[uid] > now:
                return
            self.due[uid] = now + 900
            async with asyncio.timeout(CHECK_LIMIT):
                last = await self.check(uid, watched[uid])
            self.due[uid] = now + (3600 if last is None else interval(last))
            self.errors = 0
        except TimeoutError:
            logger.warning(f"결과 알림 확인 시간 초과: {uid}")
        except (APIError, ServiceDownError) as e:
            self.errors += 1
            self.resume = now + min(MAX_PAUSE, 30 * 2 ** self.errors)
            logger.warning(f"결과 알림 조회 실패 {self.errors}회 연속: {e}")
        except Exception:
            self.resume = now + 60
            logger.error("결과 알림 확인 실패", exc_info=True)

    @poll.before_loop
    async def _before(self):
        await self.client.wait_until_ready()

    async def check(self, uid: str, feeds: List[Feed]) -> Optional[float]:
        """새 결과를 올리고 마지막 랭크 게임이 끝난 시각을 돌려줌. 조회할 수 없는 계정이면 None"""
        async def run(current: str) -> Tuple[str, List[Dict[str, Any]]]:
            return current, await fetch_ranked(self.client, current)

        try:
            uid, games = await account.with_account(self.client, feeds[0].user_id, feeds[0].nickname, uid, run)
        except NotFoundError as e:
            self.lost.add(uid)
            logger.warning(f"결과 알림 계정 조회 불가: {e}")
            for guild_id in dict.fromkeys(f.guild_id for f in feeds):
                guild = self.client.get_guild(guild_id)
                if guild and not guild.unavailable:
                    await self.present(guild, list({f.user_id: f for f in feeds if f.guild_id == guild_id}.values()))
            return None
        self.lost.discard(uid)
        views: Dict[int, ui.LayoutView] = {}
        # 시간 제한에 걸려도 앞 채널에 올린 결과는 남고, 다음 확인은 새 결과가 있는 채널만 조회
        for guild_id, channel_id in dict.fromkeys((f.guild_id, f.channel_id) for f in feeds):
            guild = self.client.get_guild(guild_id)
            if guild is None:
                # 봇이 꺼진 동안 내보낸 서버는 on_guild_remove가 오지 않음
                result_feeds.remove_guild(guild_id)
                continue
            members = [f for f in feeds if f.channel_id == channel_id]
            # 여러 명이 같은 계정을 켜도 한 채널에는 한 번만 올림
            last = max(f.last_game for f in members)
            new = [g for g in sorted(games, key=lambda g: g['gameId']) if g['gameId'] > last and ended(g) >= time.time() - RECENT]
            if guild.unavailable or not new or not (members := await self.present(guild, members)):
                continue
            for game in new:
                wanted = any(ended(game) >= f.since and (f.mode == 'all' or game['gameRank'] <= 3) for f in members)
                if wanted and game['gameId'] not in views:
                    views[game['gameId']] = await result_layout(
                        game.get('nickname') or feeds[0].nickname, game, await tier_after(self.client, uid, game))
                if not result_feeds.mark(channel_id, members, game['gameId']):
                    continue
                if wanted:
                    sent = False
                    try:
                        sent = await self.post(guild, channel_id, views[game['gameId']])
                    finally:
                        if not sent:
                            # 다음 확인 때 이 게임부터 다시 전송
                            result_feeds.unmark(channel_id, members, last)
                    if not sent:
                        break
                last = game['gameId']
        return max((ended(g) for g in games), default=0.0)

    async def post(self, guild: discord.Guild, channel_id: int, view: ui.LayoutView) -> bool:
        # 결과를 조회하는 동안 관리자가 끈 채널
        if channel_id not in guild_settings.result_channels(guild.id):
            return False
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            self.close(guild.id, channel_id, "채널 삭제됨")
            return False
        try:
            await channel.send(view=view, files=visual.files_of(view), silent=True)
            return True
        except discord.Forbidden:
            self.close(guild.id, channel_id, "채널 권한 없음")
        except Exception as e:
            logger.warning(f"경기 결과 전송 실패: {guild.id} {type(e).__name__}: {e}")
        return False

    def close(self, guild_id: int, channel_id: int, reason: str) -> None:
        left = [c for c in guild_settings.result_channels(guild_id) if c != channel_id]
        guild_settings.put(guild_id, 'result_channels', left)
        if not left:
            guild_settings.put(guild_id, 'result_mode', 'off')
        result_feeds.prune(guild_id)
        guild_settings.log(guild_id, f"경기 결과 채널 하나 끔, {reason}", source='bot')
        logger.warning(f"경기 결과 끔: {guild_id} {reason}")

    async def present(self, guild: discord.Guild, feeds: List[Feed]) -> List[Feed]:
        """지금 채널을 볼 수 있는 멤버. 봇이 꺼진 동안 서버를 나간 멤버는 지움"""
        kept = []
        for feed in feeds:
            member, channel = guild.get_member(feed.user_id), guild.get_channel(feed.channel_id)
            if not member:
                try:
                    member = await guild.fetch_member(feed.user_id)
                except discord.NotFound:
                    result_feeds.remove_member(guild.id, feed.user_id)
                    continue
                except DISCORD_ERRORS as e:
                    logger.warning(f"결과 알림 멤버 확인 실패: {guild.id} {type(e).__name__}: {e}")
                    continue
            # 삭제된 채널은 post()에서 끔
            if channel is None or channel.permissions_for(member).view_channel:
                kept.append(feed)
        return kept

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        result_feeds.remove_member(payload.guild_id, payload.user.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        if channel.id in guild_settings.result_channels(channel.guild.id):
            self.close(channel.guild.id, channel.id, "채널 삭제됨")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        result_feeds.remove_guild(guild.id)


async def setup(client: ERClient):
    await client.add_cog(Results(client))
