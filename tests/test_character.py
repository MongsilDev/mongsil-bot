import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import discord
import helpers  # noqa: F401
from PIL import Image

from commands import character
from utils import cards, errors, labs_cut, labs_tier, visual


def combo(char, name, weapon, weapon_name, n, key='Nadine', ep=20, grade='S', score=1.0, z=.5):
    return {'char': char, 'key': key, 'name': name, 'weapon': weapon, 'weaponName': weapon_name, 'grade': grade,
            'n': n, 'ep': ep, 'score': score, 'z': z, 'place': 4.17, 'win': 14.5, 'pick': 2.25, 'dn': 200,
            'traits': [['취약', 3, 20, 1.2, 1], ['흡혈마', 9, 180, None, 7000401]], 'tac': [['블링크', 9, 150, 1, 30]]}


BOW, CROSSBOW = combo(6, '나딘', 7, '활', 337), combo(6, '나딘', 8, '석궁', 743)
TIER = {'rule': {'thin': 30, 'few': 10}, 'views': [
    {'id': 'patch-13.4', 'label': '13.4 패치', 'ready': False, 'combos': [
        {**BOW, 'n': 3000}, combo(93, '신규', 9, '권총', 12, 'New')]},
    {'id': 'patch-13.3', 'label': '13.3 패치', 'ready': True, 'combos': [
        BOW, CROSSBOW, combo(10, '리 다이린', 20, '쌍절곤', 771, 'LiDailin'), combo(65, '데비&마를렌', 16, '양손검', 3507, 'DebiMarlene'),
        combo(57, '마르티나', 23, '카메라', 881, 'Martina', ep=1.8, grade='B')]},
    {'id': '28d', 'label': '최근 28일', 'combos': [combo(99, '집계', 1, '글러브', 9999)]}]}


def who(char, weapon, name):
    return {'char': char, 'weapon': weapon, 'key': name, 'name': name, 'weaponName': '권총'}


# diff가 음수면 평소보다 순위가 높음
DUOS = {'season': '시즌 13', 'min': 100, 'who': [who(6, 8, '나딘'), *(who(100 + i, 9, f'동료{i}') for i in range(6))], 'duos': [
    [0, 1, 1000, 4.0, -.20], [0, 2, 1000, 3.9, -.30], [3, 0, 1000, 4.0, -.25], [0, 4, 1000, 4.1, -.18],
    [0, 5, 99, 3.0, -1.5], [0, 6, 1000, 5.0, .40], [1, 2, 1000, 3.0, -.90]]}


def labels(view):
    return [(b.label, b.disabled) for b in view.walk_children() if isinstance(b, discord.ui.Button)]


class CharacterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        paths = {}
        for name, data in (('TIER', TIER), ('DUOS', DUOS)):
            paths[name] = os.path.join(folder.name, f'{name}.json')
            with open(paths[name], 'w') as f:
                json.dump(data, f)
        for patch in (mock.patch.multiple(labs_tier, **paths), mock.patch.dict(labs_cut._cache, clear=True),
                      mock.patch.dict(labs_tier._built, clear=True),
                      mock.patch.object(cards, 'labs_image', mock.AsyncMock(return_value=None)),
                      mock.patch.object(cards, 'labs_faces', mock.AsyncMock(return_value={}))):
            patch.start()
            self.addCleanup(patch.stop)

    def test_find(self):
        for text, title in (('나딘', '석궁 나딘'), ('활 나딘', '활 나딘'), ('나딘 활', '활 나딘'), ('활나딘', '활 나딘'), ('리다이린', '리 다이린'),
                            ('마를렌', '데비&마를렌'), ('양손검 데비', '데비&마를렌'), ('나디', '석궁 나딘'), ('낟', '석궁 나딘')):
            self.assertEqual(character.pick(text).title, title, text)
        self.assertEqual([c.title for c in labs_tier.search('나딘')], ['석궁 나딘', '활 나딘'])
        for args, title in (((6, '활', '나딘'), '활 나딘'), ((65, '양손검', '데비&마를렌'), '데비&마를렌'), ((10, '글러브', '리 다이린'), '글러브 리 다이린'),
                            ((10, '', '리 다이린'), '리 다이린')):
            self.assertEqual(labs_tier.title_of(*args), title)

    def test_ready_patch_first_and_new_character_from_newest_patch(self):
        self.assertEqual((labs_tier.find('활 나딘').games, labs_tier.find('활 나딘').label), (337, '13.3 패치'))
        self.assertEqual(character.head_line(labs_tier.find('신규')), '13.4 패치 12게임, 기록 적음')
        self.assertEqual(character.head_line(labs_tier.find('마르티나')), '13.3 패치 881게임, 소수 유저')
        self.assertIsNone(labs_tier.find('집계'))

    def test_errors(self):
        for text, message in (('권총 나딘', '나딘의 랭크 기록은 석궁, 활만 있습니다.'), ('나둥', "'나둥' 실험체를 찾을 수 없습니다.\n목록에서 선택해주세요."),
                              ('마', "'마' 실험체를 찾을 수 없습니다.\n목록에서 선택해주세요.")):
            with self.assertRaises(errors.NotFoundError) as caught:
                character.pick(text)
            self.assertEqual(caught.exception.user_message, message)
        with mock.patch.object(labs_tier, 'TIER', '/none'), self.assertRaises(errors.APIError):
            character.pick('나딘')

    def test_mates_only_clear_difference(self):
        mates, season = labs_tier.mates(labs_tier.find('나딘'))
        self.assertEqual(([(m.title, m.place) for m in mates], season), ([('동료1', 3.9), ('동료2', 4.0), ('동료0', 4.0)], '시즌 13'))
        self.assertEqual(labs_tier.mates(labs_tier.find('활 나딘'))[0], [])

    async def test_view(self):
        view = await character.CharacterView(character.pick('나딘'), 1).build()
        self.assertEqual(labels(view), [('석궁', True), ('활', False), ('Labs 티어', False)])
        self.assertIn('/er/tier/nadine-crossbow', [b.url for b in view.walk_children() if isinstance(b, discord.ui.Button)][-1])
        self.assertEqual([Image.open(io.BytesIO(data)).size for data in visual.attached(view).values()], [(2160, 1170)])
        with mock.patch.object(cards, 'render', mock.AsyncMock(return_value=None)):
            await view.build()
        self.assertEqual(visual.attached(view), {})
        self.assertIn('**S** 티어 5개 중 3위 | 평균 순위 **4.17** 4위 | 승률 **14.5%** 4위 | 픽률 **2.25%** 4위 | 핵심 특성 **흡혈마** 90% | 전술 스킬 **블링크** 75%', "\n".join(
            c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)))
        self.assertIn('동료1 **평균 순위 3.90**', "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)))

    async def test_weapon_button(self):
        view = await character.CharacterView(character.pick('나딘'), 1).build()

        def press(user):
            interaction = mock.Mock(user=SimpleNamespace(id=user), response=mock.Mock(defer=mock.AsyncMock()),
                                    followup=mock.Mock(send=mock.AsyncMock()), edit_original_response=mock.AsyncMock())
            return interaction, next(b for b in view.walk_children() if getattr(b, 'label', '') == '활').callback(interaction)
        other, call = press(2)
        await call
        self.assertEqual(view.combo.weapon_name, '석궁')
        self.assertTrue(other.followup.send.await_args.kwargs['ephemeral'])
        mine, call = press(1)
        await call
        self.assertEqual((view.combo.weapon_name, labels(view)[:2]), ('활', [('석궁', False), ('활', True)]))
        mine.edit_original_response.assert_awaited_once()
        self.assertIn(mock.call('half-lg/Nadine.v1'), cards.labs_image.await_args_list)

    def test_ranks_follow_labs_table(self):
        rows = [combo(1, 'a', 1, '', 50, score=2.0, z=.90, grade='A'), combo(2, 'b', 1, '', 40, score=2.0, z=.91, grade='A'),
                combo(3, 'c', 1, '', 10, score=2.0, z=.80, grade='S'), combo(4, 'd', 1, '', 60, score=3.1, z=1.5)]
        rows[0]['place'], rows[3]['win'], rows[2]['pick'] = 3.9, 20.0, 9.0
        self.assertEqual([tuple(r) for r in labs_tier._ranks(rows)], [(4, 4, 1, 2, 3), (4, 3, 3, 3, 4), (4, 2, 4, 4, 1), (4, 1, 2, 1, 2)])

    async def test_icons(self):
        def picture(size):
            out = io.BytesIO()
            Image.new('RGBA', size, (200, 60, 60, 255)).save(out, 'PNG')
            return out.getvalue()
        pictures = {'trait/7000401.v1': picture((64, 64)), 'tac/30.v1': picture((64, 64)), 'weapons.v2': picture((64 * 23, 64))}
        for found in (pictures, {}):
            cards.labs_image.side_effect = lambda name, kind='webp': found.get(name)
            with mock.patch.object(cards, 'character_card', side_effect=cards.character_card) as drawn:
                view = await character.CharacterView(character.pick('나딘')).build()
            self.assertEqual(list(visual.attached(view)), ['character.webp'])
            *_, loadout, _, _, _, weapon = drawn.call_args.args
            self.assertEqual([icon for *_, icon in loadout], [found.get('trait/7000401.v1'), found.get('tac/30.v1')])
            self.assertEqual(weapon, (found['weapons.v2'], 7) if found else None)

    async def test_late_card_does_not_replace_newer_weapon(self):
        view = character.CharacterView(character.pick('나딘'), 1)
        bow = character.pick('활 나딘')

        async def slow(*_args):
            view.combo = bow
            return b'x'
        with mock.patch.object(cards, 'render', slow):
            await view.build()
        self.assertEqual(labels(view), [])

    async def test_suggest(self):
        cog = character.Character(mock.Mock())
        choices = await cog.suggest(mock.Mock(), '')
        self.assertEqual(choices[0].value, '데비&마를렌')
        self.assertEqual([c.value for c in await cog.suggest(mock.Mock(), '활 나')], ['활 나딘'])


if __name__ == '__main__':
    unittest.main()
