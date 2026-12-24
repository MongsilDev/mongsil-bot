"""
멤버 입퇴장 기록과 공개 환영 메시지. 서버가 채널을 고른 경우에만 보냄
"""
import asyncio
import functools
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, Optional

import discord
from discord import ui
from discord.ui.select import BaseSelect
from discord.ext import commands

from client import ERClient
from utils import guild_settings, visual
from utils.errors import DISCORD_ERRORS, handle_errors, report_error
from utils.logging_config import get_logger

logger = get_logger('입퇴장')

NEW_ACCOUNT_DAYS = 7
MAX_ROLES = 30
WELCOME_DEFAULT = "### 환영합니다!\n{멘션}님은 **{서버}**의 {인원}번째 멤버입니다."
WELCOME_MAX = 1000
# 감사 로그는 퇴장 이벤트보다 조금 늦게 기록됨
AUDIT_DELAY = 1.5
AUDIT_WINDOW = 15
TIMEOUTS = (('10분', 600), ('1시간', 3600), ('1일', 86400), ('1주', 604800))
LEAVE_KINDS = {'left': ('퇴장', 'leave'), 'kick': ('추방', 'kick'), 'ban': ('차단', 'ban')}


def _when(dt: datetime) -> str:
    return f"{discord.utils.format_dt(dt, 'D')} ({discord.utils.format_dt(dt, 'R')})"


# 30일로 나누면 360일이 12개월이 됨
MONTH = 365 / 12


def span(delta: timedelta) -> str:
    days = delta.days
    if days >= 365:
        years, months = days // 365, int(days % 365 / MONTH)
        return f"{years}년" + (f" {months}개월" if months else "")
    if days >= 30:
        months = max(1, int(days / MONTH))
        rest = max(0, days - round(months * MONTH))
        return f"{months}개월" + (f" {rest}일" if rest else "")
    if days:
        return f"{days}일"
    hours = delta.seconds // 3600
    return f"{hours}시간" if hours else f"{max(1, delta.seconds // 60)}분"


def _name(user) -> str:
    return discord.utils.escape_markdown(user.name)


def _header(user, title: str, sub: str) -> ui.Section:
    """서버에 없는 사용자 멘션은 「@알수없는-사용자」로 보여 이름을 함께 적음"""
    text = f"### {title}\n{user.mention} {_name(user)}\n-# {sub}"
    return ui.Section(ui.TextDisplay(text), accessory=ui.Thumbnail(media=user.display_avatar.url))


def _roles(roles: Iterable[discord.Role]) -> str:
    roles = sorted((r for r in roles if not r.is_default()), key=lambda r: r.position, reverse=True)
    text = " ".join(r.mention for r in roles[:MAX_ROLES])
    return text + (f" 외 {len(roles) - MAX_ROLES}개" if len(roles) > MAX_ROLES else "")


def _buttons(user_id: int, *acts: str) -> ui.ActionRow:
    return ui.ActionRow(*(MemberAction(act, user_id) for act in acts))


def join_layout(user, count: int = 0, invite: str = '', banner: str = '') -> ui.LayoutView:
    fresh = not user.bot and datetime.now(timezone.utc) - user.created_at < timedelta(days=NEW_ACCOUNT_DAYS)
    title = '봇 입장' if user.bot else '새 계정 입장' if fresh else '입장'
    sub = f"{count:,}번째 멤버 | ID {user.id}" if count else f"ID {user.id}"
    lines = [f"**계정 생성** {_when(user.created_at)}"] + ([f"**초대** {invite}"] if invite else [])
    children = [_header(user, title, sub), ui.Separator(), ui.TextDisplay("\n".join(lines))]
    if banner:
        children.append(ui.MediaGallery(discord.MediaGalleryItem(banner)))
    children.append(_buttons(user.id, 'info', 'mute', 'ban'))
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(*children, accent_colour=visual.colour('new_account' if fresh else 'join')))
    return view


