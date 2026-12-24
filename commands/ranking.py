import asyncio
import time
import discord
from discord.ext import commands
from discord import app_commands, ui
from typing import List, Dict, NamedTuple, Optional, Tuple
from client import ERClient
from commands import account
from commands.season import fresh_season, get_ranked_season, get_season_info
import math

from utils.config import config
from utils.layouts import create_error_layout, send_card, CooldownLayoutView
from utils.errors import NotFoundError, ServiceDownError, handle_errors
from utils.logging_config import get_logger
from utils.rank_helpers import RANKING_SERVER, SERVER_NAMES, fetch_user_rank, fetch_user_stats_solo, fetch_ranking_data, tier_and_place
from utils.tier_system import TierSystem
from utils import accounts, app_emojis, cards, rank_history, visual

logger = get_logger('랭킹')

RANKS_PER_PAGE = 10
TOTAL_RANKS = 1000

# 24시간 전 목록에 없다가 그 목록 인원 안으로 들어온 유저
NEW_ENTRY = 1000

class RankUser(NamedTuple):
    """랭킹 유저 정보를 저장하는 네임드 튜플"""
    rank: int
    nickname: str
    mmr: int
    games: int = 0
    wins: int = 0
    avg_rank: float = 0.0
    top_character: int = 0
    change: Optional[int] = None


def rank_change(before: Optional[Dict[str, int]], nickname: str, rank: int) -> Optional[int]:
    """24시간 순위 변동. 기록은 상위 100명뿐이라 그 아래에서 기록이 없으면 None"""
    if before and nickname in before:
        return before[nickname] - rank
    return NEW_ENTRY if before and rank <= len(before) else None


def format_change(change: Optional[int]) -> str:
    if change is None or change == 0:
        return ""
    if change == NEW_ENTRY:
        return "신규"
    return f"▲{change}" if change > 0 else f"▼{-change}"


def format_user_text(u: RankUser, highlight: bool = False) -> str:
    """개별 유저 텍스트를 포맷합니다."""
    face = app_emojis.character(u.top_character) if u.top_character else ""
    line = f"`{u.rank:>3}` {face + ' ' if face else ''}**{u.nickname}**  {u.mmr:,} RP"
    # 변동은 첫 줄 끝에 둬 둘째 줄 시작 위치를 맞춤
    if change := format_change(u.change):
        line += f"  {change}"
    detail = []
    # games 0은 통계 조회 실패
    if u.games > 0:
        detail += [f"{u.games}게임", f"승률 {visual.fixed(u.wins / u.games * 100)}%", f"평균 순위 {visual.fixed(u.avg_rank, 1)}위"]
    if detail:
        line += "\n-# " + " | ".join(detail)
    if highlight:
        line = "\n".join(f"> {part}" for part in line.split("\n"))
    return line


class GuildUser(NamedTuple):
    """등록 멤버 한 명의 순위 정보"""
    member: str
    user: RankUser
    tier: str
    place: str


# 두 줄짜리 행이라 8명을 넘기면 PC에서 이미지가 줄어듦
GUILD_PER_PAGE = 8
KEPT_IMAGES = 6


def standing(user: RankUser, tier: str, member: str = '', place: str = '') -> cards.Standing:
    return cards.Standing(user.rank, user.nickname, user.mmr, user.games, user.wins, user.avg_rank, TierSystem.get_tier_icon(tier),
                          format_change(user.change), member, place)


async def draw(title: str, notes: List[str], rows: List[cards.Standing], codes: List[int], lead: int, mark: bool = False,
               tiers: bool = False) -> Optional[bytes]:
    """순위 이미지. 크게 넣는 lead번째 유저만 가장 많이 쓴 스킨으로 그림"""
    async def nothing():
        return None

    skin = (await cards.player_skins(rows[lead].name)).get(codes[lead]) if codes[lead] else None
    art, *faces = await asyncio.gather(*(get(code, skin if i == lead else None) if code else nothing() for get, i, code in
                                         [(cards.character_art, lead, codes[lead]), *((cards.character_face, i, c) for i, c in enumerate(codes))]))
    return await cards.render(cards.ranking_card, title, notes, [r._replace(face=f) for r, f in zip(rows, faces)], lead, art, mark, tiers)


