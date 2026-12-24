"""
labs가 매시 집계한 실험체 티어와 조합 기록. 랭크 경기 집계라 출시 전 실험체는 없음
"""
import math
import os
from typing import Dict, List, NamedTuple, Optional, Tuple

from utils import labs_cut
from utils.suggest import fold

TIER = os.environ.get('LABS_TIER', '../_data/labs/er-tier/tier.json')
DUOS = os.environ.get('LABS_DUOS', '../_data/labs/er-tier/duos.json')

# labs 실험체 상세 주소에 쓰는 무기 이름
WEAPON_KEYS = {
    1: 'glove', 2: 'tonfa', 3: 'bat', 4: 'whip', 5: 'highanglefire', 6: 'directfire', 7: 'bow', 8: 'crossbow', 9: 'pistol',
    10: 'assaultrifle', 11: 'sniperrifle', 13: 'hammer', 14: 'axe', 15: 'onehandsword', 16: 'twohandsword', 18: 'dualsword',
    19: 'spear', 20: 'nunchaku', 21: 'rapier', 22: 'guitar', 23: 'camera', 24: 'arcana', 25: 'vfarm',
}
# labs 무기 아이콘 그림(weapons.v2.png)에 놓인 순서
WEAPON_ORDER = tuple(WEAPON_KEYS)

# labs 실험체 화면과 같은 기준. 순위 표준편차 2.3, 표본이 적은 조합을 당기는 값 3000, 95% 구간 1.96
PLACE_SD, PAIR_K, SURE = 2.3, 3000, 1.96
MATES = 3
GRADES = 'SABCD'


class Ranks(NamedTuple):
    """같은 패치의 전체 조합 가운데 몇 번째인지. labs 티어표를 그 열로 정렬했을 때의 번호"""
    total: int
    score: int
    place: int
    win: int
    pick: int


class Used(NamedTuple):
    """가장 많이 쓴 핵심 특성이나 전술 스킬. icon은 labs 아이콘 폴더와 코드"""
    label: str
    name: str
    share: str
    icon: Tuple[str, Optional[int]]


class Combo(NamedTuple):
    char: int
    weapon: int
    key: str
    name: str
    weapon_name: str
    label: str
    grade: str
    games: int
    place: float
    win: float
    pick: float
    caution: str
    ranks: Ranks
    loadout: Tuple[Used, ...] = ()

    @property
    def title(self) -> str:
        return title_of(self.char, self.weapon_name, self.name)

    @property
    def path(self) -> str:
        weapon = WEAPON_KEYS.get(self.weapon)
        return f'/er/tier/{self.key.lower()}-{weapon}' if weapon else '/er/tier'


class Mate(NamedTuple):
    key: str
    title: str
    place: float


_built: Dict[str, tuple] = {}


def _loadout(c: dict) -> Tuple[Used, ...]:
    """상위 1,000명이 가장 많이 쓴 핵심 특성과 전술 스킬"""
    found = []
    for label, key, icon in (('핵심 특성', 'traits', 'trait'), ('전술 스킬', 'tac', 'tac')):
        used = max(c.get(key) or [], key=lambda t: t[2], default=None)
        if used and c.get('dn'):
            found.append(Used(label, used[0], f"{used[2] / c['dn'] * 100:.0f}%", (icon, used[4] if len(used) > 4 else None)))
    return tuple(found)


def _views(data: dict) -> List[dict]:
    """labs 티어 화면의 기본 탭과 같은 순서. 기록이 모인 가장 새 패치, 그다음 나머지 패치"""
    patches = [v for v in data.get('views') or [] if str(v.get('id', '')).startswith('patch-')]
    return sorted(patches, key=lambda v: not v.get('ready'))


def _ranks(rows: List[dict]) -> List[Ranks]:
    """labs 티어표의 정렬(sortCombos)과 같은 순서. 값이 같으면 게임 수가 많은 쪽이 앞이고, 점수는 그 전에 등급과 z를 봄"""
    orders = (lambda c: (-c['score'], GRADES.index(c['grade']), -c['z'], -c['n']), lambda c: (c['place'], -c['n']),
              lambda c: (-c['win'], -c['n']), lambda c: (-c['pick'], -c['n']))
    places = []
    for order in orders:
        numbers = [0] * len(rows)
        for number, i in enumerate(sorted(range(len(rows)), key=lambda i: order(rows[i])), 1):
            numbers[i] = number
        places.append(numbers)
    return [Ranks(len(rows), *numbers) for numbers in zip(*places)]


