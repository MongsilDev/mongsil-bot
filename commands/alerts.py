"""
서버 알림. 공식 소식 6개 분류와 매일 이터컷을 서버가 지정한 채널에 올림. 입퇴장은 members.py
"""
import asyncio
import logging
import time
from datetime import datetime
from typing import Callable, Optional, Set
from zoneinfo import ZoneInfo

import discord
from discord import ui
from discord.ext import commands, tasks

from client import ERClient
from utils import guild_settings, visual
from utils.api_client import api_client
from utils.emojis import EMOJIS
from utils.logging_config import get_logger

logger = get_logger('알림')

KST = ZoneInfo('Asia/Seoul')
NEWS = 'https://playeternalreturn.com/api/v1/posts/news?category={}&page=1&hl=ko-KR'
ARTICLE = 'https://playeternalreturn.com/posts/news/{}?hl=ko-KR'
# 공지가 늦게 수정돼도 오래된 글은 알리지 않음
RECENT = 3 * 86400
# 보내지 못한 서버에 다시 시도하는 횟수. 새 글은 5분마다, 이터컷은 1분마다 한 번
MAX_TRIES = 12


def hour_label(hour: int) -> str:
    return f"{'오전' if hour < 12 else '오후'} {hour % 12 or (12 if hour else 0)}시"


def channel_ok(channel, attach: bool) -> list:
    """알림 채널에서 몽실봇에 없는 권한 이름"""
    perms = channel.permissions_for(channel.guild.me)
    need = [('채널 보기', perms.view_channel), ('메시지 보내기', perms.send_messages)]
    if attach:
        need.append(('파일 첨부', perms.attach_files))
    return [name for name, ok in need if not ok]


def _title(article: dict) -> str:
    i18n = article['i18ns'].get('ko_KR') or next(iter(article['i18ns'].values()))
    return i18n['title'].strip()


def _recent(article: dict) -> bool:
    try:
        created = datetime.fromisoformat(article['created_at'].replace('Z', '+00:00'))
    except (KeyError, ValueError):
        return True
    return time.time() - created.timestamp() < RECENT


def news_layout(article: dict, name: str, emoji: str) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    children = [ui.TextDisplay(f"### {_title(article)}")]
    if article.get('thumbnail_url'):
        children.append(ui.MediaGallery(discord.MediaGalleryItem(article['thumbnail_url'])))
    view.add_item(ui.Container(*children, accent_colour=visual.colour('season')))
    view.add_item(ui.ActionRow(ui.Button(style=discord.ButtonStyle.link, label=name, emoji=emoji,
                                         url=article.get('url') or ARTICLE.format(article['id']))))
    return view