# 1,000명의 전적은 게임 API 호출 2,000번이라 카드와 유저가 달라도 함께 씀
STATS_TTL = 600
_stats: Dict[Tuple[int, str], Tuple[float, Dict]] = {}
# 카드를 여러 개 열어도 한 사람은 1초에 한 번만 넘김
_clicks: Dict[int, float] = {}

_guild_ranking_cache: Dict[tuple, tuple] = {}
_guild_ranking_running: Dict[tuple, asyncio.Task] = {}


async def guild_ranking(client: ERClient, guild: discord.Guild, season_id: int) -> Tuple[List[GuildUser], bool]:
    """/계정으로 등록한 이 서버 멤버의 RP 순. 버튼 반복에 대비해 서버별 5분 캐시, 계산 중이면 그 결과를 같이 기다림"""
    key = (guild.id, season_id)
    cached = _guild_ranking_cache.get(key)
    if cached and time.monotonic() - cached[0] < 300:
        return cached[1], True
    task = _guild_ranking_running.get(key)
    if task is None:
        task = _guild_ranking_running[key] = asyncio.create_task(_guild_ranking(client, guild, season_id))
        task.add_done_callback(lambda _: _guild_ranking_running.pop(key, None))
    rows, complete = await asyncio.shield(task)
    if complete:
        _guild_ranking_cache[key] = (time.monotonic(), rows)
    return rows, complete


async def _guild_ranking(client: ERClient, guild: discord.Guild, season_id: int) -> Tuple[List[GuildUser], bool]:
    """멤버별 순위 줄과 전원 조회 성공 여부"""
    registered = accounts.all_accounts()
    members = {}
    for i in range(0, len(registered), 100):
        # 기본 limit이 5라 100명씩 받으려면 지정해야 함
        found = await guild.query_members(user_ids=[r[0] for r in registered[i:i + 100]], limit=100, cache=False)
        members.update({m.id: m.display_name for m in found})
    limit = asyncio.Semaphore(5)

    async def load(uid: str):
        return await asyncio.gather(fetch_user_stats_solo(client, uid, season_id), fetch_user_rank(client, uid, season_id))

    async def one(user_id: int, uid: str, nickname: str):
        async with limit:
            try:
                stats, rank = await account.with_account(client, user_id, nickname, uid, load)
            except NotFoundError:
                return None
        tier, place = tier_and_place(stats, rank)
        name = (rank or {}).get('nickname') or nickname
        return GuildUser(members[user_id], RankUser(0, name, int(stats.get('mmr', 0)), **stat_fields(stats)), tier, place)

    found = await asyncio.gather(*[one(*r) for r in registered if r[0] in members], return_exceptions=True)
    failed = [r for r in found if isinstance(r, Exception)]
    rows = sorted((r for r in found if r and not isinstance(r, Exception)), key=lambda r: -r.user.mmr)
    rows = [r._replace(user=r.user._replace(rank=i)) for i, r in enumerate(rows, 1)]
    if failed:
        logger.warning(f"서버 순위 일부 조회 실패: {guild.id} {len(failed)}/{len(found)} {type(failed[0]).__name__}: {failed[0]}")
        if not rows:
            raise failed[0]
    return rows, not failed


