import asyncio
import signal

import discord
from discord.ext import commands, tasks
from discord import app_commands
from typing import Optional
from datetime import datetime, timedelta
import math
import os
import time

from utils.config import config
from utils.errors import DISCORD_ERRORS, ServiceDownError
from utils.layouts import create_error_layout, elapsed_ms
from utils.logging_config import get_logger
from utils.api_client import api_client
from utils.character_names import refresh_character_names
from utils import app_emojis, guild_settings, join_roles, loop_watch
from utils.log_retention import prune_log
from utils.usage_db import KEEP_SECONDS, TIMING_COLS, prune, record_command, record_guild_event

logger = get_logger(__name__)


class ERClient(commands.Bot):
    def __init__(self, intents: discord.Intents):
        # 게임 닉네임이나 공식 사이트 제목에 섞인 멘션이 알림을 보내지 않게 allowed_mentions 기본값을 none으로 지정
        super().__init__(command_prefix="!", intents=intents, activity=discord.Game(name="이터널 리턴"),
                         allowed_mentions=discord.AllowedMentions.none(), chunk_guilds_at_startup=False)

        # data 디렉토리 생성
        os.makedirs("data", exist_ok=True)

        self.api_client = api_client
        self.start_time = None  # main.py에서 설정됨
        self._search_state = (0.0, True)
        self.dashboard = None

        # 이름만 on_tree_error인 메서드는 아무 데도 연결되지 않는다. 명시적으로 바인딩해야 동작.
        self.tree.on_error = self.on_tree_error
        self.tree.interaction_check = self.command_channel_check

    @property
    def uptime(self) -> Optional[timedelta]:
        """봇의 업타임을 반환합니다."""
        if self.start_time is None:
            return None
        return datetime.now() - self.start_time

    async def get_user_nickname(self, nickname: str) -> Optional[str]:
        """닉네임으로 유저 UID를 조회합니다.

        None은 '없는 닉네임'만 의미한다. API 장애는 예외로 전파해
        '닉네임을 확인해주세요'라고 잘못 안내하지 않게 한다.
        """
        url = f"{config.api_url}/user/nickname"
        params = {'query': nickname}
        # 닉네임-uid 매핑은 사실상 불변이라 길게 캐시
        response = await self.api_client.get(url, params=params, ttl=86400)

        if response and response.get('code') == 200:
            user_data = response.get('user')
            if user_data:
                # API 문서와 실제 응답의 필드명 차이 대응
                for field in ('userNum', 'userId', 'uid'):
                    if field in user_data:
                        return user_data[field]

        # code 200인데 user가 없는 응답까지 24시간 캐시하면
        # 신규 생성이나 개명 직후 유저가 하루 동안 조회 불가가 된다
        self.api_client.uncache(url, params=params)
        if not await self._nickname_search_alive():
            raise ServiceDownError("닉네임 검색 중단",
                           "지금은 게임 점검이나 장애로 닉네임을 검색할 수 없습니다.\n잠시 후 다시 시도해주세요.")
        return None

    async def renew_uid(self, nickname: str, old: Optional[str] = None) -> Optional[str]:
        """캐시한 uid가 무효일 때 닉네임을 다시 검색. old가 없으면 캐시한 uid와 비교하고, 바뀌지 않았으면 None"""
        old = old or await self.get_user_nickname(nickname)
        self.api_client.uncache(f"{config.api_url}/user/nickname", params={'query': nickname})
        fresh = await self.get_user_nickname(nickname)
        return fresh if fresh != old else None

    async def _nickname_search_alive(self) -> bool:
        """랭킹 1~3위 닉네임이 모두 검색되지 않으면 점검 등으로 검색 자체가 멈춘 상태. 순위표에는 바꾸기 전 닉네임이 남기도 함. 1분 캐시"""
        checked_at, alive = self._search_state
        if time.monotonic() - checked_at < 60:
            return alive
        alive = True
        try:
            from commands.season import get_ranked_season
            from utils import labs_cut
            season = await get_ranked_season()
            top = labs_cut.top(season[0]) if season else None
            for row in (top or [])[:3]:
                probe = await self.api_client.get(f"{config.api_url}/user/nickname",
                                                  params={'query': row['nickname']})
                alive = bool(probe and probe.get('code') == 200)
                if alive:
                    break
        except Exception as e:
            logger.warning(f"닉네임 검색 상태 확인 실패: {type(e).__name__}: {e}")
        self._search_state = (time.monotonic(), alive)
        if not alive:
            logger.warning("닉네임 검색이 랭킹 1~3위도 찾지 못함. 점검이나 장애로 판단")
        return alive

    async def setup_hook(self) -> None:
        for module in [
            "commands.season",
            "commands.concurrent",
            "commands.playtime",
            "commands.dog",
            "commands.cat",
            "commands.ranking",
            "commands.settings",
            "commands.info",
            "commands.rank",
            "commands.rating",
            "commands.recap",
            "commands.character",
            "commands.account",
            "commands.alerts",
            "commands.results",
            "commands.members",
            "commands.tournament",
        ]:
            await self.load_extension(module)

        loop_watch.start()
        # supervisord는 SIGTERM으로 멈춤. 처리하지 않으면 close와 cog_unload 저장이 실행되지 않음
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: asyncio.create_task(self.close()))
        await app_emojis.load(self)
        self.refresh_names.start()
        self.prune_invites.start()
        self.prune_records.start()

        if os.getenv('DASHBOARD_URL') and os.getenv('DASHBOARD_CLIENT_SECRET'):
            # 대시보드 설정 오류로 봇까지 종료되지 않게 여기서 예외를 처리
            try:
                from web.server import start_dashboard
                self.dashboard = await start_dashboard(self)
            except Exception:
                logger.error("대시보드 시작 실패", exc_info=True)
        else:
            logger.info("대시보드 시작 안 함 (DASHBOARD_URL, DASHBOARD_CLIENT_SECRET 필요)")

        # 커맨드 동기화는 SYNC_COMMANDS=1 환경변수가 설정된 경우에만 수행
        # 매 재시작마다 sync하면 Discord rate limit에 걸려 연결 끊김/재연결 반복 발생
        if os.getenv('SYNC_COMMANDS') == '1':
            await self.tree.sync()
            logger.info("슬래시 커맨드 동기화 완료")
        else:
            logger.info("슬래시 커맨드 동기화 건너뜀 (SYNC_COMMANDS=1로 설정하면 동기화)")

    @tasks.loop(hours=1)
    async def prune_invites(self):
        for guild_id, days in guild_settings.guilds_with('invite_days'):
            guild = self.get_guild(guild_id)
            if guild is None:
                continue
            cutoff = discord.utils.utcnow() - timedelta(days=days)
            try:
                for invite in await guild.invites():
                    if invite.created_at and invite.created_at < cutoff:
                        await invite.delete(reason=f"만든 지 {days}일 지난 초대 링크 정리")
                        logger.info(f"오래된 초대 삭제: {guild_id} {invite.created_at:%Y-%m-%d}")
            except discord.Forbidden:
                guild_settings.put(guild_id, 'invite_days', 0)
                guild_settings.log(guild_id, "초대 링크 정리: 끔, 서버 관리 권한 없음", source='bot')
                logger.warning(f"초대 정리 권한 없음, 끔: {guild_id}")
            except DISCORD_ERRORS as e:
                logger.warning(f"초대 정리 실패: {guild_id} {type(e).__name__}: {e}")

    @prune_invites.before_loop
    async def _before_prune_invites(self):
        await self.wait_until_ready()

    @tasks.loop(hours=24)
    async def prune_records(self):
        prune()
        join_roles.expire()
        await asyncio.to_thread(prune_log, KEEP_SECONDS)

    @prune_records.before_loop
    async def _before_prune_records(self):
        await self.wait_until_ready()

    @tasks.loop(hours=24)
    async def refresh_names(self):
        """시즌 중 추가되는 신규 실험체 이름 반영"""
        named = await refresh_character_names()
        synced = await app_emojis.sync_characters(self)
        # 실패하면 하루를 기다리지 않고 1시간 뒤 다시 시도
        self.refresh_names.change_interval(hours=24 if named and synced else 1)

    async def command_channel_check(self, interaction: discord.Interaction) -> bool:
        """서버가 지정한 채널 밖의 명령을 차단. 서버 관리 권한이 있으면 모든 채널에서 사용 가능"""
        interaction.extras['recv_ms'] = elapsed_ms(interaction)
        if interaction.type is not discord.InteractionType.application_command or interaction.guild_id is None:
            return True
        channel = interaction.channel
        channel_id = channel.parent_id if isinstance(channel, discord.Thread) else interaction.channel_id
        if interaction.data.get('name') == '결과알림':
            # 관리자가 따로 켠 채널에서만 동작
            return True
        allowed = guild_settings.command_channels(interaction.guild_id)
        # 지정한 채널이 모두 삭제된 서버에서는 제한하지 않음
        guild = self.get_guild(interaction.guild_id)
        if guild and not guild.unavailable:
            allowed = [c for c in allowed if guild.get_channel(c)]
        if not allowed or channel_id in allowed or interaction.permissions.manage_guild:
            return True
        where = ", ".join(f"<#{c}>" for c in allowed[:5]) + (f" 외 {len(allowed) - 5}개" if len(allowed) > 5 else "")
        try:
            await interaction.response.send_message(
                view=create_error_layout(f"명령어는 {where} 채널에서 써주세요."), ephemeral=True)
        except DISCORD_ERRORS as e:
            logger.warning(f"채널 제한 안내 전송 실패: {e}")
        record_command(interaction.guild_id, interaction.user.id, interaction.data.get('name', ''), 'user', 0)
        return False

    async def on_disconnect(self):
        """봇이 연결이 끊어졌을 때 호출됩니다."""
        # 대부분 곧바로 RESUME되는 일시 끊김
        logger.info("연결 끊김")

    async def on_resumed(self):
        """봇이 재연결되었을 때 호출됩니다."""
        logger.info("재연결")

    async def on_guild_join(self, guild):
        """봇이 새 서버에 참가했을 때 호출됩니다."""
        logger.info(f"서버 참가: {guild.id}, 멤버 {guild.member_count}명")
        record_guild_event(guild.id, guild.name, guild.member_count, 'join')

    async def on_guild_remove(self, guild):
        """봇이 서버에서 제거되었을 때 호출됩니다."""
        logger.info(f"서버 제거: {guild.id}")
        record_guild_event(guild.id, guild.name, guild.member_count, 'leave')

    async def on_app_command_completion(self, interaction: discord.Interaction, command):
        # handle_errors가 잡은 실패도 여기로 온다. 상태는 extras에 표시됨
        extras = interaction.extras
        record_command(interaction.guild_id, interaction.user.id, command.qualified_name,
                       extras.get('status', 'ok'), elapsed_ms(interaction),
                       **{c: extras.get(c) for c in TIMING_COLS})

    async def on_interaction(self, interaction: discord.Interaction):
        """재시작 전에 올려 받을 뷰가 없는 버튼용 안내"""
        if interaction.type is not discord.InteractionType.component or interaction.response.is_done():
            return
        store, custom_id = self._connection._view_store, interaction.data['custom_id']
        key, message_id = (interaction.data['component_type'], custom_id), interaction.message and interaction.message.id
        if any(key in store._views.get(i, {}) for i in (message_id, None)) or any(p.fullmatch(custom_id) for p in store._dynamic_items):
            return
        try:
            await interaction.response.send_message(
                view=create_error_layout("버튼을 쓸 수 있는 시간이 지났습니다.\n명령어를 다시 입력해주세요."), ephemeral=True)
        except (discord.InteractionResponded, *DISCORD_ERRORS) as e:
            logger.debug(f"만료된 버튼 안내 생략: {type(e).__name__}")

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        error_message = "명령어 실행 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."

        if isinstance(error, app_commands.NoPrivateMessage):
            error_message = "이 명령어는 서버 안에서만 쓸 수 있습니다."
        # CommandOnCooldown은 CheckFailure의 하위 클래스라 먼저 확인
        elif isinstance(error, app_commands.CommandOnCooldown):
            error_message = f"명령어를 너무 자주 사용했습니다.\n<t:{math.ceil(time.time() + error.retry_after)}:R>에 다시 시도해주세요."
        elif isinstance(error, app_commands.CheckFailure):
            error_message = "서버 관리 권한이 있는 멤버만 쓸 수 있습니다."

        # 권한/쿨다운은 예상된 유저 조건이라 WARNING (Sentry는 ERROR 이상만 수집)
        blocked = isinstance(error, (app_commands.CheckFailure, app_commands.CommandOnCooldown))
        if blocked:
            logger.warning(f"명령어 차단: {error}")
        else:
            logger.error(f"명령어 실행 오류: {error}", exc_info=True)

        if interaction.command:
            record_command(interaction.guild_id, interaction.user.id, interaction.command.qualified_name,
                           'user' if blocked else 'error', elapsed_ms(interaction))

        try:
            layout = create_error_layout(error_message)
            if not interaction.response.is_done():
                await interaction.response.send_message(view=layout, ephemeral=True)
            else:
                await interaction.followup.send(view=layout, ephemeral=True)
        except discord.NotFound:
            logger.debug("에러 응답 전송 생략: 만료된 인터랙션")
        except DISCORD_ERRORS as e:
            logger.warning(f"에러 응답 전송 실패: {type(e).__name__}: {e}")

    async def close(self):
        """봇 종료 시 리소스를 정리합니다."""
        try:
            if self.dashboard:
                await self.dashboard.cleanup()
            await self.api_client.close()
            logger.info("리소스 정리 완료")
        except Exception as e:
            logger.error(f"리소스 정리 실패: {e}")
        finally:
            await super().close()
