import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import helpers  # noqa: F401

import discord

from commands import alerts, members, settings
from utils import guild_settings, visual
from utils.usage_db import db

GUILD = 9001
UID = 123456789012345678


def clear():
    db.execute("DELETE FROM guild_settings")
    db.execute("DELETE FROM settings_log")
    guild_settings._cache.clear()


def user(uid=UID, name='new_user', created=datetime(2024, 1, 2, tzinfo=timezone.utc), joined_at=None, bot=False, guild=None):
    return SimpleNamespace(id=uid, name=name, display_name=name, mention=f'<@{uid}>', bot=bot, guild=guild,
                           created_at=created, joined_at=joined_at,
                           display_avatar=SimpleNamespace(url='https://cdn.discordapp.com/embed/avatars/0.png'))


def custom_ids(view):
    return [item.custom_id for item in view.walk_children() if getattr(item, 'custom_id', None)]


class SpanTest(unittest.TestCase):
    def test_no_twelve_months(self):
        cases = {29: '29일', 30: '1개월', 60: '1개월 30일', 61: '2개월', 360: '11개월 25일', 364: '11개월 29일', 365: '1년', 725: '1년 11개월', 730: '2년'}
        for days, text in cases.items():
            self.assertEqual(members.span(timedelta(days=days)), text)


class MemberEventTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear()
        self.guild = helpers.FakeGuild(GUILD)
        self.guild.member_count = 12
        self.guild.features = []
        self.guild.me.guild_permissions = discord.Permissions.none()
        self.channel = helpers.FakeChannel(300, self.guild)
        self.guild.get_channel = lambda cid: self.channel if cid == 300 else None
        alert = alerts.Alerts.__new__(alerts.Alerts)
        client = SimpleNamespace(user=SimpleNamespace(id=1), get_guild=lambda gid: self.guild,
                                 get_cog=lambda name: alert if name == 'Alerts' else None,
                                 fetch_user=mock.AsyncMock(return_value=SimpleNamespace(banner=None)))
        alert.client = client
        self.cog = members.Members(client)
        patcher = mock.patch.object(discord, 'TextChannel', helpers.FakeChannel)
        patcher.start()
        self.addCleanup(patcher.stop)

    def texts(self):
        return [helpers.text_of(kw['view']) for _, kw in self.channel.sent]

    async def test_off_by_default(self):
        await self.cog.on_member_join(user(guild=self.guild))
        await self.cog.on_raw_member_remove(SimpleNamespace(guild_id=GUILD, user=user(guild=self.guild)))
        self.assertEqual(self.channel.sent, [])

    async def test_join_welcome_and_leave(self):
        for key in ('alert_join', 'alert_leave', 'welcome_channel'):
            guild_settings.put(GUILD, key, 300)
        await self.cog.on_member_join(user(guild=self.guild))
        joined = datetime.now(timezone.utc) - timedelta(days=40)
        await self.cog.on_raw_member_remove(SimpleNamespace(guild_id=GUILD, user=user(guild=self.guild, joined_at=joined)))
        welcome, join, leave = self.texts()
        self.assertEqual(welcome, f"### 환영합니다!\n<@{UID}>님은 **서버**의 12번째 멤버입니다.")
        self.assertEqual(self.channel.sent[0][1]['allowed_mentions'].users[0].id, UID)
        self.assertTrue(join.startswith(f"### 입장\n<@{UID}> new\\_user\n-# 12번째 멤버"))
        self.assertTrue(leave.startswith("### 퇴장"))
        self.assertIn("**머문 기간** 1개월 10일", leave)
        self.assertIn(f"ml:ban:{UID}", custom_ids(self.channel.sent[2][1]['view']))

    async def test_new_account_and_ban_card(self):
        view = members.join_layout(user(created=datetime.now(timezone.utc) - timedelta(days=2)))
        self.assertTrue(helpers.text_of(view).startswith("### 새 계정 입장"))
        self.assertEqual(view.children[0].accent_colour, visual.colour('new_account'))
        ban = members.leave_layout(user(), 'ban', actor=user(uid=UID + 1, name='mod'), reason='도배')
        self.assertIn("**사유** 도배", helpers.text_of(ban))
        self.assertEqual(custom_ids(ban), [f"ml:info:{UID}", f"ml:unban:{UID}"])

    async def test_custom_welcome_text(self):
        guild_settings.put(GUILD, 'welcome_channel', 300)
        guild_settings.put(GUILD, 'welcome_text', "{이름}님 환영합니다. {서버} {인원}명")
        await self.cog.on_member_join(user(guild=self.guild))
        self.assertEqual(self.texts(), ["new\\_user님 환영합니다. 서버 12명"])

    async def test_join_recorded_when_discord_unreachable(self):
        guild_settings.put(GUILD, 'alert_join', 300)
        self.cog.client.fetch_user = mock.AsyncMock(side_effect=OSError('끊김'))
        await self.cog.on_member_join(user(guild=self.guild))
        self.assertTrue(self.texts()[0].startswith("### 입장"))

    async def test_deleted_channel_turns_off(self):
        guild_settings.put(GUILD, 'alert_join', 301)
        await self.cog.on_member_join(user(guild=self.guild))
        self.assertEqual(guild_settings.get(GUILD, 'alert_join'), 0)

    async def test_prepare_drops_invites_when_off(self):
        self.cog.invites[GUILD] = {'abc': 1}
        await self.cog.prepare(self.guild)
        self.assertNotIn(GUILD, self.cog.invites)


