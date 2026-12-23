import os
import pickle
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import ui
from discord import app_commands
from discord.ext import commands, tasks

from client import ERClient
from utils.api_client import api_client
from utils.config import config
from utils.layouts import create_error_layout, mark_shown
from utils.errors import APIError, handle_errors
from utils.logging_config import get_logger
from utils import cards, visual

logger = get_logger('동접')

# Steam API URL
STEAM_API_URL = 'https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/'

FAIL_ALERT_THRESHOLD = 5

# 1분 간격 7일
MAX_POINTS = 10080

# 1분마다 파일 전체를 다시 쓰면 하루 약 380MB라 간격을 둠. 정상 종료 때는 cog_unload가 저장
SAVE_SECONDS = 600

# 수집 시작 전 구간을 1시간 간격 공개 기록으로 채움
BACKFILL_URL = 'https://steamcharts.com/app/1049590/chart-data.json'


class ConcurrentData:
    """동시접속자 데이터 관리 클래스"""

    def __init__(self, data_dir: str = 'data'):
        self.data = deque(maxlen=MAX_POINTS)
        self.data_dir = data_dir
        self.file_path = os.path.join(data_dir, 'concurrent_data.pkl')

        # 데이터 디렉토리 생성
        os.makedirs(data_dir, exist_ok=True)

    def add_data(self, time: datetime, count: int):
        """새로운 동시접속자 데이터를 추가합니다."""
        # MAX_POINTS를 넘는 오래된 데이터는 deque가 자동으로 제거
        self.data.append((time, count))

    def backfill(self, points) -> int:
        """가장 오래된 기록 이전 7일 구간만 앞에 채움. 채운 개수"""
        now = datetime.now(timezone.utc)
        oldest = self.data[0][0] if self.data else now
        older = sorted((t, c) for t, c in points if now - timedelta(days=7) <= t < oldest - timedelta(minutes=30))
        older = older[-(MAX_POINTS - len(self.data)):] if len(self.data) < MAX_POINTS else []
        for t, c in reversed(older):
            self.data.appendleft((t, c))
        return len(older)

    def series(self, hours: int = 24, bucket_minutes: int = 5):
        """차트용 구간 평균. 점검 중 0명 기록은 제외"""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        buckets = {}
        for t, c in self.data:
            if t < cutoff or c <= 0:
                continue
            key = t.replace(minute=t.minute - t.minute % bucket_minutes, second=0, microsecond=0)
            buckets.setdefault(key, []).append(c)
        return [(k, sum(v) / len(v)) for k, v in sorted(buckets.items())]

    def latest(self, max_age_minutes: int = 2) -> Optional[int]:
        """1분 수집 루프가 방금 받은 값. 오래됐거나 점검 중 0이면 None"""
        if not self.data:
            return None
        t, c = self.data[-1]
        fresh = datetime.now(timezone.utc) - t <= timedelta(minutes=max_age_minutes)
        return c if fresh and c > 0 else None

    def count_at(self, when: datetime, tolerance_minutes: int = 5) -> Optional[int]:
        best = None
        for t, c in self.data:
            gap = abs((t - when).total_seconds())
            if c > 0 and gap <= tolerance_minutes * 60 and (best is None or gap < best[0]):
                best = (gap, c)
        return best[1] if best else None

    def save_to_file(self):
        """pickle로 데이터를 저장합니다."""
        try:
            # 임시 파일로 먼저 저장한 후 원자적 이동
            temp_file_path = f"{self.file_path}.tmp"

            with open(temp_file_path, 'wb') as f:
                pickle.dump(self, f, protocol=pickle.HIGHEST_PROTOCOL)

            # 원자적 파일 이동 (os.replace는 대상 파일 존재 여부와 무관하게 동작)
            os.replace(temp_file_path, self.file_path)

            return True

        except (OSError, IOError) as e:
            logger.error(f"동접 데이터 저장 중 I/O 오류: {e}")
            # 임시 파일 정리
            if os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except OSError:
                    pass
            return False
        except Exception as e:
            logger.error(f"동접 데이터 저장 중 예상치 못한 오류: {e}")
            return False

    @classmethod
    def load_from_file(cls, data_dir: str = 'data'):
        """pickle에서 데이터를 로드합니다."""
        file_path = os.path.join(data_dir, 'concurrent_data.pkl')

        if os.path.exists(file_path):
            try:
                with open(file_path, 'rb') as f:
                    data = pickle.load(f)
                if data.data.maxlen != MAX_POINTS:
                    data.data = deque(data.data, maxlen=MAX_POINTS)
                return data
            except Exception as e:
                # 1분 뒤 저장이 원본을 덮어쓰지 않게 옮겨 둠
                kept = f"{file_path}.broken-{datetime.now(timezone.utc):%Y%m%d%H%M%S}"
                try:
                    os.replace(file_path, kept)
                except OSError as move_error:
                    kept = f"옮기지 못함: {move_error}"
                logger.error(f"동접 기록을 읽지 못해 새로 시작합니다 (원본: {kept}): {type(e).__name__}: {e}")

        # 파일이 없거나 로드 실패 시 새 인스턴스 생성
        return cls(data_dir)

