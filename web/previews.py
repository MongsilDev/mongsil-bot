"""
첫 화면의 명령어 출력 미리보기. 봇과 같은 레이아웃 함수로 실데이터를 그려 30분마다 갱신
"""
import asyncio
import html
import time

from utils.logging_config import get_logger
from web.discord_render import images, render_view

logger = get_logger('미리보기')

REFRESH_SECONDS = 1800
RETRY_SECONDS = 300

# 명령어 이름별 입력 표시와 렌더 결과
previews: dict[str, dict] = {}
# 첫 화면 숫자. 동접, 컷, 시즌 종료일
live: dict = {}
updated_at = 0.0


async def _build(client) -> bool:
    """시즌을 조회하지 못하면 그리지 않고, 첫 화면 숫자를 하나도 새로 받지 못해도 False"""
    from commands.character import CharacterView
    from commands.concurrent import concurrent_data, create_concurrent_layout, get_current_player_count
    from commands.info import create_bot_info_layout
    from commands.playtime import create_playtime_card, get_playtime_info
    from commands.rank import build_rank_view
    from commands.ranking import PaginationView, get_ranking_info
    from commands.rating import create_rating_layout, tier_cuts
    from utils import labs_cut
    from utils.labs_tier import combos
    from commands.season import create_season_layout, fetch_patch_notes, get_ranked_season, get_season_info
    from commands.account import account_view
    from commands.recap import build_recap
    from commands.results import fetch_ranked, result_layout, tier_after
    from commands.settings import SettingsView
    from utils.animal_utils import fetch_animal_image
    from utils.tier_system import TierSystem

    class RankingPreview(PaginationView):
        # 미리보기는 1페이지만 쓰므로 다음 페이지 선조회를 하지 않음
        def _prefetch(self, page):
            pass

    made = set()

    async def attempt(name, make):
        try:
            result = await make()
            if result:
                previews[name] = result
                made.add(name)
        except Exception as e:
            logger.warning(f"{name} 미리보기 실패: {type(e).__name__} {e}")

    season = await get_ranked_season()
    if not season:
        return False
    season_id, season_name = season
    top = labs_cut.top(season_id) or []
    leader = top[0]['nickname'] if top else None

    async def rank():
        return leader and {'input': leader, 'html': render_view(await build_rank_view(client, leader))}

    async def ranking():
        users = await get_ranking_info(client, season_id, 1)
        return users and {'input': '', 'html': render_view(await RankingPreview(client, season_id, 10, users, season_name).build())}

    async def rating():
        # /이터컷 카드와 같이 300위가 8,300을 넘기 전에는 늘 8,300인 이터니티 컷 대신 달성 인원
        race = labs_cut.race(season_id)
        live['eternity_reached'] = race and (TierSystem.RANKED_GATE, race['count'])
        data = labs_cut.cut(season_id)
        if not data:
            return None
        view = await create_rating_layout(data, season_name, season_id, top=top)
        # 점수판도 /이터컷 카드와 같은 휴면 반영 컷
        for key, t in zip(('eternity', 'demigod'), tier_cuts(data)):
            live[key], live[f'{key}_est'] = t[5], bool(t[4] and t[4][2])
        return {'input': '', 'html': render_view(view)}

    async def playtime():
        stats = leader and await get_playtime_info(client, leader)
        return stats and {'input': leader, 'html': render_view(await create_playtime_card(stats))}

    async def character():
        combo = next(iter(combos()), None)
        return combo and {'input': combo.title, 'html': render_view(await CharacterView(combo).build())}

    async def recap():
        return leader and {'input': leader, 'html': render_view(await build_recap(client, leader))}

    async def season_card():
        info = await get_season_info()
        if info:
            live['season_name'], live['season_start'], live['season_end'] = info.name, info.start_date, info.end_date
        return info and {'input': '', 'html': render_view(await create_season_layout(info, await fetch_patch_notes()))}

    async def concurrent():
        count = await get_current_player_count()
        if count is None:
            live.pop('players', None)
            return None
        live['players'] = count
        # 24시간 추이 스파크라인용, 30분 간격으로 줄임
        samples = [round(c) for _, c in concurrent_data.series(hours=24, bucket_minutes=30)]
        live['players_series'] = samples + [count]
        return {'input': '', 'html': render_view(await create_concurrent_layout(count))}

    def animal(url, name):
        async def make():
            image = await fetch_animal_image(url, name)
            if not image:
                return None
            src = html.escape(image['url'])
            return {'input': '', 'html': f'<img class="dc-image" src="{src}" alt="{name} 사진" loading="lazy" decoding="async">'}
        return make

    async def result():
        uid = leader and await client.get_user_nickname(leader)
        game = next(iter(await fetch_ranked(client, uid)), None) if uid else None
        return game and {'input': '', 'html': render_view(await result_layout(leader, game, await tier_after(client, uid, game)))}

    async def account():
        # 등록하지 않은 유저가 보는 카드
        return {'input': '', 'html': render_view(await account_view(client, 0))}

    async def info():
        return {'input': '', 'html': render_view(await create_bot_info_layout(client))}

    async def tournament():
        from commands.tournament import card_view, fetch_board, fetch_image
        b = await fetch_board('EXAMPLE')
        return {'input': 'EXAMPLE', 'html': render_view(card_view(b, await fetch_image('EXAMPLE', b['group'])))}

    async def settings():
        # 실제 서버 설정을 읽지 않도록 존재하지 않는 서버 ID로 그림
        return {'input': '', 'html': render_view(SettingsView(0))}

    # bser API 부담을 나누려고 순서대로 실행
    for name, make in [
        ('랭크', rank), ('랭킹', ranking), ('이터컷', rating), ('플탐', playtime), ('실험체', character), ('시즌', season_card), ('결산', recap),
        ('동접', concurrent), ('대회', tournament), ('계정', account), ('결과알림', result), ('정보', info), ('설정', settings),
        ('강아지', animal('https://api.thedogapi.com/v1/images/search', '강아지')),
        ('고양이', animal('https://api.thecatapi.com/v1/images/search', '고양이')),
    ]:
        await attempt(name, make)
    return bool(made & {'랭킹', '이터컷', '동접'})


async def refresh_loop(client) -> None:
    global updated_at
    await client.wait_until_ready()
    while True:
        started = time.monotonic()
        built = False
        try:
            built = await _build(client)
            if built:
                updated_at = time.time()
                used = ''.join(p['html'] for p in previews.values())
                for key in [k for k in images if k not in used]:
                    del images[key]
                logger.info(f"미리보기 갱신 {len(previews)}개, {time.monotonic() - started:.1f}초")
            else:
                logger.warning("미리보기 갱신 실패: 게임 정보 조회 실패")
        except Exception:
            logger.error("미리보기 갱신 실패", exc_info=True)
        await asyncio.sleep(REFRESH_SECONDS if built else RETRY_SECONDS)
