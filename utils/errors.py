"""
에러 처리 유틸리티
"""
import re

import aiohttp
import discord
from typing import Optional, Callable
from functools import wraps
from .layouts import create_error_layout
from .logging_config import get_logger

logger = get_logger('errors')

# aiohttp 예외 문자열에는 요청 URL이 쿼리까지 그대로 포함된다(Steam key= 등).
_SECRET_QS = re.compile(r"(key|apikey|api_key|code|state|token|access_token)=[^&\s'\"]+", re.IGNORECASE)
# 웹후크와 상호작용 토큰은 쿼리가 아닌 경로에 있음
_SECRET_PATH = re.compile(r"(/(?:webhooks|interactions)/\d+/)[^/?\s'\"]+")


def redact_secrets(text) -> str:
    """로그, 에러 메시지에 실릴 문자열에서 URL 자격증명을 가린다."""
    return _SECRET_PATH.sub(r"\1****", _SECRET_QS.sub(r"\1=****", str(text)))


# 디스코드 요청 하나가 실패할 때 나는 예외. 연결 끊김과 시간 초과는 HTTPException으로 감싸지지 않음
DISCORD_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)

GENERIC_ERROR = "오류가 발생했습니다.\n잠시 후 다시 시도해주세요."

TRANSIENT_EXC_NAMES = frozenset((
    "TimeoutError", "ConnectTimeoutError", "ReadTimeout", "ConnectionError",
    "ServerTimeoutError", "ConnectionTimeoutError", "SocketTimeoutError",
    "ClientConnectorError", "ClientConnectorDNSError", "ClientConnectionResetError",
    "ClientOSError", "ServerDisconnectedError", "ServiceDownError",
    "WSServerHandshakeError", "ConnectionClosed", "ConnectionResetError",
))


def is_transient(exc: Optional[BaseException]) -> bool:
    """예외나 그 원인 체인에 일시적 네트워크, 타임아웃 예외가 있는지 확인한다.

    from None으로 감춘 원인도 __context__에 남아 있어 함께 검사한다.
    """
    for _ in range(5):
        if exc is None:
            return False
        if type(exc).__name__ in TRANSIENT_EXC_NAMES:
            return True
        exc = exc.__cause__ or exc.__context__
    return False

class BotError(Exception):
    """봇 관련 기본 예외 클래스"""
    def __init__(self, message: str, user_message: Optional[str] = None):
        self.message = message
        self.user_message = user_message or GENERIC_ERROR
        super().__init__(self.message)

class APIError(BotError):
    """API 관련 예외"""
    pass

class RateLimitError(APIError):
    """요청 한도 초과"""
    pass

class ValidationError(BotError):
    """입력 검증 예외"""
    pass

class ServiceDownError(BotError):
    """게임 점검이나 장애로 조회가 멈춘 상태. 일시 장애로 분류해 WARNING으로 남김"""
    pass


class NotFoundError(BotError):
    """데이터를 찾을 수 없는 예외"""
    pass


class NoRankedStatsError(NotFoundError):
    """유저는 있는데 그 시즌 랭크 기록이 없는 경우"""
    pass


class InvalidUidError(NotFoundError):
    """uid로 조회가 안 되는 계정. 탈퇴했거나 uid가 만료된 경우"""
    pass


class RenamedUidError(InvalidUidError):
    """uid를 받은 뒤 닉네임을 바꾼 계정. 예전 닉네임은 다른 유저가 쓸 수 있어 그 이름으로 다시 찾지 않음"""
    pass


# bser가 uid 조회에 돌려주는 실패 문구
UID_ERRORS = {
    'User Not Found': InvalidUidError,
    'Unauthorized': InvalidUidError,
    'User Mismatch': RenamedUidError,
}


def _find_interaction(args) -> Optional[discord.Interaction]:
    """데코레이터가 감싼 함수 인자에서 Interaction을 찾는다."""
    for arg in args:
        if isinstance(arg, discord.Interaction):
            return arg
    return None


async def _send_error(interaction: discord.Interaction, error_text: str, replace: bool = True):
    """에러 LayoutView를 전송합니다. 로딩 메시지가 있으면 교체합니다. replace가 False면 누른 카드를 두고 본인에게만 보냅니다."""
    layout = create_error_layout(error_text)
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(view=layout, ephemeral=True)
        elif not replace or interaction.extras.get('loading_deleted'):
            await interaction.followup.send(view=layout, ephemeral=True)
        else:
            # 로딩 메시지를 에러로 교체 시도, 실패 시 followup
            try:
                await interaction.edit_original_response(view=layout, embeds=[], attachments=[])
            except discord.HTTPException:
                await interaction.followup.send(view=layout, ephemeral=True)
    except discord.NotFound:
        logger.debug("에러 응답 전송 생략: 만료된 인터랙션")
    except DISCORD_ERRORS as e:
        logger.warning(f"에러 응답 전송 실패: {type(e).__name__}: {e}")


async def report_error(interaction: Optional[discord.Interaction], e: Exception, where: str,
                       user_message: str = GENERIC_ERROR, replace: bool = True) -> None:
    """예외 기록과 사용자 안내"""
    if isinstance(e, BotError):
        # 오타 조회, 기록 없음 같은 예상된 유저 조건은 WARNING. Sentry는 ERROR 이상만 수집
        expected = isinstance(e, (NotFoundError, ValidationError))
        if expected or is_transient(e):
            logger.warning(f"BotError in {where}: {e.message}")
        else:
            logger.error("BotError in %s: %s", where, e.message, exc_info=e)
        # 게임 점검은 봇 오류 집계에서 제외
        status = 'user' if expected else 'down' if isinstance(e, ServiceDownError) else 'error'
        user_message = e.user_message
    # 10062는 응답 기한이 지난 인터랙션이라 답할 곳이 없음
    elif isinstance(e, discord.NotFound) and e.code == 10062:
        logger.warning(f"만료된 인터랙션 {where}: {e}")
        # 사용자에게는 응답 없음으로 보인 실패라 오류로 기록
        status = 'error'
        user_message = None
    else:
        logger.error(f"Unexpected error in {where}: {e}", exc_info=e)
        status = 'error'
    if interaction:
        interaction.extras['status'] = status
        if user_message:
            await _send_error(interaction, user_message, replace)


def handle_errors(user_message: str = GENERIC_ERROR, replace: bool = True):
    """에러 처리를 위한 데코레이터"""
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                await report_error(_find_interaction(args), e, func.__name__, user_message, replace)
                return None
        return wrapper
    return decorator

def validate_nickname(nickname: str) -> str:
    """닉네임 입력을 검증합니다."""
    if not nickname or not nickname.strip():
        raise ValidationError("닉네임이 비어있습니다.", "닉네임을 입력해주세요.")

    nickname = nickname.strip()

    if len(nickname) < 2:
        raise ValidationError("닉네임이 너무 짧습니다.", "닉네임은 2자 이상 입력해주세요.")

    if len(nickname) > 20:
        raise ValidationError("닉네임이 너무 깁니다.", "닉네임은 20자 이하로 입력해주세요.")

    # 특수 문자 검증 (기본적인 것만)
    forbidden_chars = ['<', '>', '@', '#', '&', '!', '`', '*', '_', '~', '|', '\\']
    for char in forbidden_chars:
        if char in nickname:
            raise ValidationError(f"닉네임에 사용할 수 없는 문자가 포함되어 있습니다: {char}",
                                f"닉네임에 '{char}' 문자는 쓸 수 없습니다.")

    return nickname