def leave_layout(user, kind: str = 'left', joined_at: Optional[datetime] = None, roles: Iterable = (),
                 actor=None, reason: str = '') -> ui.LayoutView:
    """입장일과 역할은 캐시에 있던 멤버만, 처리한 운영진은 감사 로그를 읽을 수 있을 때만 나옴"""
    now = datetime.now(timezone.utc)
    title, colour = LEAVE_KINDS[kind]
    lines = []
    if actor:
        lines.append(f"**처리자** {actor.mention} {_name(actor)}")
        if reason:
            lines.append(f"**사유** {discord.utils.escape_markdown(reason)}")
    if joined_at:
        lines.append(f"**머문 기간** {span(now - joined_at)} ({discord.utils.format_dt(joined_at, 'D')}부터)")
    role_text = _roles(roles)
    if role_text:
        lines.append(f"**역할** {role_text}")
    lines.append(f"**계정 생성** {_when(user.created_at)}")
    acts = ('info', 'unban') if kind == 'ban' else ('info', 'ban')
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(_header(user, title, f"ID {user.id}"), ui.Separator(), ui.TextDisplay("\n".join(lines)),
                               _buttons(user.id, *acts), accent_colour=visual.colour(colour)))
    return view


def welcome_text(template: str, member) -> str:
    text = template or WELCOME_DEFAULT
    for var, value in (('{멘션}', member.mention), ('{이름}', discord.utils.escape_markdown(member.display_name)),
                       ('{서버}', discord.utils.escape_markdown(member.guild.name)),
                       ('{인원}', f"{member.guild.member_count or 0:,}")):
        text = text.replace(var, value)
    return text


def welcome_layout(member, template: str = '') -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.Section(ui.TextDisplay(welcome_text(template, member)),
                                          accessory=ui.Thumbnail(media=member.display_avatar.url)),
                               accent_colour=visual.colour('join')))
    return view


def info_layout(user, member: Optional[discord.Member]) -> ui.LayoutView:
    lines = [f"**계정 생성** {_when(user.created_at)}"]
    if member:
        if member.joined_at:
            lines.append(f"**서버 입장** {_when(member.joined_at)}")
        if member.timed_out_until and member.timed_out_until > datetime.now(timezone.utc):
            lines.append(f"**타임아웃** {discord.utils.format_dt(member.timed_out_until, 'R')} 해제")
        role_text = _roles(member.roles)
        if role_text:
            lines.append(f"**역할** {role_text}")
    else:
        lines.append("서버에 없는 사용자입니다.")
    shown = user.global_name or user.name
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(_header(user, discord.utils.escape_markdown(shown), f"ID {user.id}"),
                               ui.Separator(), ui.TextDisplay("\n".join(lines)), accent_colour=visual.colour('info')))
    return view


def _notice(text: str) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.TextDisplay(text)))
    return view


def _can_act(interaction: discord.Interaction, target: Optional[discord.Member], perm: str) -> str:
    """누른 사람과 봇 모두 권한과 역할 순서를 통과해야 함. 막히면 안내 문구"""
    guild, actor, me = interaction.guild, interaction.user, interaction.guild.me
    if not getattr(actor.guild_permissions, perm):
        return "이 동작을 할 권한이 없습니다."
    if not getattr(me.guild_permissions, perm):
        return "몽실봇에 권한이 없습니다.\n역할 설정에서 권한을 주세요."
    if target:
        if target.id == guild.owner_id:
            return "서버 소유자는 처리할 수 없습니다."
        if actor.id != guild.owner_id and target.top_role >= actor.top_role:
            return "내 역할보다 높거나 같은 역할의 멤버입니다."
        if target.top_role >= me.top_role:
            return "몽실봇 역할보다 높거나 같은 역할의 멤버입니다.\n몽실봇 역할을 위로 옮겨주세요."
    return ''


def _reason(interaction: discord.Interaction) -> str:
    return f"{interaction.user} (몽실봇 입퇴장 기록)"


