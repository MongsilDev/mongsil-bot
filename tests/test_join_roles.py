import time
import unittest
from types import SimpleNamespace
from unittest import mock

import helpers  # noqa: F401

import discord

from commands import settings
from utils import guild_settings, join_roles
from utils.usage_db import db

GUILD = 7
OWNER = 1


class Role:
    def __init__(self, guild, rid, position, perms=0, managed=False):
        self.guild, self.id, self.position, self.managed = guild, rid, position, managed
        self.name = f'역할{rid}'
        self.permissions = discord.Permissions(perms)

    def is_default(self):
        return self.position == 0

    def __ge__(self, other):
        return self.position >= other.position


class Guild:
    """역할 10~15는 번호가 클수록 위. 몽실봇 역할은 위치 50"""

    def __init__(self, manage_roles=True):
        self.id, self.owner_id, self.unavailable = GUILD, OWNER, False
        self.roles = [Role(self, GUILD, 0)] + [Role(self, n, n) for n in range(10, 16)]
        self.roles.append(Role(self, 60, 60))
        self.roles.append(Role(self, 20, 20, perms=discord.Permissions(manage_messages=True).value))
        self.roles.append(Role(self, 21, 21, managed=True))
        self.me = SimpleNamespace(top_role=Role(self, 50, 50),
                                  guild_permissions=discord.Permissions(manage_roles=manage_roles))
        self.found = []

    def get_role(self, rid):
        return next((r for r in self.roles if r.id == rid), None)

    async def query_members(self, user_ids, limit, cache):
        return [m for m in self.found if m.id in user_ids]


def member(guild, uid=100, pending=False, bot=False, top=30, manage_roles=True):
    return SimpleNamespace(id=uid, guild=guild, pending=pending, bot=bot, top_role=Role(guild, 99, top),
                           guild_permissions=discord.Permissions(manage_roles=manage_roles),
                           add_roles=mock.AsyncMock())


def clear():
    db.execute("DELETE FROM guild_settings")
    db.execute("DELETE FROM settings_log")
    db.execute("DELETE FROM join_pending")
    guild_settings._cache.clear()
    join_roles._waiting.clear()
    join_roles._warned.clear()
    join_roles._failed.clear()


def waiting():
    return [r['user_id'] for r in db.execute("SELECT user_id FROM join_pending ORDER BY user_id")]


class ReviewTest(unittest.TestCase):
    def setUp(self):
        clear()
        self.guild = Guild()

    def test_problem(self):
        self.assertIsNone(join_roles.problem(self.guild.get_role(10)))
        self.assertEqual(join_roles.problem(self.guild.get_role(GUILD)), 'managed')
        self.assertEqual(join_roles.problem(self.guild.get_role(21)), 'managed')
        self.assertEqual(join_roles.problem(self.guild.get_role(60)), 'above')
        self.assertEqual(join_roles.problem(self.guild.get_role(20)), 'elevated')

    def test_sorted_by_role_order(self):
        self.assertEqual(join_roles.review(self.guild, [10, 12, 11, 12], None), ([12, 11, 10], None))

    def test_label(self):
        self.assertEqual(join_roles.label(self.guild, [12, 10]), '입장 역할: 역할12, 역할10')
        self.assertEqual(join_roles.label(self.guild, []), '입장 역할: 없음')

    def test_limit(self):
        ids, error = join_roles.review(self.guild, [10, 11, 12, 13, 14, 15], None)
        self.assertEqual(ids, [])
        self.assertIn('5개까지', error)

    def test_refuses_unusable_roles(self):
        for rid, word in ((60, '몽실봇 역할보다 위'), (20, '관리 권한'), (21, '전용'), (999, '선택할 수 없는 역할')):
            ids, error = join_roles.review(self.guild, [rid], None)
            self.assertEqual(ids, [])
            self.assertIn(word, error)

    def test_setter_needs_manage_roles_and_higher_role(self):
        _, error = join_roles.review(self.guild, [10], member(self.guild, manage_roles=False))
        self.assertIn('역할 관리 권한이 있는 멤버만', error)
        _, error = join_roles.review(self.guild, [14], member(self.guild, top=14))
        self.assertIn('내 역할보다 위', error)
        self.assertEqual(join_roles.review(self.guild, [13], member(self.guild, top=14)), ([13], None))
        # 소유자는 역할 순서와 상관없음
        self.assertEqual(join_roles.review(self.guild, [14], member(self.guild, uid=OWNER, top=0, manage_roles=False)),
                         ([14], None))

    def test_only_added_roles_are_checked(self):
        guild_settings.put(GUILD, 'join_roles', [14, 10])
        low = member(self.guild, top=12, manage_roles=False)
        self.assertEqual(join_roles.review(self.guild, [14], low), ([14], None))
        self.assertEqual(join_roles.review(self.guild, [], low), ([], None))

    def test_bot_without_manage_roles(self):
        guild = Guild(manage_roles=False)
        guild_settings.put(GUILD, 'join_roles', [10])
        _, error = join_roles.review(guild, [10, 11], None)
        self.assertIn('몽실봇에 역할 관리 권한이 없습니다', error)
        self.assertEqual(join_roles.review(guild, [], None), ([], None))


class GiveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear()
        self.guild = Guild()
        guild_settings.put(GUILD, 'join_roles', [12, 10])

    def given(self, who):
        return [r.id for call in who.add_roles.await_args_list for r in call.args]

    async def test_join(self):
        who = member(self.guild)
        await join_roles.joined(who)
        self.assertEqual(self.given(who), [12, 10])
        self.assertEqual(who.add_roles.await_args.kwargs, {'reason': '입장 역할'})

    async def test_bot_account_gets_nothing(self):
        who = member(self.guild, bot=True)
        await join_roles.joined(who)
        who.add_roles.assert_not_awaited()

    async def test_off(self):
        guild_settings.put(GUILD, 'join_roles', [])
        who = member(self.guild, pending=True)
        await join_roles.joined(who)
        who.add_roles.assert_not_awaited()
        self.assertEqual(waiting(), [])

    async def test_waits_for_rule_agreement(self):
        who = member(self.guild, pending=True)
        await join_roles.joined(who)
        who.add_roles.assert_not_awaited()
        self.assertEqual(waiting(), [100])
        await join_roles.updated(who, who)
        who.add_roles.assert_not_awaited()

        agreed = member(self.guild)
        await join_roles.updated(who, agreed)
        self.assertEqual(self.given(agreed), [12, 10])
        self.assertEqual(waiting(), [])
        # 동의한 뒤의 닉네임 변경 같은 수정에는 다시 지급하지 않음
        await join_roles.updated(agreed, agreed)
        self.assertEqual(agreed.add_roles.await_count, 1)

    async def test_leave_before_agreement(self):
        await join_roles.joined(member(self.guild, pending=True))
        join_roles.left(GUILD, 100)
        self.assertEqual(waiting(), [])
        self.assertEqual(join_roles._waiting, set())

    async def test_skips_roles_that_became_unusable(self):
        self.guild.get_role(12).permissions = discord.Permissions(administrator=True)
        who = member(self.guild)
        await join_roles.joined(who)
        self.assertEqual(self.given(who), [10])

    async def test_no_request_without_permission(self):
        self.guild.me.guild_permissions = discord.Permissions.none()
        who = member(self.guild)
        await join_roles.joined(who)
        who.add_roles.assert_not_awaited()

    async def test_failure_keeps_setting(self):
        who = member(self.guild)
        who.add_roles.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'no')
        with mock.patch.object(join_roles.logger, 'warning') as warning:
            await join_roles.joined(who)
            await join_roles.joined(who)
        warning.assert_called_once()
        self.assertEqual(guild_settings.get(GUILD, 'join_roles'), [12, 10])

    async def test_outage_retried(self):
        who = member(self.guild)
        who.add_roles.side_effect = [OSError('끊김'), None]
        self.guild.found = [who]
        client = SimpleNamespace(get_guild=lambda gid: self.guild)
        await join_roles.joined(who)
        self.assertEqual(waiting(), [100])
        await join_roles.retry_failed(client)
        self.assertEqual((who.add_roles.await_count, waiting(), join_roles._failed), (2, [], set()))
        await join_roles.retry_failed(client)
        self.assertEqual(who.add_roles.await_count, 2)

    async def test_query_failure_retried(self):
        who = member(self.guild, pending=True)
        await join_roles.joined(who)
        with mock.patch.object(self.guild, 'query_members', mock.AsyncMock(side_effect=ConnectionResetError)):
            await join_roles.recheck(self.guild)
        self.assertEqual(join_roles._failed, {GUILD})

    async def test_role_deleted(self):
        join_roles.role_deleted(self.guild.get_role(12))
        self.assertEqual(guild_settings.get(GUILD, 'join_roles'), [10])
        row = guild_settings.history(GUILD)[0]
        self.assertEqual((row['source'], row['text']), ('bot', '입장 역할: 역할12 역할이 삭제돼 뺌'))
        join_roles.role_deleted(self.guild.get_role(13))
        self.assertEqual(len(guild_settings.history(GUILD)), 1)

    async def test_recheck(self):
        now = int(time.time())
        rows = [(GUILD, 100, now), (GUILD, 101, now), (GUILD, 102, now), (GUILD, 103, now - join_roles.PENDING_KEEP - 1),
                (8, 200, now)]
        db.executemany("INSERT INTO join_pending VALUES (?, ?, ?)", rows)
        join_roles._waiting.update((g, u) for g, u, _ in rows)
        agreed, still = member(self.guild, uid=100), member(self.guild, uid=101, pending=True)
        self.guild.found = [agreed, still]
        join_roles.expire()
        await join_roles.recheck(self.guild)
        self.assertEqual(self.given(agreed), [12, 10])
        still.add_roles.assert_not_awaited()
        # 102는 서버를 나갔고 103은 보관 기간이 지남. 200은 다른 서버라 그대로
        self.assertEqual(waiting(), [101, 200])
        self.assertEqual(join_roles._waiting, {(GUILD, 101), (8, 200)})


class SettingsCardTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear()

    async def test_card(self):
        view = settings.SettingsView(GUILD, 100)
        select = next(c for c in view.walk_children() if isinstance(c, discord.ui.RoleSelect))
        self.assertEqual(select.default_values, [])
        guild_settings.put(GUILD, 'join_roles', [12, 10])
        view = settings.SettingsView(GUILD, 100)
        select = next(c for c in view.walk_children() if isinstance(c, discord.ui.RoleSelect))
        self.assertEqual([v.id for v in select.default_values], [12, 10])
        self.assertEqual((select.min_values, select.max_values), (0, join_roles.MAX_ROLES))

    async def test_role_added_elsewhere_stays(self):
        guild_settings.put(GUILD, 'join_roles', [10])
        view = settings.SettingsView(GUILD, 100)
        guild_settings.put(GUILD, 'join_roles', [10, 12])
        interaction = mock.Mock(data={'values': ['14', '10']}, response=mock.AsyncMock())
        with mock.patch.object(join_roles, 'review', side_effect=lambda g, ids, m: (ids, None)), mock.patch.object(join_roles, 'label', return_value=''):
            await view.set_join_roles(interaction)
        self.assertEqual(guild_settings.get(GUILD, 'join_roles'), [10, 12, 14])


if __name__ == '__main__':
    unittest.main()