class UnbanTest(unittest.IsolatedAsyncioTestCase):
    def interaction(self, perms):
        guild = SimpleNamespace(unban=mock.AsyncMock(), me=SimpleNamespace(guild_permissions=discord.Permissions.all()))
        return SimpleNamespace(guild=guild, user=SimpleNamespace(guild_permissions=perms),
                               edit_original_response=mock.AsyncMock(), response=SimpleNamespace(defer=mock.AsyncMock()))

    async def test_needs_ban_permission(self):
        interaction = self.interaction(discord.Permissions.none())
        await members.UnbanConfirm(user()).confirm(interaction)
        interaction.guild.unban.assert_not_awaited()

    async def test_unbans(self):
        interaction = self.interaction(discord.Permissions(ban_members=True))
        await members.UnbanConfirm(user()).confirm(interaction)
        interaction.guild.unban.assert_awaited_once()
        self.assertTrue(helpers.text_of(interaction.edit_original_response.call_args.kwargs['view']).endswith("차단 해제"))


class BanTest(unittest.IsolatedAsyncioTestCase):
    async def test_checks_role_order_of_uncached_member(self):
        target = SimpleNamespace(id=UID, top_role=5)
        guild = SimpleNamespace(owner_id=1, get_member=lambda uid: None, fetch_member=mock.AsyncMock(return_value=target),
                                ban=mock.AsyncMock(),
                                me=SimpleNamespace(guild_permissions=discord.Permissions.all(), top_role=9))
        interaction = SimpleNamespace(guild=guild, response=SimpleNamespace(defer=mock.AsyncMock()),
                                      edit_original_response=mock.AsyncMock(),
                                      user=SimpleNamespace(id=2, guild_permissions=discord.Permissions(ban_members=True), top_role=3))
        await members.BanConfirm(user()).confirm(interaction)
        guild.ban.assert_not_awaited()
        self.assertIn("내 역할보다", helpers.text_of(interaction.edit_original_response.call_args.kwargs['view']))


class ButtonTest(unittest.IsolatedAsyncioTestCase):
    def interaction(self, **guild):
        interaction = mock.MagicMock(spec=discord.Interaction)
        interaction.extras = {}
        interaction.guild = SimpleNamespace(get_member=lambda uid: None, **guild)
        interaction.response.defer = mock.AsyncMock()
        interaction.response.is_done = lambda: interaction.response.defer.await_count > 0
        interaction.followup.send = mock.AsyncMock()
        interaction.client.fetch_user = mock.AsyncMock(return_value=user())
        return interaction

    async def test_unknown_member_deferred_first(self):
        missing = discord.NotFound(SimpleNamespace(status=404, reason=''), '')
        interaction = self.interaction(fetch_member=mock.AsyncMock(side_effect=missing))
        await members.MemberAction('mute', UID).callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertIn("서버에 없는 사용자입니다.", helpers.text_of(interaction.followup.send.call_args.kwargs['view']))

    async def test_network_error_is_not_missing_member(self):
        interaction = self.interaction(fetch_member=mock.AsyncMock(side_effect=OSError('끊김')))
        with self.assertLogs('mongsil-bot.errors', 'ERROR'):
            await members.MemberAction('mute', UID).callback(interaction)
        self.assertIn("오류가 발생했습니다.", helpers.text_of(interaction.followup.send.call_args.kwargs['view']))
        interaction.edit_original_response.assert_not_called()

    async def test_view_error_keeps_card_and_answers(self):
        interaction = self.interaction()
        interaction.response.send_message = mock.AsyncMock()
        view = settings.CooldownLayoutView()
        with self.assertLogs('mongsil-bot.errors', 'ERROR'):
            await view.on_error(interaction, RuntimeError('오류'), discord.ui.Button())
        self.assertTrue(interaction.response.send_message.call_args.kwargs['ephemeral'])


class MembersModalTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear()
        self.guild = helpers.FakeGuild(GUILD)
        self.guild.me.guild_permissions = discord.Permissions.all()
        self.hidden = helpers.FakeChannel(301, self.guild)
        self.hidden.perms = discord.Permissions.none()
        self.channels = {300: helpers.FakeChannel(300, self.guild), 301: self.hidden}
        self.guild.get_channel = self.channels.get
        self.view = settings.SettingsView(GUILD, 300)
        patcher = mock.patch.object(discord, 'TextChannel', helpers.FakeChannel)
        patcher.start()
        self.addCleanup(patcher.stop)

    def interaction(self, manage=True):
        return SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=7, display_name='관리자'),
                               permissions=discord.Permissions(manage_guild=manage),
                               client=SimpleNamespace(get_cog=lambda name: None),
                               response=SimpleNamespace(edit_message=mock.AsyncMock(), send_message=mock.AsyncMock()))

    def modal(self, join=None, leave=None, welcome=None, text=None):
        modal = settings.MembersModal(self.view, self.guild)
        for key, cid in (('alert_join', join), ('alert_leave', leave), ('welcome_channel', welcome)):
            modal.selects[key]._values = [SimpleNamespace(id=cid, name=f'채널{cid}')] if cid else []
        modal.text._value = members.WELCOME_DEFAULT if text is None else text
        return modal

    async def test_saves_and_logs(self):
        await self.modal(join=300, text="안녕하세요 {멘션}").on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'alert_join'), 300)
        self.assertEqual(guild_settings.get(GUILD, 'welcome_text'), "안녕하세요 {멘션}")
        log = [r['text'] for r in db.execute("SELECT text FROM settings_log ORDER BY rowid")]
        self.assertEqual(log, ["멤버 입장 알림: #채널300", "환영 문구 변경"])
        self.assertIn("**멤버 입장** <#300>", helpers.text_of(self.view))

    async def test_default_text_and_hidden_channel_kept(self):
        guild_settings.put(GUILD, 'alert_leave', 301)
        await self.modal().on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'alert_leave'), 301)
        self.assertEqual(guild_settings.get(GUILD, 'welcome_text'), '')
        self.assertIsNone(db.execute("SELECT 1 FROM settings_log").fetchone())

    async def test_keeps_changes_made_while_open(self):
        guild_settings.put(GUILD, 'alert_join', 300)
        modal = self.modal(join=300, leave=300)
        self.channels[302] = helpers.FakeChannel(302, self.guild)
        guild_settings.put(GUILD, 'alert_join', 302)
        guild_settings.put(GUILD, 'welcome_channel', 302)
        guild_settings.put(GUILD, 'welcome_text', '어서 오세요')
        await modal.on_submit(self.interaction())
        self.assertEqual([guild_settings.get(GUILD, k) for k in ('alert_join', 'alert_leave', 'welcome_channel', 'welcome_text')],
                         [302, 300, 302, '어서 오세요'])
        guild_settings.put(GUILD, 'alert_join', 301)
        modal = self.modal(leave=300, welcome=302)
        guild_settings.put(GUILD, 'alert_join', 302)
        await modal.on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'alert_join'), 302)

    async def test_refuses_without_bot_permission(self):
        await self.modal(welcome=301).on_submit(self.interaction())
        self.assertEqual(guild_settings.get(GUILD, 'welcome_channel'), 0)

    async def test_refuses_without_permission(self):
        interaction = self.interaction(manage=False)
        await self.modal(join=300).on_submit(interaction)
        self.assertEqual(guild_settings.get(GUILD, 'alert_join'), 0)
        interaction.response.send_message.assert_awaited_once()
