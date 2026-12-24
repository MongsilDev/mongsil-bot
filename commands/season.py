import asyncio
import re

import discord
from discord import ui
from discord.ext import commands
from discord import app_commands
from datetime import datetime, timedelta
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo
from client import ERClient

from utils.config import config
from utils.layouts import create_error_layout, send_card
from utils.errors import handle_errors
from utils.logging_config import get_logger
from utils import cards, visual

logger = get_logger('시즌')

# 한국 시간대 설정
KST = ZoneInfo('Asia/Seoul')

# 시즌 관련 상수
SEASON_ZERO_ID = 19  # 시즌 0이 되는 ID 값
SEASON_NAME_OFFSET = 9  # Season16은 시즌7이므로, 9를 빼면 됨

# 시즌 코드명은 API에 없어 seasonID별 수동 매핑, 새 시즌마다 한 줄 추가
SEASON_CODENAMES: Dict[int, str] = {
    39: "쁘띠 미뇽",  # 정규 시즌 11
    41: "세일링",  # 정규 시즌 12
    43: "글로리",  # 정규 시즌 13
}

def get_season_name(season_id: int, season_name: str) -> str:
    """
    시즌 ID와 시즌 이름을 기반으로 한국어 시즌 이름을 생성합니다.

    Args:
        season_id: 시즌 ID
        season_name: API에서 받은 시즌 이름 (예: "Season16", "Pre-Season7")

    Returns:
        한국어로 번역된 시즌 이름
    """
    if season_id <= SEASON_ZERO_ID:
        return f"EA 시즌 {season_id}"

    try:
        # seasonName에서 시즌 번호 추출
        if season_name.startswith("Pre-Season"):
            season_number = int(season_name.replace("Pre-Season", ""))
            actual_season = season_number - SEASON_NAME_OFFSET
            return f"프리 시즌 {actual_season}"
        elif season_name.startswith("Season"):
            season_number = int(season_name.replace("Season", ""))
            actual_season = season_number - SEASON_NAME_OFFSET
            return f"정규 시즌 {actual_season}"
        else:
            return season_name
    except ValueError as e:
        logger.error(f"시즌 이름 파싱 오류: {e}")
        return season_name

class SeasonInfo(NamedTuple):
    """시즌 정보를 저장하는 네임드 튜플"""
    number: int
    start_date: datetime
    end_date: datetime
    name: str

def _in_period(season: Dict[str, Any], now: datetime) -> bool:
    start = _parse_season_date(season.get('seasonStart') or '')
    end = _parse_season_date(season.get('seasonEnd') or '')
    return bool(start and end and start <= now < end)


async def fetch_season_data(season_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """
    API에서 시즌 정보를 가져옵니다.

    Args:
        season_id: 특정 시즌 ID를 찾을 경우 사용. None이면 현재 시즌(isCurrent=1)을 반환.

    Returns:
        시즌 정보 딕셔너리 또는 None
    """
    try:
        from utils.api_client import api_client

        # API URL을 config에서 가져오되, v2 버전 사용
        base_url = config.api_url.replace('/v1', '/v2')
        url = f'{base_url}/data/Season'

        data = await api_client.get(url, ttl=1800)

        if not data:
            logger.warning("시즌 API 응답 없음")
            return None

        # API 응답 형식 유연하게 처리 (data 필드가 리스트인 경우와 아닌 경우)
        season_list = data.get('data', [])
        if not isinstance(season_list, list):
            season_list = [season_list] if season_list else []

        if not season_list:
            logger.warning("시즌 데이터 없음")
            return None

        # 특정 season_id를 찾는 경우
        if season_id is not None:
            for season in season_list:
                if isinstance(season, dict) and season.get('seasonID') == season_id:
                    return season
            return None

        # 시즌 시작 시각에 바로 넘어가려고 기간으로 먼저 찾음. isCurrent는 API가 늦게 바꿀 수 있음
        now = datetime.now(KST)
        current_season = next((season for season in season_list if isinstance(season, dict) and _in_period(season, now)), None)
        if not current_season:
            current_season = next((season for season in season_list if isinstance(season, dict) and season.get('isCurrent') == 1), None)

        # isCurrent가 없는 경우 가장 높은 seasonID 사용
        if not current_season and season_list:
            current_season = max(
                (s for s in season_list if isinstance(s, dict) and 'seasonID' in s),
                key=lambda s: s['seasonID'],
                default=None
            )

        return current_season

    except Exception as e:
        logger.error(f"시즌 API 실패: {e}", exc_info=True)
        return None

async def get_ranked_season() -> Optional[Tuple[int, str]]:
    """
    랭크 조회에 쓸 시즌 ID와 한국어 시즌 이름을 가져옵니다.

    프리시즌에는 랭킹/랭크 통계 데이터가 없으므로 직전 정규 시즌으로 대체합니다.

    Returns:
        (시즌 ID, 시즌 이름) 튜플 또는 None
    """
    season_data = await fetch_season_data()
    if not season_data or 'seasonID' not in season_data:
        return None

    season_id = season_data['seasonID']
    season_name_raw = season_data.get('seasonName', '')

    if season_name_raw.startswith('Pre-Season'):
        prev = await previous_ranked_season(season_id)
        if prev:
            return prev

    return season_id, get_season_name(season_id, season_name_raw)


async def previous_ranked_season(season_id: int) -> Optional[Tuple[int, str]]:
    """season_id보다 앞선 가장 가까운 정규 시즌의 ID와 한국어 이름"""
    for prev_id in range(season_id - 1, SEASON_ZERO_ID, -1):
        prev = await fetch_season_data(prev_id)
        if prev and not prev.get('seasonName', '').startswith('Pre-Season'):
            return prev['seasonID'], get_season_name(prev['seasonID'], prev.get('seasonName', ''))
    return None

def _parse_season_date(date_str: str) -> Optional[datetime]:
    """시즌 날짜 문자열을 파싱합니다. 시간대가 없으면 KST로 읽습니다."""
    try:
        dt = datetime.fromisoformat(date_str)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=KST)