concurrent_data = ConcurrentData.load_from_file()

async def get_current_player_count() -> Optional[int]:
    """Steam API를 통해 현재 플레이어 수를 가져옵니다."""
    try:
        if not config.steam_api_key:
            logger.warning("STEAM_API_KEY 없음")
            return None

        params = {
            'appid': config.appid_erbs,
            'key': config.steam_api_key
        }

        data = await api_client.get(STEAM_API_URL, params=params)

        if not data:
            logger.warning("Steam API 빈 응답")
            return None

        # API 응답 검증
        if 'response' not in data:
            logger.warning("Steam API 응답에 'response' 필드가 없습니다.")
            return None

        response = data['response']

        # result 필드 검증 (1이 성공을 의미)
        if response.get('result') != 1:
            logger.warning(f"Steam API 오류: result={response.get('result')}")
            return None

        if 'player_count' not in response:
            logger.warning("Steam API 응답에 'player_count' 필드가 없습니다.")
            return None

        player_count = response['player_count']
        if not isinstance(player_count, int) or player_count < 0:
            logger.warning(f"잘못된 플레이어 수 값: {player_count}")
            return None

        return player_count

    except APIError as e:
        logger.warning(f"플레이어 수 조회 실패: {e.message}")
        return None
    except Exception as e:
        logger.error(f"동접 조회 실패: {e}", exc_info=True)
        return None

async def create_concurrent_layout(current_count: int) -> ui.LayoutView:
    """동시 접속자 수 LayoutView를 생성합니다."""
    now = datetime.now(timezone.utc)
    view = ui.LayoutView(timeout=None)

    head = f"### 이터널 리턴 동시 접속자\n# {current_count:,}명"
    yesterday = concurrent_data.count_at(now - timedelta(hours=24))
    if yesterday:
        change = (current_count - yesterday) / yesterday * 100
        if abs(change) < 0.05:
            head += "\n-# 어제 이 시각과 같음"
        else:
            head += f"\n-# 어제 이 시각보다 **{abs(change):.1f}%** {'많음' if change > 0 else '적음'}"
    children = [ui.TextDisplay(head)]

    points = concurrent_data.series(hours=24 * 7, bucket_minutes=60) + [(now, current_count)]
    chart = None
    if len(points) >= 2:
        counts = [p for p in concurrent_data.data if p[0] >= points[0][0] and p[1] > 0] + [(now, current_count)]
        ends = [(name, pick(counts, key=lambda p: p[1])) for name, pick in (('최고', max), ('최저', min))]
        children.append(ui.TextDisplay("-# 최근 7일 " + " | ".join(
            f"{name} **{count:,}**명 {at.astimezone(visual.KST):%-m/%-d}" for name, (at, count) in ends)))
        span = (now - points[0][0]).total_seconds() / 3600
        chart = (await cards.render(cards.week_chart, points)
                 or visual.line_chart(points, visual.COLOURS['concurrent'], hours=span))
    if chart:
        url = visual.attach(view, 'concurrent.png', chart)
        children.append(ui.MediaGallery(discord.MediaGalleryItem(url)))

    view.add_item(ui.Container(*children, accent_colour=visual.colour('concurrent')))

    view.add_item(ui.ActionRow(
        ui.Button(style=discord.ButtonStyle.link, label="SteamDB",
                  url="https://steamdb.info/app/1049590/graphs/")
    ))
    return view

