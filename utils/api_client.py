"""
최적화된 API 클라이언트 유틸리티
"""
import aiohttp
import asyncio
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Callable, Optional, Dict, Tuple
from collections import OrderedDict
from .config import config
from .errors import APIError, BotError, RateLimitError, redact_secrets
from .logging_config import get_logger

logger = get_logger('api_client')

# 도쿄 bser는 보통 0.1초 안팎. 이보다 느린 응답만 남겨 느린 엔드포인트를 찾음
SLOW_REQUEST_MS = 500
# 이보다 오래 기다리라는 429는 재시도하지 않고 바로 안내
MAX_RETRY_WAIT = 15
# Labs를 배포하면 컨테이너가 바뀌는 몇 초 동안 연결이 거부되거나 터널이 502를 줌
LABS_RETRY_WAIT = 0.5

# send_card가 카드 생성 태스크에 넣는 dict. 슬롯 대기(sem)와 요청 시간(api)을 초 단위로 더함
api_timing: ContextVar[Optional[dict]] = ContextVar('api_timing', default=None)

class OptimizedAPIClient:
    """최적화된 API 클라이언트"""

    def __init__(self):
        self._session: Optional[aiohttp.ClientSession] = None
        # 값은 저장 시각과 응답
        self._cache: OrderedDict[str, Tuple[float, Any]] = OrderedDict()
        self._max_cache_size = 1000
        self._semaphore = asyncio.Semaphore(10)  # 동시 요청 제한
        
    async def get_session(self) -> aiohttp.ClientSession:
        """세션을 가져오거나 생성합니다."""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30, connect=10)
            connector = aiohttp.TCPConnector(
                limit=100,  # 총 연결 수 제한
                limit_per_host=30,  # 호스트당 연결 수 제한
                ttl_dns_cache=300,  # DNS 캐시 TTL
            )
            
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
            )
        return self._session
    
    async def close(self):
        """세션을 닫습니다."""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None
    
    def _get_cache_key(self, url: str, params: Optional[Dict] = None) -> str:
        """캐시 키를 생성합니다."""
        if params:
            sorted_params = sorted(params.items())
            param_str = "&".join(f"{k}={v}" for k, v in sorted_params)
            return f"{url}?{param_str}"
        return url
    
    def uncache(self, url: str, params: Optional[Dict] = None):
        """특정 요청의 캐시를 지운다. 부정 응답을 장기 캐시하지 않기 위한 용도."""
        self._cache.pop(self._get_cache_key(url, params), None)

    def _set_cache(self, cache_key: str, data: Any):
        """캐시를 설정합니다. (LRU)"""
        self._cache[cache_key] = (time.monotonic(), data)
        self._cache.move_to_end(cache_key)
        if len(self._cache) > self._max_cache_size:
            self._cache.popitem(last=False)

    async def get(self, url: str, params: Optional[Dict] = None, ttl: int = 0) -> Dict[str, Any]:
        """GET 요청을 수행합니다. ttl은 캐시 유효 시간(초), 0이면 캐시하지 않음"""
        MAX_RETRIES = 3

        cache_key = self._get_cache_key(url, params)
        cached = self._cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < ttl:
            # LRU: 최근 사용 항목으로 이동
            self._cache.move_to_end(cache_key)
            return cached[1]

        # 429 대기는 세마포어 밖에서 한다. 슬롯을 점유한 채 재시도를 기다리면
        # 동시 429 시 전 요청이 슬롯을 점유한 채 서로를 기다리는 교착이 된다.
        for attempt in range(MAX_RETRIES + 1):
            retry_after = None

            timing = api_timing.get()
            waited = time.perf_counter()
            async with self._semaphore:
                if timing is not None:
                    timing['sem'] += time.perf_counter() - waited
                session = await self.get_session()

                # API 키는 bser 요청에만 실어 다른 호스트(Steam, 동물 API 등)로 전송되지 않게 한다
                headers = {'x-api-key': config.api_key} if url.startswith('https://open-api.bser.io') else None

                started = time.perf_counter()
                try:
                    async with session.get(url, params=params, headers=headers) as response:
                        if response.status == 200:
                            data = await response.json()
                            elapsed = (time.perf_counter() - started) * 1000
                            # 동물 사진 API는 원래 느려 bser 기준으로 기록하지 않음
                            if elapsed >= SLOW_REQUEST_MS and url.startswith('https://open-api.bser.io'):
                                logger.info(f"느린 요청 {elapsed:.0f}ms {url.split('?')[0]}")
                            # bser는 실패도 HTTP 200에 본문 code로 알림. 점검 중 실패가 점검 뒤까지 남지 않게 캐시하지 않음
                            if ttl and not (isinstance(data, dict) and data.get('code', 200) != 200):
                                self._set_cache(cache_key, data)
                            return data
                        elif response.status == 429:
                            # Retry-After는 HTTP-date 형식일 수 있어 int 실패 시 기본값 사용
                            try:
                                retry_after = int(response.headers.get('Retry-After', config.retry_delay))
                            except ValueError:
                                retry_after = config.retry_delay
                            if attempt >= MAX_RETRIES or retry_after > MAX_RETRY_WAIT:
                                raise RateLimitError(
                                    f"API Rate limit 초과 (재시도 {attempt}회, 대기 {retry_after}초)",
                                    "요청이 많아 조회하지 못했습니다.\n잠시 후 다시 시도해주세요."
                                )
                            logger.warning(f"API Rate limit - {retry_after}초 대기 (재시도 {attempt + 1}/{MAX_RETRIES})")
                        else:
                            error_text = await response.text()
                            logger.warning(f"API 요청 실패: {response.status}")
                            raise APIError(
                                f"API 요청 실패: {response.status} - {error_text}",
                                "조회 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."
                            )
                except aiohttp.ClientError as e:
                    logger.warning(f"네트워크 오류: {redact_secrets(e)}")
                    raise APIError(f"네트워크 오류: {redact_secrets(e)}", "네트워크 오류가 발생했습니다.\n잠시 후 다시 시도해주세요.") from None
                except asyncio.TimeoutError:
                    # str()이 빈 문자열이라 일반 분기로 가면 "예상치 못한 오류: "만 남는다
                    logger.warning(f"API 요청 시간 초과: {url}")
                    raise APIError("요청 시간 초과", "서버가 제한 시간 안에 응답하지 않았습니다.\n잠시 후 다시 시도해주세요.") from None
                except BotError:
                    raise
                except Exception as e:
                    logger.error(f"예상치 못한 오류: {type(e).__name__}: {redact_secrets(e)}")
                    raise BotError(f"예상치 못한 오류: {type(e).__name__}: {redact_secrets(e)}", "오류가 발생했습니다.\n잠시 후 다시 시도해주세요.") from None
                finally:
                    if timing is not None:
                        timing['api'] += time.perf_counter() - started

            await asyncio.sleep(retry_after)


@asynccontextmanager
async def labs_response(send: Callable[[aiohttp.ClientTimeout], Any], total: float, resend: bool = True) -> AsyncIterator[aiohttp.ClientResponse]:
    """Labs 응답. 컨테이너가 바뀌는 중이면 total초 안에서 다시 요청.
    resend가 False면 Labs에 닿지 않은 요청만 다시 보냄"""
    until = time.monotonic() + total
    retry_on = aiohttp.ClientConnectionError if resend else aiohttp.ClientConnectorError
    while True:
        left = until - time.monotonic()
        last = left <= LABS_RETRY_WAIT
        given = False
        try:
            async with send(aiohttp.ClientTimeout(total=max(left, 0.1))) as response:
                if response.status != 502 or last or not resend:
                    given = True
                    yield response
                    return
        except retry_on:
            if given or last:
                raise
        await asyncio.sleep(LABS_RETRY_WAIT)


# 전역 API 클라이언트 인스턴스
api_client = OptimizedAPIClient()
