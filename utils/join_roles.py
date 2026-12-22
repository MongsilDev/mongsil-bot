"""
입장 역할. 규칙 동의를 켠 서버에서는 멤버가 동의한 뒤에 지급함
"""
import asyncio
import time
from typing import List, Optional, Set, Tuple

import discord

from utils import guild_settings
from utils.errors import DISCORD_ERRORS
from utils.logging_config import get_logger
from utils.usage_db import db

logger = get_logger('입장 역할')

MAX_ROLES = 5
# 2단계 인증이 걸리는 관리 권한. 이 권한이 든 역할은 자동으로 주지 않음
ELEVATED = discord.Permissions.elevated().value
PENDING_KEEP = 30 * 86400

# 지급할 수 없는 이유별 목록 표시와 안내 문구
REASONS = {
    'managed': ("연동 역할", "{name} 역할은 봇이나 연동 서비스 전용이라 지급할 수 없습니다."),
    'above': ("몽실봇 역할보다 위", "{name} 역할이 몽실봇 역할보다 위에 있어 지급할 수 없습니다.\n"
                              "서버 설정에서 몽실봇 역할을 더 위로 옮기면 지급할 수 있습니다."),
    'elevated': ("관리 권한 있음", "{name} 역할에는 관리 권한이 있어 입장 역할로 쓸 수 없습니다."),
}

db.executescript("""
CREATE TABLE IF NOT EXISTS join_pending (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);
""")

# 규칙 동의를 기다리는 멤버. 멤버 정보가 바뀔 때마다 확인하므로 메모리에 올려 둠
_waiting: Set[Tuple[int, int]] = {(r['guild_id'], r['user_id']) for r in db.execute("SELECT guild_id, user_id FROM join_pending")}
_warned: Set[int] = set()
# 디스코드 장애로 지급이나 조회에 실패한 서버. retry_failed가 다시 확인
_failed: Set[int] = set()


def problem(role: discord.Role) -> Optional[str]:
    """지급할 수 없는 이유. REASONS의 키"""
    if role.is_default() or role.managed:
        return 'managed'
    if role >= role.guild.me.top_role:
        return 'above'
    if role.permissions.value & ELEVATED:
        return 'elevated'
    return None


def label(guild: discord.Guild, ids: List[int]) -> str:
    names = [r.name for r in map(guild.get_role, ids) if r]
    return "입장 역할: " + (", ".join(names) if names else "없음")


def review(guild: discord.Guild, ids: List[int], member: Optional[discord.Member]) -> Tuple[List[int], Optional[str]]:
    """저장할 역할 목록과 저장할 수 없을 때의 안내 문구. 새로 넣는 역할만 검사하고, 서버 소유자는 member를 None으로 넘김"""
    current = guild_settings.get(guild.id, 'join_roles')
    ids = list(dict.fromkeys(ids))
    if len(ids) > MAX_ROLES:
        return [], f"입장 역할은 {MAX_ROLES}개까지 선택할 수 있습니다."
    added = [i for i in ids if i not in current]
    for rid in added:
        role = guild.get_role(rid)
        if role is None:
            return [], "삭제됐거나 선택할 수 없는 역할입니다.\n역할 목록을 다시 불러오면 선택할 수 있는 역할만 보입니다."
        why = problem(role)
        if why:
            return [], REASONS[why][1].format(name=role.name)
        if member is not None and member.id != guild.owner_id:
            if not member.guild_permissions.manage_roles:
                return [], "역할 관리 권한이 있는 멤버만 입장 역할을 추가할 수 있습니다."
            if role >= member.top_role:
                return [], f"{role.name} 역할이 내 역할보다 위에 있습니다.\n내 역할보다 아래에 있는 역할만 선택할 수 있습니다."
    if added and not guild.me.guild_permissions.manage_roles:
        return [], "몽실봇에 역할 관리 권한이 없습니다.\n몽실봇 역할에 역할 관리 권한을 주면 입장 역할을 추가할 수 있습니다."
    # 고른 순서와 상관없이 같은 목록이면 같은 값이 되게 서버의 역할 순서로 저장
    order = {r.id: -r.position for r in guild.roles}
    return sorted(ids, key=lambda i: order.get(i, 0)), None