class Concurrent(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client
        self._fail_streak = 0
        self._saved_at = 0.0
        self.save_concurrent_data.start()

    def cog_unload(self):
        """Cog 언로드 시 태스크 정지 및 데이터 저장"""
        if self.save_concurrent_data.is_running():
            self.save_concurrent_data.cancel()
        # 봇 종료 시 마지막 데이터 저장
        concurrent_data.save_to_file()

    @app_commands.command(name="동접", description="이터널 리턴 동시 접속자")
    @handle_errors(user_message="동시 접속자 수를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.")
    async def concurrent_command(self, interaction: discord.Interaction):
        """현재 이터널 리턴의 동시 접속자 수를 확인합니다."""
        # 1분 수집값이 있으면 조회 없이 바로 응답해 디스코드 왕복 한 번을 줄임
        current_count = concurrent_data.latest()
        if current_count is not None:
            layout = await create_concurrent_layout(current_count)
            await interaction.response.send_message(view=layout, files=visual.files_of(layout))
            mark_shown(interaction)
            return

        await interaction.response.defer()

        # Steam API 키 확인
        if not config.steam_api_key:
            layout = create_error_layout("지금은 동시 접속자 수를 조회할 수 없습니다.\n지원 서버에 알려주세요.")
            layout.add_item(ui.ActionRow(ui.Button(
                style=discord.ButtonStyle.link, label="지원 서버", url=config.support_server,
            )))
            # 공개 defer 뒤 첫 followup이라 ephemeral은 적용되지 않는다
            await interaction.followup.send(view=layout)
            return

        current_count = await get_current_player_count()

        if current_count is None:
            layout = create_error_layout("동시 접속자 수를 가져오지 못했습니다.\n잠시 후 다시 시도해주세요.")
            await interaction.followup.send(view=layout)
            return

        layout = await create_concurrent_layout(current_count)

        await interaction.followup.send(view=layout, files=visual.files_of(layout))
        mark_shown(interaction)

    @tasks.loop(minutes=1)
    async def save_concurrent_data(self):
        """1분마다 동시 접속자 수를 수집하고 저장합니다."""
        try:
            # Steam API 키가 없으면 건너뛰기
            if not config.steam_api_key:
                logger.warning("STEAM_API_KEY가 설정되지 않아 동시접속자 데이터 수집을 건너뜁니다.")
                return

            count = await get_current_player_count()
            if count is not None:
                if self._fail_streak:
                    logger.info(f"동접 수집 복구 ({self._fail_streak}회 연속 실패 후)")
                    self._fail_streak = 0
                concurrent_data.add_data(datetime.now(timezone.utc), count)

                if time.monotonic() - self._saved_at >= SAVE_SECONDS and concurrent_data.save_to_file():
                    self._saved_at = time.monotonic()
            else:
                self._fail_streak += 1
                if self._fail_streak == FAIL_ALERT_THRESHOLD:
                    logger.error(f"동접 수집 {self._fail_streak}회 연속 실패")
                else:
                    logger.warning(f"동시접속자 수를 가져올 수 없어 수집을 건너뜁니다. ({self._fail_streak}회 연속)")
        except Exception as e:
            logger.error(f"동접 수집 실패: {e}", exc_info=True)

    @save_concurrent_data.before_loop
    async def before_save_concurrent_data(self):
        """태스크 시작 전 대기"""
        await self.client.wait_until_ready()
        if concurrent_data.data and datetime.now(timezone.utc) - concurrent_data.data[0][0] >= timedelta(days=6, hours=23):
            return
        try:
            raw = await api_client.get(BACKFILL_URL)
            added = concurrent_data.backfill(
                [(datetime.fromtimestamp(ms / 1000, timezone.utc), int(c)) for ms, c in raw if c])
            if added:
                concurrent_data.save_to_file()
                logger.info(f"동접 과거 기록 {added}개 채움")
        except Exception as e:
            logger.warning(f"동접 과거 기록 채우기 실패: {type(e).__name__}: {e}")

async def setup(client):
    """명령어를 등록합니다."""
    await client.add_cog(Concurrent(client))
