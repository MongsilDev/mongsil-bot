import unicodedata

# 받침 27개를 초성으로 풀어 쓴 목록. 겹받침은 두 글자
_FINALS = 'ㄱ ㄲ ㄱㅅ ㄴ ㄴㅈ ㄴㅎ ㄷ ㄹ ㄹㄱ ㄹㅁ ㄹㅂ ㄹㅅ ㄹㅌ ㄹㅍ ㄹㅎ ㅁ ㅂ ㅂㅅ ㅅ ㅆ ㅇ ㅈ ㅊ ㅋ ㅌ ㅍ ㅎ'.split()
_TO_INITIAL = {0x11A8 + i: unicodedata.normalize('NFKD', c) for i, c in enumerate(_FINALS)}


def fold(text: str) -> str:
    """띄어쓰기와 대소문자를 무시하고, 「낟」처럼 조합 중인 글자로도 「나딘」을 찾게 자모로 풀어냄"""
    return ''.join(unicodedata.normalize('NFKD', text).translate(_TO_INITIAL).casefold().split())