def _hold(guild_id: int, user_id: int) -> None:
    _waiting.add((guild_id, user_id))
    db.execute("INSERT OR REPLACE INTO join_pending VALUES (?, ?, ?)", (guild_id, user_id, int(time.time())))


def _release(guild_id: int, user_id: int) -> None:
    if (guild_id, user_id) in _waiting:
        _waiting.discard((guild_id, user_id))
        db.execute("DELETE FROM join_pending WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))


async def give(member: discord.Member) -> None:
    guild = member.guild
    roles = [r for r in map(guild.get_role, guild_settings.get(guild.id, 'join_roles')) if r and not problem(r)]
    # 거절될 요청은 보내지 않음. 403이 쌓이면 디스코드가 봇 IP를 막음
    if not roles or not guild.me.guild_permissions.manage_roles:
        return
    try:
        await member.add_roles(*roles, reason="입장 역할")
    except discord.NotFound:
        pass
    except DISCORD_ERRORS as e:
        if getattr(e, 'status', 500) >= 500:
            _hold(guild.id, member.id)
            _failed.add(guild.id)
        if guild.id not in _warned:
            _warned.add(guild.id)
            logger.warning(f"입장 역할 지급 실패: {guild.id} {type(e).__name__}: {e}")


async def joined(member: discord.Member) -> None:
    if member.bot or not guild_settings.get(member.guild.id, 'join_roles'):
        return
    if member.pending:
        _hold(member.guild.id, member.id)
    else:
        await give(member)


async def updated(before: discord.Member, after: discord.Member) -> None:
    if after.pending or after.bot:
        return
    if (after.guild.id, after.id) in _waiting or before.pending:
        _release(after.guild.id, after.id)
        await give(after)


def left(guild_id: int, user_id: int) -> None:
    _release(guild_id, user_id)


def role_deleted(role: discord.Role) -> None:
    ids = guild_settings.get(role.guild.id, 'join_roles')
    if role.id in ids and guild_settings.put(role.guild.id, 'join_roles', [i for i in ids if i != role.id]):
        guild_settings.log(role.guild.id, f"입장 역할: {role.name} 역할이 삭제돼 뺌", source='bot')


def expire() -> None:
    db.execute("DELETE FROM join_pending WHERE ts < ?", (int(time.time()) - PENDING_KEEP,))
    _waiting.intersection_update({(r['guild_id'], r['user_id']) for r in db.execute("SELECT guild_id, user_id FROM join_pending")})


async def recheck(guild: discord.Guild) -> None:
    """캐시에 없는 멤버는 on_member_update가 불리지 않아, 서버가 열릴 때마다 기다리는 멤버를 캐시에 올리고 그사이 동의한 멤버에게 지급"""
    user_ids = [u for g, u in _waiting if g == guild.id]
    for i in range(0, len(user_ids), 100):
        part = user_ids[i:i + 100]
        try:
            found = {m.id: m for m in await guild.query_members(user_ids=part, limit=100, cache=True)}
        except (asyncio.TimeoutError, discord.DiscordException) as e:
            logger.warning(f"동의 대기 멤버 조회 실패: {guild.id} {type(e).__name__}: {e}")
            _failed.add(guild.id)
            continue
        for user_id in part:
            member = found.get(user_id)
            if (guild.id, user_id) not in _waiting or (member and member.pending):
                continue
            _release(guild.id, user_id)
            if member:
                await give(member)


async def retry_failed(client: discord.Client) -> None:
    guild_ids = list(_failed)
    _failed.clear()
    for guild_id in guild_ids:
        guild = client.get_guild(guild_id)
        # 닫힌 서버는 다시 열릴 때 recheck가 불림
        if guild and not guild.unavailable:
            await recheck(guild)