class Alerts(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client
        self._cut_view = None
        self._failures: dict = {}
        self._cut_key = None
        self._cut_tries: dict = {}
        self.watch_news.start()
        self.daily_cut.start()

    def cog_unload(self):
        self.watch_news.cancel()
        self.daily_cut.cancel()

    def turn_off(self, guild_id: int, key: str, reason: str):
        guild_settings.put(guild_id, key, 0)
        guild_settings.log(guild_id, f"{guild_settings.off_text(key)}, {reason}", source='bot')
        logger.warning(f"알림 끔: {guild_id} {key} {reason}")

    async def deliver(self, key: str, make: Callable[[], ui.LayoutView], only: Set[int],
                      mark: Callable[[int, bool], bool]) -> int:
        """아직 받지 못한 서버(only)에 보냄. 재시작해도 이어 보내고 두 번 보내지 않게 서버마다 전송 직전에 mark(서버, True)로
        저장하고, 일시 오류로 실패하면 mark(서버, False)로 되돌림. 실패하고 건너뛴 서버 수를 반환"""
        targets = [(g, c) for g, c in guild_settings.guilds_with(key) if g in only]
        sent = failed = skipped = 0
        for guild_id, channel_id in targets:
            guild = self.client.get_guild(guild_id)
            # 몽실봇이 나간 서버
            if guild is None:
                continue
            # 기동 직후나 디스코드 장애 때는 채널 정보가 없어 삭제로 오판하지 않게 건너뜀
            if guild.unavailable:
                skipped += 1
                continue
            if not mark(guild_id, True):
                # 다음 서버의 저장이 성공해도 보낸 서버로 남지 않게 되돌림
                mark(guild_id, False)
                failed += 1
                continue
            if await self.post(guild, channel_id, key, make):
                sent += 1
            else:
                failed += 1
                # 채널이 없거나 권한이 없으면 post가 알림을 꺼서 다시 보내지 않음
                if guild_settings.get(guild_id, key):
                    mark(guild_id, False)
            await asyncio.sleep(0.2)
        if targets:
            logger.info(f"알림 전송 {key}: 보냄 {sent}, 실패 {failed}, 건너뜀 {skipped}")
        return failed + skipped

    async def post(self, guild: discord.Guild, channel_id: int, key: str, make: Callable[[], ui.LayoutView],
                   mentions: Optional[discord.AllowedMentions] = None) -> bool:
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            self.turn_off(guild.id, key, "채널 삭제됨")
            return False
        view = make()
        try:
            await channel.send(view=view, files=visual.files_of(view), allowed_mentions=mentions)
            return True
        except discord.Forbidden:
            self.turn_off(guild.id, key, "채널 권한 없음")
        except Exception as e:
            logger.warning(f"알림 전송 실패: {guild.id} {key} {type(e).__name__}: {e}")
        return False

    def note_failure(self, name: str, e: Exception):
        """연속 6번 실패하면 ERROR로 올려 Sentry에 남김. 공식 사이트 형식이 바뀐 경우 등"""
        count = self._failures.get(name, 0) + 1
        self._failures[name] = count
        level = logging.ERROR if count == 6 else logging.WARNING
        logger.log(level, f"{name} 실패 {count}회 연속: {type(e).__name__}: {e}")

    @tasks.loop(minutes=5)
    async def watch_news(self):
        for key, path, name in guild_settings.NEWS:
            try:
                await self.check_category(key, path, name)
                self._failures[name] = 0
            except Exception as e:
                self.note_failure(name, e)
        try:
            await self.send_queue()
            self._failures['새 글 전송'] = 0
        except Exception as e:
            self.note_failure('새 글 전송', e)

    async def check_category(self, key: str, path: str, name: str):
        articles = (await api_client.get(NEWS.format(path), use_cache=False))['articles']
        ids = [a['id'] for a in articles]
        # 패치노트는 분류를 나누기 전 기록을 이어 써서 배포 직후 지난 글을 다시 보내지 않음
        state_key = 'seen_patches' if key == 'alert_patch' else f'seen_{path}'
        seen = guild_settings.state(state_key)
        # 처음 켤 때 이미 게시된 글은 확인한 것으로 기록
        if seen is None:
            guild_settings.set_state(state_key, ids)
            return
        new = [a for a in articles if a['id'] not in seen]
        if not new:
            return
        queue = guild_settings.state('news_queue', [])
        queued = {(q['key'], q['article']['id']) for q in queue}
        guilds = [g for g, _ in guild_settings.guilds_with(key)]
        for article in sorted(new, key=lambda a: a['id']):
            try:
                # 제목이 빈 글은 공식 사이트 첫 화면으로 넘어감
                if not guilds or (key, article['id']) in queued or not _recent(article) or not _title(article):
                    continue
                logger.info(f"{name} 알림 시작: {_title(article)}")
            except Exception as e:
                # 형식이 다른 글은 빼고 함께 올라온 글은 그대로 보냄
                logger.error(f"{name} 글을 읽지 못해 알림에서 뺌: {article['id']} {type(e).__name__}: {e}")
                continue
            kept = {k: article[k] for k in ('id', 'i18ns', 'thumbnail_url', 'url') if k in article}
            queue.append({'key': key, 'name': name, 'article': kept, 'guilds': guilds, 'tries': 0})
        # 저장 사이에 종료돼도 글이 빠지지 않게 보낼 목록을 먼저 저장
        if guild_settings.set_state('news_queue', queue):
            guild_settings.set_state(state_key, (ids + [i for i in seen if i not in ids])[:60])

    async def send_queue(self):
        """보낼 목록에 남은 서버에 새 글을 보냄. 재시작이나 일시 오류로 못 보낸 서버는 다음 회차에 이어서 보냄"""
        queue = guild_settings.state('news_queue', [])
        for item in list(queue):
            key, name = item['key'], item['name']

            def mark(guild_id: int, done: bool) -> bool:
                left = [g for g in item['guilds'] if g != guild_id]
                item['guilds'] = left if done else left + [guild_id]
                return guild_settings.set_state('news_queue', queue)

            emoji = EMOJIS['patch_note'] if key == 'alert_patch' else EMOJIS['web']
            try:
                remaining = await self.deliver(key, lambda: news_layout(item['article'], name, emoji), set(item['guilds']), mark)
            except Exception as e:
                logger.error(f"{name} 알림 전송 중단: {item['article']['id']} {type(e).__name__}: {e}")
                remaining = len(item['guilds'])
            item['tries'] += 1
            if not remaining or item['tries'] >= MAX_TRIES:
                if remaining:
                    logger.error(f"{name} 알림을 {remaining}개 서버에 보내지 못하고 끝냄: {item['article']['id']}")
                queue.remove(item)
            guild_settings.set_state('news_queue', queue)

    async def cut_view(self) -> Optional[ui.LayoutView]:
        """labs 정각 회차 결과로 만든 카드. 이번 정각 값이 없으면 10분까지 None으로 다시 기다리고, 그 뒤에는 직전 값으로 보냄"""
        from commands.rating import create_rating_layout
        from commands.season import get_ranked_season
        from utils import labs_cut
        season = await get_ranked_season()
        if not season:
            return None
        season_id, season_name = season
        data = labs_cut.cut(season_id)
        now = time.time()
        # 1분마다 불리므로 50분에 한 번만 남음
        if not data and 3000 <= now % 3600 < 3060:
            logger.error(f"매일 이터컷: 시즌 {season_id} 컷 정보가 50분째 없어 이번 시각에 보내지 못함")
        if not data or (data.get('updatedAt', 0) < now - now % 3600 and now % 3600 < 600):
            return None
        return create_rating_layout(data, season_name, season_id, top=labs_cut.top(season_id))

    @tasks.loop(minutes=1)
    async def daily_cut(self):
        try:
            await self.post_daily_cut()
        except Exception as e:
            self.note_failure('매일 이터컷', e)

    async def post_daily_cut(self):
        subs = guild_settings.guilds_with('alert_cut')
        if not subs:
            return
        now = datetime.now(KST)
        today = now.date().isoformat()
        posted = guild_settings.state('cut_posted', {})
        due = {gid for gid, _ in subs if guild_settings.get(gid, 'cut_hour') == now.hour and posted.get(str(gid)) != today
               and self._cut_tries.get(gid) != (today, MAX_TRIES)}
        if not due:
            return
        # 같은 시각 서버들은 같은 카드를 받음
        if self._cut_key != (today, now.hour) or self._cut_view is None:
            first = self._cut_key != (today, now.hour)
            self._cut_view, self._cut_key = await self.cut_view(), (today, now.hour)
            if self._cut_view is None:
                if first:
                    logger.info(f"매일 이터컷 {now.hour}시: 컷 정보가 없어 다음 분에 다시 시도")
                return
        view = self._cut_view

        def mark(guild_id: int, done: bool) -> bool:
            if done:
                posted[str(guild_id)] = today
            else:
                posted.pop(str(guild_id), None)
            return guild_settings.set_state('cut_posted', posted)

        for gid in due:
            day, tries = self._cut_tries.get(gid, (today, 0))
            self._cut_tries[gid] = (today, tries + 1 if day == today else 1)
        await self.deliver('alert_cut', lambda: view, due, mark)
        self._failures['매일 이터컷'] = 0

    @watch_news.before_loop
    @daily_cut.before_loop
    async def _before(self):
        await self.client.wait_until_ready()


async def setup(client: ERClient):
    await client.add_cog(Alerts(client))