async def season_period(season_id: int) -> Tuple[Optional[datetime], Optional[datetime]]:
    season = await fetch_season_data(season_id) or {}
    return _parse_season_date(season.get('seasonStart') or ''), _parse_season_date(season.get('seasonEnd') or '')

FRESH_DAYS = 3


def fresh_season(season_info: Optional[SeasonInfo], season_id: int) -> bool:
    """정규 시즌이 시작한 지 FRESH_DAYS일이 안 됨. 이때는 순위표가 비어도 장애로 보지 않음"""
    return bool(season_info and season_info.number == season_id
                and datetime.now(KST) - season_info.start_date < timedelta(days=FRESH_DAYS))


async def get_season_info() -> Optional[SeasonInfo]:
    """현재 시즌 정보를 가져옵니다. 실패하면 None."""
    season_data = await fetch_season_data()
    if not season_data:
        return None

    season_id = season_data.get('seasonID')
    start_date = _parse_season_date(season_data.get('seasonStart') or '')
    end_date = _parse_season_date(season_data.get('seasonEnd') or '')
    # 새 프리 시즌 행은 끝 시각이 비어 올 수 있음. 지난 프리 시즌은 모두 7일
    if not end_date and start_date and str(season_data.get('seasonName', '')).startswith('Pre-Season'):
        end_date = start_date + timedelta(days=7)
    if not (season_id and start_date and end_date):
        logger.error(f"시즌 데이터 형식 이상: {season_data}")
        return None

    return SeasonInfo(
        number=season_id,
        start_date=start_date,
        end_date=end_date,
        name=get_season_name(season_id, season_data.get('seasonName', '')),
    )

PATCH_NOTES_API = 'https://playeternalreturn.com/api/v1/posts/news?category=patchnote&page=1&hl=ko-KR'
PATCH_NOTES_URL = "https://playeternalreturn.com/posts/news?categoryPath=patchnote&hl=ko-KR"


class PatchNote(NamedTuple):
    version: str
    applied: datetime
    url: str


PATCH_TITLE = re.compile(r'(\d{4})\.(\d{2})\.(\d{2})\s*-\s*(\d+\.\d+)\s*패치')


async def fetch_patch_notes() -> List[PatchNote]:
    """공식 사이트 정기 패치 노트, 적용일 순. 핫픽스 제외. 실패하면 빈 목록"""
    try:
        from utils.api_client import api_client
        data = await api_client.get(PATCH_NOTES_API, ttl=1800)
        notes = []
        for article in data['articles']:
            text = article['i18ns'].get('ko_KR') or next(iter(article['i18ns'].values()))
            m = PATCH_TITLE.search(text['title'])
            if m:
                applied = datetime(int(m[1]), int(m[2]), int(m[3]), 11, tzinfo=KST)
                notes.append(PatchNote(m[4], applied, article.get('url') or PATCH_NOTES_URL))
        return sorted(notes, key=lambda n: n.applied)
    except Exception as e:
        logger.warning(f"패치 노트 조회 실패: {type(e).__name__}: {e}")
        return []