def combos() -> List[Combo]:
    """게임 수가 많은 순서. 자료가 없으면 빈 목록"""
    data = labs_cut.read(TIER)
    if not data:
        return []
    if _built.get('tier', (None,))[0] is not data:
        rule = data.get('rule') or {}
        thin, few = rule.get('thin', 30), rule.get('few', 10)
        found: Dict[Tuple[int, int], Combo] = {}
        for view in _views(data):
            for c, ranks in zip(view['combos'], _ranks(view['combos'])):
                # 기록이 모이기 전 패치에 새로 나온 실험체는 그 패치 기록으로 채움
                found.setdefault((c['char'], c['weapon']), Combo(
                    c['char'], c['weapon'], c['key'], c['name'], c['weaponName'], view['label'], c['grade'], c['n'], c['place'],
                    c['win'], c['pick'], '기록 적음' if c['n'] < thin else '소수 유저' if c['ep'] < few else '', ranks, _loadout(c)))
        _built['tier'] = (data, sorted(found.values(), key=lambda c: -c.games))
    return _built['tier'][1]


def weapons_of(char: int) -> List[Combo]:
    return [c for c in combos() if c.char == char]


def title_of(char: int, weapon_name: str, name: str) -> str:
    """무기 이름은 무기가 둘 이상인 실험체만 표시"""
    weapons = {c.weapon_name for c in weapons_of(char)} | {weapon_name}
    return f'{weapon_name} {name}'.strip() if len(weapons) > 1 else name


def search(text: str) -> List[Combo]:
    """실험체 이름이 맞는 순서. 무기와 이름은 어느 쪽을 먼저 써도 됨"""
    query, words = fold(text), [fold(w) for w in text.split()]
    ranked = []
    for c in combos():
        name, weapon = fold(c.name), fold(c.weapon_name)
        both = (weapon + name, name + weapon)
        if query in both or query == name:
            rank = 0
        elif name.startswith(query):
            rank = 1
        elif any(b.startswith(query) for b in both):
            rank = 2
        elif any(query in b for b in both) or all(w in both[0] for w in words):
            rank = 3
        else:
            continue
        ranked.append((rank, c))
    return [c for _, c in sorted(ranked, key=lambda r: r[0])]


def find(text: str) -> Optional[Combo]:
    """한 실험체로 좁혀질 때만 그 실험체의 가장 많이 쓰는 무기"""
    found = search(text)
    if not found:
        return None
    query = fold(text)
    exact = [c for c in found if query in (fold(c.name), fold(c.weapon_name + c.name), fold(c.name + c.weapon_name))]
    chosen = exact or found
    return chosen[0] if len({c.char for c in chosen}) == 1 else None


def other_weapons(text: str) -> List[Combo]:
    """쓰지 않는 무기를 붙여 입력했을 때 그 실험체의 무기 목록"""
    query = fold(text)
    for weapon in {fold(c.weapon_name) for c in combos()}:
        if query.startswith(weapon) or query.endswith(weapon):
            name = query.removeprefix(weapon) if query.startswith(weapon) else query.removesuffix(weapon)
            found = [c for c in combos() if fold(c.name) == name]
            if found:
                return found
    return []


def mates(combo: Combo) -> Tuple[List[Mate], str]:
    """같이하면 순위가 높은 실험체와 집계한 시즌. 기록이 충분하고 차이가 뚜렷한 조합만"""
    data = labs_cut.read(DUOS)
    if not data:
        return [], ''
    who = data['who']
    me = next((i for i, w in enumerate(who) if (w['char'], w['weapon']) == (combo.char, combo.weapon)), None)
    found = []
    for a, b, n, place, diff in data['duos']:
        if me in (a, b) and n >= data['min'] and -diff > SURE * PLACE_SD / math.sqrt(n + PAIR_K):
            found.append((diff, place, b if a == me else a))
    best = sorted(sorted(found)[:MATES], key=lambda f: f[1])
    return [Mate(who[i]['key'], title_of(who[i]['char'], who[i]['weaponName'], who[i]['name']), place)
            for _, place, i in best], data['season']