class PaginationView(CooldownLayoutView):
    def __init__(self, client: ERClient, season_id: int, total_pages: int, first_page_users: List[RankUser], season_name: str):
        super().__init__(timeout=config.view_timeout_interactive)
        self._cooldowns = _clicks
        self.client = client
        self.season_id = season_id
        self.current_page = 1
        self.total_pages = total_pages
        self.page_cache: Dict[int, List[RankUser]] = {1: first_page_users}
        self._prefetching: Dict[int, asyncio.Task] = {}
        self.season_name = season_name
        self.highlight: Optional[str] = None
        self.guild_rows: Optional[List[GuildUser]] = None
        self.guild_complete = True
        self.guild_name = ''
        self.show_guild = False
        self.guild_page = 1
        self.image: Optional[bytes] = None
        self._images: Dict[tuple, bytes] = {}
        self._prefetch(2)

    def _prefetch(self, page: int):
        """페이지당 API 20회라 다음 페이지 선조회. 이미지도 미리 그림"""
        if 1 <= page <= self.total_pages and page not in self.page_cache and page not in self._prefetching:
            self._prefetching[page] = asyncio.create_task(self._load(page))

    async def _load(self, page: int) -> Optional[List[RankUser]]:
        users = await get_ranking_info(self.client, self.season_id, page)
        if users:
            await self._picture(page, users, None)
        return users

    async def _picture(self, page: int, users: List[RankUser], me: Optional[str]) -> Optional[bytes]:
        image = self._images.get((page, me))
        if not image:
            lead = next((i for i, u in enumerate(users) if u.nickname == me), 0)
            image = await draw(f'{SERVER_NAMES[RANKING_SERVER]} 랭킹', [self.season_name],
                               [standing(u, TierSystem.get_tier(u.mmr, u.rank)) for u in users], [u.top_character for u in users], lead, bool(me))
        # 전적 조회에 실패한 이미지는 다음에 다시 그림
        if image and all(u.games for u in users):
            if len(self._images) >= KEPT_IMAGES:
                del self._images[next(iter(self._images))]
            self._images[page, me] = image
        return image

    def _state(self) -> tuple:
        return (True, self.guild_page) if self.show_guild else (False, self.current_page, self.highlight)

    async def build(self) -> 'PaginationView':
        """현재 페이지의 이미지를 그려 레이아웃에 넣음. 그리지 못하면 글로 표시"""
        state = self._state()
        if self.show_guild:
            shown = self.guild_users()
            image = await draw(f'{self.guild_name} 순위', [self.season_name, f'등록 멤버 {len(self.guild_rows):,}명'],
                               [standing(g.user, g.tier, g.member, g.place) for g in shown], [g.user.top_character for g in shown], 0, tiers=True)
        else:
            users = self.page_cache.get(self.current_page) or []
            me = self.highlight if any(u.nickname == self.highlight for u in users) else None
            image = await self._picture(self.current_page, users, me) if users else None
        # 그리는 동안 다른 버튼을 눌렀으면 나중에 누른 쪽만 반영
        if state == self._state():
            self.image = image
            self.build_layout()
        return self

    def guild_users(self) -> List[GuildUser]:
        return (self.guild_rows or [])[(self.guild_page - 1) * GUILD_PER_PAGE:self.guild_page * GUILD_PER_PAGE]

    def build_layout(self):
        """현재 페이지 기준으로 레이아웃을 빌드합니다."""
        self.clear_items()
        visual.attached(self).clear()
        users = self.page_cache.get(self.current_page, [])
        warning = ''
        if self.show_guild and not self.guild_complete:
            warning = "일부 멤버의 전적을 불러오지 못했습니다."
        elif not self.show_guild and users and not any(u.games for u in users):
            warning = "유저별 전적을 불러오지 못했습니다."
        note = [ui.TextDisplay(f"-# {warning}")] if warning else []

        if self.image:
            self.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(self, 'ranking.webp', self.image))))
            for item in note:
                self.add_item(item)
        else:
            self.add_item(ui.Container(*(self.guild_text() if self.show_guild else self.page_text(users)), *note,
                                       accent_colour=visual.colour('ranking')))

        page, pages = self.current_page, self.total_pages
        if self.show_guild:
            page, pages = self.guild_page, math.ceil(len(self.guild_rows or []) / GUILD_PER_PAGE)
        row = ui.ActionRow()
        if pages > 1 or not self.show_guild:
            row.add_item(ui.Button(label="◀", style=discord.ButtonStyle.secondary, custom_id="prev", disabled=page == 1))
            row.add_item(ui.Button(label=f"{page}/{pages}", style=discord.ButtonStyle.secondary, disabled=True, custom_id="indicator"))
            row.add_item(ui.Button(label="▶", style=discord.ButtonStyle.secondary, custom_id="next", disabled=page == pages))
        if self.show_guild:
            row.add_item(ui.Button(label=f"{SERVER_NAMES[RANKING_SERVER]} 랭킹", style=discord.ButtonStyle.secondary, custom_id="asia"))
        else:
            row.add_item(ui.Button(label="내 순위", style=discord.ButtonStyle.primary, custom_id="find"))
            row.add_item(ui.Button(label="이 서버 순위", style=discord.ButtonStyle.secondary, custom_id="guild"))
        self.add_item(row)

    def page_text(self, users: List[RankUser]) -> List[ui.Item]:
        start = (self.current_page - 1) * RANKS_PER_PAGE + 1
        sub = [self.season_name, f"{start}~{start + (len(users) or RANKS_PER_PAGE) - 1}위"]
        return [ui.TextDisplay(f"### {SERVER_NAMES[RANKING_SERVER]} 랭킹\n-# " + " | ".join(sub)), ui.Separator(),
                *(ui.TextDisplay(format_user_text(u, u.nickname == self.highlight)) for u in users)]

    def guild_text(self) -> List[ui.Item]:
        lines = []
        for member, user, tier, place in self.guild_users():
            icon = app_emojis.tier(TierSystem.get_tier_icon(tier))
            detail = " | ".join(part for part in (discord.utils.escape_markdown(member), place) if part)
            lines.append(f"`{user.rank:>2}` {icon + ' ' if icon else ''}**{user.nickname}**  {user.mmr:,} RP\n-# {detail}")
        return [ui.TextDisplay(f"### {discord.utils.escape_markdown(self.guild_name)} 순위\n"
                               f"-# {self.season_name} | 등록 멤버 {len(self.guild_rows or []):,}명"),
                ui.Separator(), ui.TextDisplay("\n".join(lines))]

    async def _show(self, interaction: discord.Interaction):
        state = self._state()
        await self.build()
        if state == self._state():
            await interaction.edit_original_response(view=self, attachments=visual.files_of(self))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """버튼 클릭을 핸들링합니다. (1초 쿨다운 적용)"""
        if not await super().interaction_check(interaction):
            return False

        custom_id = interaction.data.get("custom_id")
        if custom_id in ("guild", "asia"):
            await self.toggle_guild(interaction, custom_id == "guild")
            return False
        if custom_id == "find":
            account = accounts.get(interaction.user.id)
            if account:
                await interaction.response.defer()
                current = await fetch_user_rank(self.client, account[0], self.season_id)
                name = (current or {}).get('nickname') or account[1]
                accounts.rename(interaction.user.id, name)
                await self.find(interaction, name)
            else:
                await interaction.response.send_modal(FindRankModal(self))
            return False
        if self.show_guild and custom_id in ("prev", "next"):
            await interaction.response.defer()
            last = math.ceil(len(self.guild_rows or []) / GUILD_PER_PAGE)
            self.guild_page = min(max(self.guild_page + (1 if custom_id == "next" else -1), 1), last)
            await self._show(interaction)
            return False
        if custom_id == "prev" and self.current_page > 1:
            target_page = self.current_page - 1
        elif custom_id == "next" and self.current_page < self.total_pages:
            target_page = self.current_page + 1
        else:
            await interaction.response.defer()
            return False

        await self.update_page(interaction, target_page)
        return False

    async def toggle_guild(self, interaction: discord.Interaction, show: bool):
        if show and interaction.guild is None:
            await interaction.response.send_message(view=create_error_layout("서버 순위는 서버 안에서만 확인할 수 있습니다."), ephemeral=True)
            return
        await interaction.response.defer()
        if show and (self.guild_rows is None or not self.guild_complete):
            try:
                self.guild_rows, self.guild_complete = await guild_ranking(self.client, interaction.guild, self.season_id)
                self.guild_name = interaction.guild.name
            except Exception as e:
                logger.error(f"서버 순위 조회 실패: {e}", exc_info=True)
                await interaction.followup.send(view=create_error_layout("서버 순위를 불러오지 못했습니다.\n잠시 후 다시 시도해주세요."), ephemeral=True)
                return
        if show and not self.guild_rows:
            self.guild_rows = None
            await interaction.followup.send(view=create_error_layout(
                f"{self.season_name} 랭크 기록이 있는 등록 멤버가 없습니다.\n/계정으로 닉네임을 등록해주세요."), ephemeral=True)
            return
        self.show_guild, self.guild_page = show, 1
        await self._show(interaction)

    async def find(self, interaction: discord.Interaction, name: str):
        if not interaction.response.is_done():
            await interaction.response.defer()
        ranking_data = await fetch_ranking_data(self.client, self.season_id)
        if ranking_data is None:
            await self._send_page_error(interaction)
            return
        index = next((i for i, r in enumerate(ranking_data[:TOTAL_RANKS]) if r.get('nickname', '').lower() == name.lower()), None)
        if index is None:
            layout = create_error_layout(
                f"'{name}' 유저는 {SERVER_NAMES[RANKING_SERVER]} 상위 {TOTAL_RANKS:,}명 안에 없습니다.\n/랭크로 전적을 확인해주세요.")
            await interaction.followup.send(view=layout, ephemeral=True)
            return
        self.highlight = ranking_data[index]['nickname']
        await self.update_page(interaction, index // RANKS_PER_PAGE + 1)

    async def update_page(self, interaction: discord.Interaction, target_page: int):
        """페이지를 업데이트합니다. 캐시에 없으면 lazy-load합니다.

        페이지 번호는 로드 성공 후에만 반영한다. 실패한 페이지를 캐시하면
        뷰 수명 동안 그 페이지가 빈 채로 고정되므로 캐시하지 않는다.
        """
        if not interaction.response.is_done():
            await interaction.response.defer()
        try:
            users = self.page_cache.get(target_page)
            if users is None:
                task = self._prefetching.pop(target_page, None)
                users = await (task or get_ranking_info(self.client, self.season_id, target_page))
                if users:
                    self.page_cache[target_page] = users

            if not users:
                await self._send_page_error(interaction)
                return

            self.current_page = target_page
            await self._show(interaction)
            self._prefetch(target_page + 1)
        except Exception as e:
            logger.error(f"랭킹 페이지 갱신 실패: {e}", exc_info=True)
            await self._send_page_error(interaction)

    async def _send_page_error(self, interaction: discord.Interaction):
        try:
            layout = create_error_layout("랭킹 페이지를 불러오지 못했습니다.\n잠시 후 다시 시도해주세요.")
            await interaction.followup.send(view=layout, ephemeral=True)
        except Exception:
            pass


class FindRankModal(ui.Modal, title="내 순위 찾기"):
    nickname = ui.TextInput(label="닉네임", max_length=20)

    def __init__(self, view: PaginationView):
        super().__init__()
        self.view = view

    @handle_errors(user_message="순위를 찾는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def on_submit(self, interaction: discord.Interaction):
        await self.view.find(interaction, self.nickname.value.strip())


def stat_fields(stats: Dict) -> Dict:
    """RankUser의 전적 항목"""
    chars = stats.get('characterStats') or []
    return {
        'games': int(stats.get('totalGames', 0)),
        'wins': int(stats.get('totalWins', 0)),
        'avg_rank': float(stats.get('averageRank', 0.0)),
        'top_character': max(chars, key=lambda c: c.get('totalGames', 0)).get('characterCode', 0) if chars else 0,
    }


async def player_stats(client: ERClient, season_id: int, nickname: str) -> Dict:
    """RankUser에 넣는 전적. 조회하지 못하면 빈 dict"""
    now = time.monotonic()
    for key in [k for k, (at, _) in _stats.items() if now - at >= STATS_TTL]:
        del _stats[key]
    if saved := _stats.get((season_id, nickname)):
        return saved[1]

    async def load(uid: Optional[str]):
        uid = uid or await client.get_user_nickname(nickname)
        return await fetch_user_stats_solo(client, uid, season_id) if uid else None

    try:
        stats = await account.with_account(client, None, nickname, None, load)
    except NotFoundError:
        stats = None
    except Exception:
        return {}
    found = stat_fields(stats) if stats else {}
    _stats[season_id, nickname] = now, found
    return found


async def get_ranking_info(client: ERClient, season_id: int, page: int = 1) -> Optional[List[RankUser]]:
    """랭킹 정보를 가져옵니다. 유저별 통계는 병렬로 조회합니다."""
    try:
        ranking_data = await fetch_ranking_data(client, season_id)
        if ranking_data is None:
            return None

        start_idx = (page - 1) * RANKS_PER_PAGE
        end_idx = min(start_idx + RANKS_PER_PAGE, len(ranking_data))
        page_data = ranking_data[start_idx:end_idx]
        before = rank_history.ranks_day_ago(season_id)

        # 10명 동시 요청이면 api_client 세마포어(10)를 독점해 다른 명령이 계속 대기
        fetch_limit = asyncio.Semaphore(5)

        async def fetch_single_user(user_data):
            """개별 유저의 통계를 가져옵니다. 실패한 유저는 기본값으로 둔다."""
            nickname = user_data.get('nickname', '')
            async with fetch_limit:
                stats = await player_stats(client, season_id, nickname) if nickname else {}
            rank = user_data.get('rank', 0)
            return RankUser(rank=rank, nickname=nickname, mmr=user_data.get('mmr', 0), change=rank_change(before, nickname, rank), **stats)

        users = await asyncio.gather(*[fetch_single_user(ud) for ud in page_data])
        return list(users)
    except Exception as e:
        logger.error(f"랭킹 처리 실패: {e}", exc_info=True)
        return None

def empty_ranking_layout(season_name: str) -> ui.LayoutView:
    """새 시즌 첫 랭크 게임이 순위표에 오르기 전"""
    view = ui.LayoutView()
    view.add_item(ui.Container(ui.TextDisplay(f"### {SERVER_NAMES[RANKING_SERVER]} 랭킹\n-# {season_name}\n아직 순위가 없습니다."),
                               accent_colour=visual.colour('ranking')))
    return view


class Ranking(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(name="랭킹", description="아시아1 상위 1,000명 순위")
    @app_commands.checks.cooldown(3, 10)
    @handle_errors(user_message="랭킹 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def ranking_command(self, interaction: discord.Interaction):
        """랭킹을 보여줍니다."""
        async def build():
            season = await get_ranked_season()
            if not season:
                raise ServiceDownError("현재 시즌 조회 실패", "현재 시즌 정보를 가져올 수 없습니다.\n잠시 후 다시 시도해주세요.")
            season_id, season_name = season

            unavailable = ServiceDownError("랭킹 조회 실패", "랭킹 정보를 가져올 수 없습니다.\n잠시 후 다시 시도해주세요.")
            ranking_data = await fetch_ranking_data(self.client, season_id)
            if ranking_data == [] and fresh_season(await get_season_info(), season_id):
                return empty_ranking_layout(season_name)
            if not ranking_data:
                raise unavailable
            total_pages = math.ceil(min(len(ranking_data), TOTAL_RANKS) / RANKS_PER_PAGE)

            first_page_users = await get_ranking_info(self.client, season_id, 1)
            if not first_page_users:
                raise unavailable
            return await PaginationView(self.client, season_id, total_pages, first_page_users, season_name).build()

        view, message = await send_card(interaction, "랭킹 조회 중", build)
        if view:
            view.message = message

async def setup(client: ERClient):
    """명령어를 등록합니다."""
    await client.add_cog(Ranking(client))