def expected_patches(known: Sequence[PatchNote], end: datetime) -> List[PatchNote]:
    """정기 패치는 목요일 2주 간격. 마지막 공지 이후 시즌 종료 전까지 예상일, 버전은 소수점 뒤 1씩 증가"""
    if not known:
        return []
    last = known[-1]
    major, minor = last.version.split('.')
    out = []
    # 13.4(2026-12-23)처럼 공휴일로 하루 당긴 패치 뒤에도 목요일로 예상
    when, n = last.applied + timedelta(days=14 + (3 - last.applied.weekday())), int(minor) + 1
    while when.date() < end.date():
        out.append(PatchNote(f"{major}.{n}", when, PATCH_NOTES_URL))
        when, n = when + timedelta(days=14), n + 1
    return out


def _day(when: datetime) -> str:
    return f"{when.month}월 {when.day}일 {'오전' if when.hour < 12 else '오후'} {when.hour % 12 or 12}시"


async def create_season_layout(season_info: Optional[SeasonInfo], patches: Sequence[PatchNote] = ()) -> ui.LayoutView:
    """시즌 정보 LayoutView를 생성합니다."""
    if not season_info:
        return create_error_layout("현재 시즌 정보를 가져올 수 없습니다.\n잠시 후 다시 시도해주세요.")

    now = datetime.now(KST)
    start, end = season_info.start_date, season_info.end_date
    codename = SEASON_CODENAMES.get(season_info.number)
    title = f"{season_info.name} | {codename}" if codename else season_info.name

    view = ui.LayoutView(timeout=None)
    in_season = [p for p in patches if start.date() <= p.applied.date() <= end.date()]
    guesses = expected_patches(in_season, end)
    current = [p for p in patches if p.applied <= now]
    upcoming = [p for p in patches if p.applied > now]
    latest = (upcoming or current or [None])[0 if upcoming else -1]

    left = (end.date() - now.date()).days
    if now < start:
        until = (start.date() - now.date()).days
        head = (str(until), "일 뒤 시작") if until else ("오늘 시작", "")
    elif now >= end:
        head = ("시즌 종료", "")
    else:
        head = (str(left), "일 남음") if left else ("오늘 종료", "")
    stats = [("시작", _day(start)), ("종료", _day(end))]
    if coming := next((p for p in [*in_season, *guesses] if p.applied > now), None):
        stats.append((f"다음 패치 {coming.version}", _day(coming.applied) + (" 예상" if coming in guesses else "")))
    chart = await cards.render(cards.season_card, title, head, stats, start, end, now, [(p.applied, p.version) for p in in_season],
                               [(p.applied, p.version) for p in guesses])
    if chart:
        view.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(view, 'season.webp', chart))))
    else:
        lines = [f"### {title}", f"**{head[0]}**{head[1]}", *(f"-# {k} {v}" for k, v in stats)]
        view.add_item(ui.Container(ui.TextDisplay("\n".join(lines)), accent_colour=visual.colour('season')))
    view.add_item(ui.ActionRow(
        ui.Button(style=discord.ButtonStyle.link, label="공식 사이트", url="https://playeternalreturn.com/"),
        ui.Button(style=discord.ButtonStyle.link, label=f"{latest.version} 패치 노트" if latest else "패치 노트",
                  url=latest.url if latest else PATCH_NOTES_URL),
    ))
    return view


class Season(commands.Cog):
    """시즌 관련 명령어를 처리하는 Cog"""

    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(name="시즌", description="현재 시즌 기간")
    @handle_errors(user_message="시즌 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def season_command(self, interaction: discord.Interaction):
        """
        현재 시즌 정보를 보여줍니다.

        시즌 이름, 시작일, 종료일, 진행도를 포함한 정보를 표시합니다.
        상호작용 버튼을 통해 공식 사이트와 패치 노트에 접근할 수 있습니다.
        """
        async def build():
            season_info, patches = await asyncio.gather(get_season_info(), fetch_patch_notes())
            return await create_season_layout(season_info, patches)

        await send_card(interaction, "시즌 조회 중", build)

async def setup(client: ERClient):
    """명령어를 등록합니다."""
    await client.add_cog(Season(client))
