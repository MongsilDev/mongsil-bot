import asyncio
import os
import sqlite3
import subprocess
import time
from collections import Counter
from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import ui
from discord import app_commands
from discord.ext import commands

from client import ERClient
from utils.config import config, labs_link
from utils.errors import handle_errors
from utils.layouts import send_card
from utils import cards, guild_settings, usage_db, visual

KST = ZoneInfo('Asia/Seoul')
SERVICE_START = datetime(2023, 6, 15, tzinfo=KST)
DAYS = 30


def _last_update() -> Optional[datetime]:
    """배포본의 마지막 커밋 시각. 폴러가 push를 당기면 봇이 재시작되므로 기동 때 한 번만 읽음"""
    try:
        out = subprocess.run(['git', 'log', '-1', '--format=%ct'], capture_output=True, text=True, timeout=5,
                             cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return datetime.fromtimestamp(int(out.stdout.strip()), KST)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


LAST_UPDATE = _last_update()


def format_uptime(client: ERClient) -> str:
    uptime = client.uptime
    if uptime is None or uptime.total_seconds() < 60:
        return "방금 재시작"
    hours, remainder = divmod(uptime.seconds, 3600)
    parts = []
    if uptime.days:
        parts.append(f"{uptime.days}일")
    if hours:
        parts.append(f"{hours}시간")
    if not uptime.days:
        parts.append(f"{remainder // 60}분")
    return " ".join(parts)


def today_usage() -> Tuple[int, Optional[str]]:
    midnight = datetime.now(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        rows = usage_db.db.execute(
            "SELECT command, COUNT(*) AS n FROM command_log WHERE ts >= ? GROUP BY command ORDER BY n DESC",
            (int(midnight.timestamp()),),
        ).fetchall()
    except sqlite3.Error:
        return 0, None
    return sum(r['n'] for r in rows), rows[0]['command'] if rows else None


def guild_changes(days: int = 30) -> Tuple[int, int]:
    since = int(time.time()) - days * 86400
    try:
        rows = dict(usage_db.db.execute(
            "SELECT kind, COUNT(*) FROM guild_events WHERE ts >= ? GROUP BY kind", (since,)).fetchall())
    except sqlite3.Error:
        return 0, 0
    return rows.get('join', 0), rows.get('leave', 0)


def registered_count() -> int:
    try:
        return usage_db.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    except sqlite3.Error:
        return 0


def guild_usage(guild: discord.Guild) -> cards.Usage:
    """오늘까지 30일. 추가한 지 30일이 안 된 서버는 추가한 날부터이고 막대가 너무 넓어지지 않게 최소 7일"""
    today = datetime.now(KST).date()
    first = today - timedelta(days=DAYS - 1)
    counts, top = Counter(), Counter()
    try:
        for row in usage_db.db.execute(
                "SELECT command, (ts + 32400) / 86400 AS day, COUNT(*) AS n FROM command_log"
                " WHERE guild_id = ? AND ts >= ? GROUP BY command, day",
                (guild.id, int(datetime.combine(first, datetime.min.time(), KST).timestamp()))):
            counts[date(1970, 1, 1) + timedelta(days=row['day'])] += row['n']
            top[row['command']] += row['n']
    except sqlite3.Error:
        counts.clear()
    if counts:
        joined = guild.me.joined_at if guild.me else None
        started = min(min(counts), joined.astimezone(KST).date() if joined else first)
        first = min(max(first, started), today - timedelta(days=6))
    days = [counts[first + timedelta(days=i)] for i in range((today - first).days + 1)] if counts else []
    return cards.Usage(days, f'{first.month}/{first.day}', top.most_common(5), enabled_features(guild.id))


def enabled_features(guild_id: int) -> List[str]:
    """누구나 보는 응답이라 관리자용인 입퇴장 기록과 초대 정리는 넣지 않음"""
    names = [name for key, name in guild_settings.ALERTS if key not in guild_settings.MEMBER_KEYS and guild_settings.get(guild_id, key)]
    if guild_settings.result_channels(guild_id):
        names.append('경기 결과')
    if guild_settings.get(guild_id, 'zoom_on'):
        zooms = usage_db.zoom_count(guild_id)
        names.append(f'이모지 확대 {zooms:,}회' if zooms else '이모지 확대')
    if guild_settings.get(guild_id, 'welcome_channel'):
        names.append('환영 메시지')
    if guild_settings.get(guild_id, 'join_roles'):
        names.append('입장 역할')
    return names


async def picture_of(asset: Optional[discord.Asset]) -> Optional[bytes]:
    if not asset:
        return None
    try:
        return await asyncio.wait_for(asset.replace(size=128, static_format='png').read(), 1.5)
    except (discord.DiscordException, aiohttp.ClientError, asyncio.TimeoutError):
        return None


def bot_facts(client: ERClient) -> List[Tuple[str, str]]:
    joins, leaves = guild_changes()
    runs, favourite = today_usage()
    # 첫 하트비트 전에는 nan
    ping = 0.0 if client.latency != client.latency else (client.latency or 0.0) * 1000
    return [
        ('서버', f'{len(client.guilds):,}개'),
        ('30일 증감', f'+{joins} -{leaves}'),
        ('멤버', f'{sum(g.member_count or 0 for g in client.guilds):,}명'),
        ('오늘 명령어', f'{runs:,}회' + (f' /{favourite}' if favourite else '')),
        ('가동 시간', format_uptime(client)),
        ('핑', f'{ping:.0f}ms'),
        ('등록 닉네임', f'{registered_count():,}명'),
        ('운영 시작', f'{SERVICE_START:%Y.%m.%d}'),
        ('업데이트', f'{LAST_UPDATE:%m.%d}' if LAST_UPDATE else '-'),
    ]


async def create_bot_info_layout(client: ERClient, guild: Optional[discord.Guild] = None) -> ui.LayoutView:
    """서버에서는 그 서버의 사용량과 몽실봇 현황, DM에서는 몽실봇 현황만"""
    facts, usage = bot_facts(client), None
    if guild:
        usage, name, sub = guild_usage(guild), guild.name, f'멤버 {guild.member_count or 0:,}명'
        joined = guild.me.joined_at if guild.me else None
        if joined:
            sub += f' | {joined.astimezone(KST):%Y.%m.%d} 추가'
        picture = await picture_of(guild.icon)
    else:
        name, sub = '몽실봇', f'{(datetime.now(KST).date() - SERVICE_START.date()).days + 1:,}일째 운영 중'
        picture = await picture_of(client.user.display_avatar if client.user else None)

    view = ui.LayoutView(timeout=None)
    image = await cards.render(cards.info_card, name, sub, picture, facts, usage)
    if image:
        view.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(view, 'info.webp', image))))
    else:
        lines = [f'### {discord.utils.escape_markdown(name)}', f'-# {sub}']
        if usage:
            lines.append(f'최근 30일 명령어 **{sum(usage.days):,}**회')
            lines += [f'-# /{command} {count:,}회' for command, count in usage.top]
            if usage.features:
                lines.append(f"켜진 기능 {', '.join(usage.features)}")
        lines += [f'-# {key} {value}' for key, value in facts]
        view.add_item(ui.Container(ui.TextDisplay('\n'.join(lines)), accent_colour=visual.colour('info')))
    view.add_item(ui.ActionRow(
        ui.Button(
            style=discord.ButtonStyle.link,
            label="지원 서버",
            url=config.support_server,
        ),
        ui.Button(
            style=discord.ButtonStyle.link,
            label="서버에 추가",
            url=config.bot_invite,
        ),
        ui.Button(
            style=discord.ButtonStyle.link,
            label="대시보드",
            url=config.dashboard_url,
        ),
        ui.Button(
            style=discord.ButtonStyle.link,
            label="Labs",
            url=labs_link("/", "info"),
        ),
    ))
    return view


class Info(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(
        name="정보",
        description="봇 상태"
    )
    @handle_errors(user_message="봇 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def info_command(self, interaction: discord.Interaction):
        """봇의 정보를 표시합니다."""
        await send_card(interaction, "봇 정보 조회 중", lambda: create_bot_info_layout(self.client, interaction.guild))


async def setup(client: ERClient):
    """명령어를 등록합니다."""
    await client.add_cog(Info(client))
