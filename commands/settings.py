import sqlite3
import time
from typing import List, Tuple

import discord
from discord import Interaction
from discord.ext import commands, tasks
from discord import app_commands, ui
from client import ERClient

from utils.config import config
from utils.layouts import create_error_layout, CooldownLayoutView, mark_shown, sent_message
from utils.errors import handle_errors
from utils.logging_config import get_logger
from utils.emoji_zoom import schedule_webhook_removal
from commands.alerts import channel_ok, hour_label
from commands.members import WELCOME_DEFAULT, WELCOME_MAX
from utils import guild_settings, join_roles, result_feeds, usage_db, visual

logger = get_logger('설정')

def guild_usage(guild_id: int) -> List[Tuple[str, int]]:
    since = int(time.time()) - 30 * 86400
    try:
        rows = usage_db.db.execute(
            "SELECT command, COUNT(*) AS n FROM command_log WHERE guild_id = ? AND ts >= ? GROUP BY command ORDER BY n DESC",
            (guild_id, since),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [(r['command'], r['n']) for r in rows]


def scope_text(guild_id: int, prefix: str) -> str:
    mode = guild_settings.get(guild_id, f'{prefix}_mode')
    channels = guild_settings.get(guild_id, f'{prefix}_channels')
    if mode == 'all' or not channels:
        return "모든 채널"
    where = ", ".join(f"<#{c}>" for c in channels[:3]) + (f" 외 {len(channels) - 3}개" if len(channels) > 3 else "")
    return f"{where}만" if mode == 'only' else f"{where} 제외"


def result_text(guild_id: int) -> str:
    return scope_text(guild_id, 'result').removesuffix('만') if guild_settings.result_channels(guild_id) else "꺼짐"


CHANNEL_ALERTS = [(key, name) for key, name in guild_settings.ALERTS if key not in guild_settings.MEMBER_KEYS]


class SettingsView(CooldownLayoutView):
    def __init__(self, guild_id: int, channel_id: int = 0):
        super().__init__(timeout=config.view_timeout_interactive)
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.build_layout()

    def build_layout(self):
        self.clear_items()
        gid = self.guild_id
        is_enabled = guild_settings.get(gid, 'zoom_on')

        container = ui.Container(ui.TextDisplay("### 서버 설정"), accent_colour=visual.colour('info'))
        zooms = usage_db.zoom_count(gid)
        zoom_note = ([scope_text(gid, 'zoom')] if is_enabled else []) + ([f"최근 30일 {zooms:,}회"] if zooms else [])
        container.add_item(ui.Section(
            ui.TextDisplay(f"**이모지 확대** {'켜짐' if is_enabled else '꺼짐'}"
                           + (f"\n-# {' | '.join(zoom_note)}" if zoom_note else "")),
            accessory=ui.Button(style=discord.ButtonStyle.secondary if is_enabled else discord.ButtonStyle.success,
                                label="끄기" if is_enabled else "켜기", custom_id="toggle_emoji")))

        container.add_item(ui.Separator())
        on, off = [], []
        # 메뉴를 연 뒤 다른 곳에서 바뀐 알림을 되돌리지 않게, 저장할 때 이 목록과 달라진 것만 바꿈
        self.here = set()
        options = []
        for key, name in CHANNEL_ALERTS:
            current = guild_settings.get(gid, key)
            here = bool(current) and current == self.channel_id
            if here:
                self.here.add(key)
            if current:
                on.append(f"**{name}** <#{current}>"
                          + (f" {hour_label(guild_settings.get(gid, 'cut_hour'))}" if key == 'alert_cut' else ""))
            else:
                off.append(name)
            options.append(discord.SelectOption(label=name, value=key, default=here))
        alerts = ui.TextDisplay("\n".join(["### 알림", *on] + ([f"-# 꺼짐 | {', '.join(off)}"] if off else [])))
        container.add_item(ui.Section(alerts, accessory=ui.Button(
            style=discord.ButtonStyle.secondary, label="이터컷 시각", custom_id="cut_hour"))
            if guild_settings.get(gid, 'alert_cut') else alerts)
        container.add_item(ui.TextDisplay("이 채널로 받을 알림"))
        container.add_item(ui.ActionRow(ui.Select(
            custom_id="alerts", placeholder="없음", min_values=0, max_values=len(options), options=options)))

        container.add_item(ui.Separator())
        members = "\n".join(f"**{guild_settings.CHANNEL_NAMES[key]}** {f'<#{c}>' if (c := guild_settings.get(gid, key)) else '꺼짐'}"
                            for key in guild_settings.MEMBER_KEYS)
        container.add_item(ui.Section(ui.TextDisplay(f"### 입장과 퇴장\n{members}"), accessory=ui.Button(
            style=discord.ButtonStyle.secondary, label="변경", custom_id="members")))
        roles = guild_settings.get(gid, 'join_roles')
        container.add_item(ui.TextDisplay("입장 역할"))
        container.add_item(ui.ActionRow(ui.RoleSelect(
            custom_id="join_roles", placeholder="없음", min_values=0, max_values=join_roles.MAX_ROLES,
            default_values=[discord.SelectDefaultValue(id=r, type=discord.SelectDefaultValueType.role) for r in roles])))

        container.add_item(ui.Separator())
        days = guild_settings.get(gid, 'invite_days')
        container.add_item(ui.Section(ui.TextDisplay(
            f"### 채널\n**명령어** {scope_text(gid, 'command')}\n"
            f"**경기 결과** {result_text(gid)}\n"
            f"**초대 링크 정리** {f'{days}일 지난 링크 삭제' if days else '꺼짐'}"), accessory=ui.Button(
            style=discord.ButtonStyle.secondary, label="변경", custom_id="details")))
        self.add_item(container)
        self.add_item(ui.ActionRow(ui.Button(style=discord.ButtonStyle.link, label="대시보드",
                                             url=f"{config.dashboard_url}/servers/{gid}")))

    async def refuse(self, interaction: Interaction, text: str):
        await interaction.response.send_message(view=create_error_layout(text), ephemeral=True)

    async def interaction_check(self, interaction: Interaction) -> bool:
        if not await super().interaction_check(interaction):
            return False

        custom_id = interaction.data.get("custom_id", "")
        if custom_id not in ("toggle_emoji", "join_roles", "alerts", "cut_hour", "details", "members"):
            await interaction.response.defer()
            return False

        if not interaction.permissions.manage_guild:
            await self.refuse(interaction, "서버 관리 권한이 있는 멤버만 설정을 바꿀 수 있습니다.")
            return False

        modal = {"details": DetailsModal, "members": MembersModal, "cut_hour": CutHourModal}.get(custom_id)
        if modal:
            await interaction.response.send_modal(modal(self, interaction.guild))
            return False
        if custom_id == "toggle_emoji":
            text = await self.toggle_zoom(interaction)
            texts = [text] if text else []
        elif custom_id == "join_roles":
            text = await self.set_join_roles(interaction)
            texts = [text] if text else []
        else:
            texts = await self.set_alerts(interaction)
        if not texts:
            return False
        for text in texts:
            guild_settings.log(self.guild_id, text, interaction.user.id, interaction.user.display_name, 'discord')
        # 카드가 새 상태를 바로 보여주므로 별도 완료 안내는 두지 않는다
        self.build_layout()
        await interaction.response.edit_message(view=self)
        return False

    async def toggle_zoom(self, interaction: Interaction):
        current_enabled = guild_settings.get(self.guild_id, 'zoom_on')
        if not current_enabled and not interaction.guild.me.guild_permissions.manage_webhooks:
            await self.refuse(interaction, "몽실봇에 웹후크 관리 권한이 없어 이모지 확대를 켤 수 없습니다.\n"
                                           "몽실봇 역할에 웹후크 관리 권한을 준 뒤 다시 시도해주세요.")
            return None
        if not guild_settings.put(self.guild_id, 'zoom_on', not current_enabled):
            await self.refuse(interaction, "설정을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요.")
            return None
        if current_enabled:
            schedule_webhook_removal(interaction.guild)
        return f"이모지 확대: {'끔' if current_enabled else '켬'}"

    async def restore(self, interaction: Interaction, error: str):
        """선택 메뉴에 저장되지 않은 선택이 남지 않게 카드를 먼저 되돌림"""
        self.build_layout()
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(view=create_error_layout(error), ephemeral=True)

    async def set_alerts(self, interaction: Interaction) -> List[str]:
        """이 채널에서 켜거나 끈 알림의 변경 기록. 선택하지 않은 알림이 다른 채널에 있으면 그대로 둠"""
        gid, channel = self.guild_id, interaction.channel
        picked = set(interaction.data.get('values', []))
        added = [key for key, _ in CHANNEL_ALERTS if key in picked - self.here]
        removed = [key for key, _ in CHANNEL_ALERTS
                   if key in self.here - picked and guild_settings.get(gid, key) == self.channel_id]
        if added:
            if not isinstance(channel, discord.TextChannel):
                await self.restore(interaction, "알림은 일반 채널이나 공지 채널에만 보낼 수 있습니다.\n알림을 받을 채널에서 /설정을 다시 실행해주세요.")
                return []
            missing = channel_ok(channel, 'alert_cut' in added)
            if missing:
                await self.restore(interaction, f"몽실봇에 이 채널의 {', '.join(missing)} 권한이 없습니다.\n권한을 준 뒤 다시 시도해주세요.")
                return []
        texts = []
        for key in added + removed:
            if not guild_settings.put(gid, key, channel.id if key in added else 0):
                for text in texts:
                    guild_settings.log(gid, text, interaction.user.id, interaction.user.display_name, 'discord')
                await self.restore(interaction, "설정을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요.")
                return []
            texts.append(f"{guild_settings.ALERT_NAMES[key]} 알림: #{channel.name}" if key in added else guild_settings.off_text(key))
        if not texts:
            self.build_layout()
            await interaction.response.edit_message(view=self)
        return texts

    async def set_join_roles(self, interaction: Interaction):
        ids, error = join_roles.review(interaction.guild, [int(v) for v in interaction.data.get('values', [])], interaction.user)
        if not error and ids == guild_settings.get(self.guild_id, 'join_roles'):
            await interaction.response.defer()
            return None
        if not error and not guild_settings.put(self.guild_id, 'join_roles', ids):
            error = "설정을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요."
        if error:
            await self.restore(interaction, error)
            return None
        return join_roles.label(interaction.guild, ids)


SCOPE_TYPES = [discord.ChannelType.text, discord.ChannelType.voice, discord.ChannelType.forum, discord.ChannelType.news]


class DetailsModal(ui.Modal):
    def __init__(self, view: SettingsView, guild: discord.Guild):
        super().__init__(title="채널", timeout=config.view_timeout_interactive)
        self.view = view
        gid = view.guild_id
        stored = guild_settings.get(gid, 'command_channels') if guild_settings.get(gid, 'command_mode') == 'only' else []
        # 창을 연 뒤 다른 곳에서 바뀐 값을 되돌리지 않게, 저장할 때 처음 표시한 값과 달라진 것만 바꿈
        self.shown = [c for c in stored if guild.get_channel(c)][:25]
        self.shown_results = [c for c in guild_settings.result_channels(gid) if guild.get_channel(c)][:25]
        self.channels = ui.ChannelSelect(
            channel_types=SCOPE_TYPES, placeholder="모든 채널", min_values=0, max_values=25, required=False,
            default_values=[discord.SelectDefaultValue(id=c, type=discord.SelectDefaultValueType.channel)
                            for c in self.shown])
        self.results = ui.ChannelSelect(
            channel_types=[discord.ChannelType.text, discord.ChannelType.news], placeholder="끔", min_values=0, max_values=25,
            required=False, default_values=[discord.SelectDefaultValue(id=c, type=discord.SelectDefaultValueType.channel)
                                            for c in self.shown_results])
        self.days = days = guild_settings.get(gid, 'invite_days')
        self.invite_days = ui.RadioGroup(options=[
            discord.RadioGroupOption(label=f"{d}일 지난 링크" if d else "끔", value=str(d), default=d == days)
            for d in guild_settings.INVITE_DAYS])
        self.add_item(ui.Label(text="명령어 채널", component=self.channels))
        self.add_item(ui.Label(text="경기 결과 채널", component=self.results))
        self.add_item(ui.Label(text="초대 링크 정리", component=self.invite_days))

    @handle_errors(replace=False)
    async def on_submit(self, interaction: Interaction):
        view, guild, member = self.view, interaction.guild, interaction.user
        gid = view.guild_id
        if not interaction.permissions.manage_guild:
            await view.refuse(interaction, "서버 관리 권한이 있는 멤버만 설정을 바꿀 수 있습니다.")
            return
        old_days, days = guild_settings.get(gid, 'invite_days'), int(self.invite_days.value or 0)
        if days == self.days:
            days = old_days
        if days and days != old_days and not guild.me.guild_permissions.manage_guild:
            await view.refuse(interaction, "몽실봇에 서버 관리 권한이 없어 초대 링크를 정리할 수 없습니다.\n권한을 준 뒤 다시 시도해주세요.")
            return
        old_mode, old_ids = guild_settings.get(gid, 'command_mode'), guild_settings.get(gid, 'command_channels')

        def visible(ids: List[int]) -> set:
            """요청자가 볼 수 없는 채널은 선택 메뉴에 없어 저장된 값을 그대로 둠"""
            return {c for c in ids if (ch := guild.get_channel(c)) and ch.permissions_for(member).view_channel}

        def merged(old: List[int], shown: set, picked: set) -> List[int]:
            return sorted({c for c in old if guild.get_channel(c)} - (shown - picked) | (picked - shown))

        shown, picked = visible(self.shown), {c.id for c in self.channels.values}
        # 저장된 채널이 모두 삭제됐으면 창에 표시한 대로 모든 채널로 저장
        if picked == shown and (old_mode != 'only' or any(map(guild.get_channel, old_ids))):
            mode, ids = old_mode, old_ids
        elif picked:
            mode, ids = 'only', merged(old_ids if old_mode == 'only' else self.shown, shown, picked) or sorted(picked)
        else:
            mode, ids = 'all', []
        old_results = guild_settings.result_channels(gid)
        shown, on = visible(self.shown_results), {c.id for c in self.results.values}
        results = [c for c in old_results if guild.get_channel(c)] if on == shown else merged(old_results, shown, on) or sorted(on)
        for channel in map(guild.get_channel, set(results) - set(old_results)):
            if not isinstance(channel, discord.TextChannel):
                await view.refuse(interaction, "일반 채널이나 공지 채널을 선택해주세요.")
                return
            if missing := channel_ok(channel, True):
                await view.refuse(interaction, f"몽실봇에 #{channel.name} 채널의 {', '.join(missing)} 권한이 없습니다.\n권한을 준 뒤 다시 시도해주세요.")
                return
        names = ", ".join(f"#{c.name}" for c in self.channels.values)
        changes = [
            ([('command_mode', mode), ('command_channels', ids)], f"명령어 채널: {f'{names}만' if mode == 'only' else '모든 채널'}"),
            ([('result_mode', 'only' if results else 'off')] + ([('result_channels', results)] if results or old_results else []),
             f"경기 결과 채널: {', '.join(f'#{c.name}' for c in self.results.values)}" if on
             else "경기 결과 채널 변경" if results else "경기 결과 채널: 끔"),
            ([('invite_days', days)], f"초대 링크 정리: {days}일" if days else "초대 링크 정리: 끔"),
        ]
        changed = [(pairs, text) for pairs, text in changes if any(guild_settings.get(gid, k) != v for k, v in pairs)]
        for pairs, text in changed:
            if not all(guild_settings.put(gid, k, v) for k, v in pairs):
                await view.refuse(interaction, "설정을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요.")
                return
            guild_settings.log(gid, text, member.id, member.display_name, 'discord')
            result_feeds.prune(gid)
        view.build_layout()
        await interaction.response.edit_message(view=view)


class CutHourModal(ui.Modal):
    def __init__(self, view: SettingsView, guild: discord.Guild):
        super().__init__(title="매일 이터컷", timeout=config.view_timeout_interactive)
        self.view = view
        current = guild_settings.get(view.guild_id, 'cut_hour')
        self.hour = ui.Select(options=[discord.SelectOption(label=hour_label(h), value=str(h), default=h == current)
                                       for h in range(24)])
        self.add_item(ui.Label(text="시각", component=self.hour))

    @handle_errors(replace=False)
    async def on_submit(self, interaction: Interaction):
        view, member, hour = self.view, interaction.user, int(self.hour.values[0])
        if not interaction.permissions.manage_guild:
            await view.refuse(interaction, "서버 관리 권한이 있는 멤버만 설정을 바꿀 수 있습니다.")
            return
        if hour != guild_settings.get(view.guild_id, 'cut_hour'):
            if not guild_settings.put(view.guild_id, 'cut_hour', hour):
                await view.refuse(interaction, "설정을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요.")
                return
            guild_settings.log(view.guild_id, f"매일 이터컷 시각: {hour_label(hour)}", member.id, member.display_name, 'discord')
        view.build_layout()
        await interaction.response.edit_message(view=view)


class MembersModal(ui.Modal):
    def __init__(self, view: SettingsView, guild: discord.Guild):
        super().__init__(title="입장과 퇴장", timeout=config.view_timeout_interactive)
        self.view = view
        gid = view.guild_id
        self.selects, self.shown = {}, {}
        for key in guild_settings.MEMBER_KEYS:
            current = guild_settings.get(gid, key)
            self.shown[key] = current if current and guild.get_channel(current) else 0
            self.selects[key] = ui.ChannelSelect(
                channel_types=[discord.ChannelType.text, discord.ChannelType.news], placeholder="끔",
                min_values=0, max_values=1, required=False,
                default_values=[discord.SelectDefaultValue(id=current, type=discord.SelectDefaultValueType.channel)]
                if self.shown[key] else [])
            self.add_item(ui.Label(text=guild_settings.CHANNEL_NAMES[key], component=self.selects[key]))
        self.shown['welcome_text'] = guild_settings.get(gid, 'welcome_text')
        self.text = ui.TextInput(style=discord.TextStyle.paragraph, max_length=WELCOME_MAX, required=False,
                                 default=self.shown['welcome_text'] or WELCOME_DEFAULT)
        self.add_item(ui.Label(text="환영 문구", component=self.text))

    @handle_errors(replace=False)
    async def on_submit(self, interaction: Interaction):
        view, guild, member = self.view, interaction.guild, interaction.user
        gid = view.guild_id
        if not interaction.permissions.manage_guild:
            await view.refuse(interaction, "서버 관리 권한이 있는 멤버만 설정을 바꿀 수 있습니다.")
            return
        changes = []
        for key, select in self.selects.items():
            stored = guild_settings.get(gid, key)
            channel = select.values[0] if select.values else None
            shown = guild.get_channel(self.shown[key])
            # 요청자가 볼 수 없는 채널은 선택 메뉴에 없음
            if (channel.id if channel else 0) == (shown.id if shown and shown.permissions_for(member).view_channel else 0):
                continue
            if channel is None:
                # 창을 연 사이 요청자가 볼 수 없는 채널로 바뀐 값은 그대로 둠
                old = guild.get_channel(stored) if stored else None
                if old and not old.permissions_for(member).view_channel:
                    continue
                if stored:
                    changes.append((key, 0, guild_settings.off_text(key)))
                continue
            if channel.id == stored:
                continue
            target = guild.get_channel(channel.id)
            if not isinstance(target, discord.TextChannel):
                await view.refuse(interaction, "일반 채널이나 공지 채널을 선택해주세요.")
                return
            missing = channel_ok(target, False)
            if missing:
                await view.refuse(interaction, f"몽실봇에 #{target.name} 채널의 {', '.join(missing)} 권한이 없습니다.\n권한을 준 뒤 다시 시도해주세요.")
                return
            label = f"{guild_settings.ALERT_NAMES[key]} 알림" if key in guild_settings.ALERT_NAMES else guild_settings.CHANNEL_NAMES[key]
            changes.append((key, target.id, f"{label}: #{target.name}"))
        text = (self.text.value or '').strip()
        text = '' if text == WELCOME_DEFAULT else text
        if text not in (self.shown['welcome_text'], guild_settings.get(gid, 'welcome_text')):
            changes.append(('welcome_text', text, "환영 문구 변경" if text else "환영 문구: 기본값"))
        for key, value, line in changes:
            if not guild_settings.put(gid, key, value):
                await view.refuse(interaction, "설정을 저장하지 못했습니다.\n잠시 후 다시 시도해주세요.")
                return
            guild_settings.log(gid, line, member.id, member.display_name, 'discord')
        view.build_layout()
        await interaction.response.edit_message(view=view)
        cog = interaction.client.get_cog('Members')
        if cog and changes:
            cog.refresh(guild)


class Settings(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    async def cog_load(self):
        self.retry_join_roles.start()

    async def cog_unload(self):
        self.retry_join_roles.cancel()

    @tasks.loop(minutes=5)
    async def retry_join_roles(self):
        try:
            await join_roles.retry_failed(self.client)
        except Exception:
            logger.error("입장 역할 재시도 실패", exc_info=True)

    @app_commands.command(name="설정", description="서버 설정")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @handle_errors(user_message="설정을 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def settings_command(self, interaction: discord.Interaction):
        """서버의 봇 설정을 관리합니다."""
        # 서버 연동 설정에서 명령 권한을 넓혀도 설정 카드는 관리자에게만
        if not interaction.permissions.manage_guild:
            await interaction.response.send_message(
                view=create_error_layout("/설정은 서버 관리 권한이 있는 멤버만 쓸 수 있습니다."), ephemeral=True)
            return
        view = SettingsView(interaction.guild_id, interaction.channel_id)
        view.message = await sent_message(interaction, await interaction.response.send_message(view=view, ephemeral=True))
        mark_shown(interaction)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        await join_roles.joined(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        await join_roles.updated(before, after)

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        join_roles.left(payload.guild_id, payload.user.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        join_roles.role_deleted(role)

    @commands.Cog.listener()
    async def on_ready(self):
        join_roles.expire()

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild):
        # 연결할 때마다 서버별로 불리고, 장애로 늦게 열린 서버에도 불림
        await join_roles.recheck(guild)

async def setup(client: ERClient):
    """명령어를 등록합니다."""
    await client.add_cog(Settings(client))