class _Expiring(ui.LayoutView):
    """2분이 지나면 버튼과 셀렉트를 끔. 임시 메시지라 보낸 상호작용으로만 고칠 수 있음"""

    def __init__(self):
        super().__init__(timeout=120)
        self.origin: Optional[discord.Interaction] = None

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: ui.Item) -> None:
        await report_error(interaction, error, type(self).__name__, replace=False)

    async def on_timeout(self) -> None:
        if self.origin is None:
            return
        for child in self.walk_children():
            if isinstance(child, (ui.Button, BaseSelect)):
                child.disabled = True
        try:
            await self.origin.edit_original_response(view=self)
        except DISCORD_ERRORS:
            pass


class TimeoutPick(_Expiring):
    def __init__(self, target: discord.Member):
        super().__init__()
        self.target = target
        select = ui.Select(placeholder="타임아웃 기간",
                           options=[discord.SelectOption(label=label, value=str(sec)) for label, sec in TIMEOUTS])
        select.callback = self.pick
        self.add_item(ui.Container(ui.TextDisplay(f"{self.target.mention} 타임아웃"), ui.ActionRow(select)))

    async def pick(self, interaction: discord.Interaction):
        await interaction.response.defer()
        # 카드를 연 뒤 바뀐 역할로 판정
        self.target = interaction.guild.get_member(self.target.id) or self.target
        error = _can_act(interaction, self.target, 'moderate_members')
        seconds = int(interaction.data['values'][0])
        if not error:
            try:
                await self.target.timeout(timedelta(seconds=seconds), reason=_reason(interaction))
            except discord.HTTPException as e:
                error = f"타임아웃하지 못했습니다. ({e.status})"
        label = next(label for label, sec in TIMEOUTS if sec == seconds)
        self.stop()
        await interaction.edit_original_response(view=_notice(error or f"{self.target.mention} 타임아웃 {label}"))


class BanConfirm(_Expiring):
    def __init__(self, user):
        super().__init__()
        self.user = user
        button = ui.Button(label="차단", style=discord.ButtonStyle.danger)
        button.callback = self.confirm
        self.add_item(ui.Container(ui.TextDisplay(f"{user.mention} {_name(user)}님을 차단할까요?"), ui.ActionRow(button)))

    async def confirm(self, interaction: discord.Interaction):
        await interaction.response.defer()
        guild, error = interaction.guild, ''
        try:
            member = guild.get_member(self.user.id) or await guild.fetch_member(self.user.id)
        except discord.NotFound:
            member = None
        except DISCORD_ERRORS:
            member, error = None, "멤버 정보를 받지 못했습니다.\n잠시 후 다시 시도해주세요."
        error = error or _can_act(interaction, member, 'ban_members')
        if not error:
            try:
                await interaction.guild.ban(discord.Object(self.user.id), reason=_reason(interaction),
                                            delete_message_seconds=0)
            except discord.HTTPException as e:
                error = f"차단하지 못했습니다. ({e.status})"
        self.stop()
        await interaction.edit_original_response(view=_notice(error or f"{self.user.mention} {_name(self.user)} 차단"))


class UnbanConfirm(_Expiring):
    def __init__(self, user):
        super().__init__()
        self.user = user
        button = ui.Button(label="차단 해제", style=discord.ButtonStyle.primary)
        button.callback = self.confirm
        self.add_item(ui.Container(ui.TextDisplay(f"{user.mention} {_name(user)}님의 차단을 해제할까요?"),
                                   ui.ActionRow(button)))

    async def confirm(self, interaction: discord.Interaction):
        await interaction.response.defer()
        error = _can_act(interaction, None, 'ban_members')
        if not error:
            try:
                await interaction.guild.unban(discord.Object(self.user.id), reason=_reason(interaction))
            except discord.NotFound:
                error = "차단 목록에 없는 사용자입니다."
            except discord.HTTPException as e:
                error = f"차단을 해제하지 못했습니다. ({e.status})"
        self.stop()
        await interaction.edit_original_response(
            view=_notice(error or f"{self.user.mention} {_name(self.user)} 차단 해제"))


class MemberAction(ui.DynamicItem[ui.Button], template=r'ml:(?P<act>info|mute|ban|unban):(?P<uid>[0-9]{15,20})'):
    LABELS = {'info': ("유저 정보", discord.ButtonStyle.secondary),
              'mute': ("타임아웃", discord.ButtonStyle.secondary),
              'ban': ("차단", discord.ButtonStyle.danger),
              'unban': ("차단 해제", discord.ButtonStyle.secondary)}

    def __init__(self, act: str, user_id: int):
        label, style = self.LABELS[act]
        super().__init__(ui.Button(label=label, style=style, custom_id=f"ml:{act}:{user_id}"))
        self.act, self.user_id = act, user_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match['act'], int(match['uid']))

    @handle_errors(replace=False)
    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            return
        send = functools.partial(interaction.response.send_message, ephemeral=True)
        member = guild.get_member(self.user_id)
        if member is None:
            # 디스코드에서 멤버를 받는 동안 응답 기한 3초를 넘길 수 있음
            await interaction.response.defer(ephemeral=True, thinking=True)
            send = interaction.followup.send
            if self.act != 'unban':
                try:
                    member = await guild.fetch_member(self.user_id)
                except discord.NotFound:
                    pass
        if self.act == 'info':
            try:
                user = member or await interaction.client.fetch_user(self.user_id)
            except discord.NotFound:
                await send(view=_notice("사용자를 찾지 못했습니다."))
                return
            await send(view=info_layout(user, member))
            return
        if self.act == 'mute':
            error = "서버에 없는 사용자입니다." if member is None else _can_act(interaction, member, 'moderate_members')
            view = _notice(error) if error else TimeoutPick(member)
        else:
            # 차단된 사용자는 서버에 없어 역할 순서는 차단할 때만 따짐
            error = _can_act(interaction, None if self.act == 'unban' else member, 'ban_members')
            if not error:
                try:
                    user = member or await interaction.client.fetch_user(self.user_id)
                except discord.NotFound:
                    error = "사용자를 찾지 못했습니다."
            confirm = UnbanConfirm if self.act == 'unban' else BanConfirm
            view = _notice(error) if error else confirm(user)
        await send(view=view)
        if isinstance(view, _Expiring):
            view.origin = interaction


class Members(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client
        # 서버별 초대 코드 사용 횟수. 입장 기록을 켠 서버만 담음
        self.invites: Dict[int, Dict[str, int]] = {}
        self.tasks: set = set()

    async def cog_load(self):
        self.client.add_dynamic_items(MemberAction)

    def wants(self, guild: discord.Guild, key: str) -> int:
        return guild_settings.get(guild.id, key) if guild else 0

    async def snapshot(self, guild: discord.Guild) -> Optional[Dict[str, int]]:
        if not guild.me.guild_permissions.manage_guild:
            return None
        try:
            uses = {i.code: i.uses or 0 for i in await guild.invites()}
            if 'VANITY_URL' in guild.features:
                vanity = await guild.vanity_invite()
                if vanity:
                    uses[vanity.code] = vanity.uses or 0
        except DISCORD_ERRORS:
            return None
        return uses

    async def prepare(self, guild: discord.Guild):
        """퇴장 기록의 역할과 입장일은 캐시에 있는 멤버만 나와서 목록을 미리 받음"""
        if not self.wants(guild, 'alert_join'):
            self.invites.pop(guild.id, None)
        elif guild.id not in self.invites:
            uses = await self.snapshot(guild)
            if uses is not None:
                self.invites[guild.id] = uses
        if self.wants(guild, 'alert_leave') and not guild.chunked:
            await guild.chunk(cache=True)

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild):
        try:
            await self.prepare(guild)
        except Exception as e:
            logger.warning(f"입퇴장 준비 실패: {guild.id} {type(e).__name__}: {e}")

    def refresh(self, guild: Optional[discord.Guild]):
        """설정을 바꾼 뒤 부름. 멤버 목록 받기는 오래 걸릴 수 있어 응답을 막지 않게 따로 돌림"""
        if guild:
            task = asyncio.create_task(self.on_guild_available(guild))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite):
        if invite.guild and invite.guild.id in self.invites:
            self.invites[invite.guild.id][invite.code] = invite.uses or 0

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite):
        if invite.guild and invite.guild.id in self.invites:
            self.invites[invite.guild.id].pop(invite.code, None)

    async def used_invite(self, guild: discord.Guild) -> str:
        before = self.invites.get(guild.id)
        after = await self.snapshot(guild)
        if after is None:
            self.invites.pop(guild.id, None)
            return ''
        self.invites[guild.id] = after
        if before is None:
            return ''
        used = [code for code, n in after.items() if n > before.get(code, 0)]
        # 1회용 초대는 쓰이면 사라짐
        gone = [code for code in before if code not in after]
        if len(used) == 1:
            code = used[0]
        elif not used and len(gone) == 1:
            code = gone[0]
        else:
            return ''
        if code == getattr(await self._vanity(guild), 'code', None):
            return f"`{code}` 서버 고유 주소"
        try:
            invite = discord.utils.get(await guild.invites(), code=code)
        except DISCORD_ERRORS:
            invite = None
        if invite is None:
            return f"`{code}`"
        who = f" | 만든 사람 {invite.inviter.mention} {_name(invite.inviter)}" if invite.inviter else ""
        return f"`{code}`{who} | 사용 {invite.uses or 0:,}회"

    async def _vanity(self, guild: discord.Guild):
        if 'VANITY_URL' not in guild.features:
            return None
        try:
            return await guild.vanity_invite()
        except DISCORD_ERRORS:
            return None

    async def bot_adder(self, guild: discord.Guild, bot_id: int) -> str:
        entry = await self.audit_entry(guild, bot_id, (discord.AuditLogAction.bot_add,))
        return f"{entry.user.mention} {_name(entry.user)}님이 추가" if entry and entry.user else ''

    async def audit_entry(self, guild: discord.Guild, target_id: int, actions) -> Optional[discord.AuditLogEntry]:
        if not guild.me.guild_permissions.view_audit_log:
            return None
        await asyncio.sleep(AUDIT_DELAY)
        since = datetime.now(timezone.utc) - timedelta(seconds=AUDIT_WINDOW)
        try:
            async for entry in guild.audit_logs(limit=10):
                if entry.created_at < since:
                    break
                if entry.action in actions and getattr(entry.target, 'id', None) == target_id:
                    return entry
        except DISCORD_ERRORS:
            pass
        return None

    async def send(self, guild: discord.Guild, key: str, make, mentions=None):
        channel_id = self.wants(guild, key)
        alerts = self.client.get_cog('Alerts')
        if channel_id and alerts:
            await alerts.post(guild, channel_id, key, make, mentions)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        if member.id == self.client.user.id:
            return
        if self.wants(guild, 'welcome_channel') and not member.bot:
            template = guild_settings.get(guild.id, 'welcome_text')
            await self.send(guild, 'welcome_channel', lambda: welcome_layout(member, template),
                            discord.AllowedMentions(everyone=False, roles=False, users=[member]))
        if not self.wants(guild, 'alert_join'):
            return
        invite = await (self.bot_adder(guild, member.id) if member.bot else self.used_invite(guild))
        banner = ''
        try:
            user = await self.client.fetch_user(member.id)
            banner = user.banner.url if user.banner else ''
        except DISCORD_ERRORS:
            pass
        await self.send(guild, 'alert_join', lambda: join_layout(member, guild.member_count or 0, invite, banner))

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        guild = self.client.get_guild(payload.guild_id)
        user = payload.user
        if not guild or user.id == self.client.user.id or not self.wants(guild, 'alert_leave'):
            return
        entry = await self.audit_entry(guild, user.id, (discord.AuditLogAction.kick, discord.AuditLogAction.ban))
        kind = 'left'
        if entry:
            kind = 'ban' if entry.action == discord.AuditLogAction.ban else 'kick'
        roles = user.roles if isinstance(user, discord.Member) else ()
        await self.send(guild, 'alert_leave', lambda: leave_layout(
            user, kind, getattr(user, 'joined_at', None), roles,
            entry.user if entry else None, (entry.reason or '') if entry else ''))


async def setup(client: ERClient):
    await client.add_cog(Members(client))
