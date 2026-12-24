import asyncio
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import discord
import helpers

from commands import account, results
from utils import accounts, cards, guild_settings, result_feeds
from utils.errors import APIError, NotFoundError, RateLimitError, ServiceDownError
from utils.usage_db import db

GUILD, OTHER = 1, 2
CHANNEL = {GUILD: 300, OTHER: 400}


def game(gid, rank=2, ago=60, before=5000, after=5042, mode=3):
    start = datetime.fromtimestamp(time.time() - ago - 900, timezone.utc).isoformat()
    return {'gameId': gid, 'matchingMode': mode, 'gameRank': rank, 'mmrBefore': before, 'mmrAfter': after, 'seasonId': 43,
            'characterNum': 6, 'bestWeapon': 8, 'playerKill': 5, 'playerAssistant': 8, 'startDtm': start, 'playTime': 900,
            'nickname': 'foo'}


class ResultsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for table in ('result_feeds', 'accounts', 'guild_settings'):
            db.execute(f"DELETE FROM {table}")
        guild_settings._cache.clear()
        for gid in (GUILD, OTHER):
            guild_settings.put(gid, 'result_mode', 'only')
            guild_settings.put(gid, 'result_channels', [CHANNEL[gid]])
        for user, uid in ((7, 'u7'), (8, 'u7'), (9, 'u9')):
            accounts.save(user, uid, 'foo')
        # 채널과 그 채널을 볼 수 없는 유저의 쌍
        self.hidden = set()
        self.guilds = {g: SimpleNamespace(id=g, unavailable=False, get_member=lambda uid: uid, get_channel=lambda c: SimpleNamespace(
            permissions_for=lambda m: SimpleNamespace(view_channel=(c, m) not in self.hidden))) for g in (GUILD, OTHER)}
        self.reply = {'code': 200, 'message': 'Success', 'userGames': []}
        self.client = mock.Mock(get_guild=self.guilds.get, api_client=SimpleNamespace(get=mock.AsyncMock(side_effect=self.answer)))
        self.cog = results.Results(self.client)
        self.post = self.cog.post = mock.AsyncMock(return_value=True)
        for target, value in (('render', mock.AsyncMock(return_value=b'x')), ('character_art', mock.AsyncMock(return_value=None))):
            patcher = mock.patch.object(cards, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def answer(self, url, **kwargs):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def enable(self, *pairs, mode='all', since=3600, channel=None):
        for gid, user in pairs:
            cid = channel or CHANNEL[gid]
            result_feeds.put(gid, cid, user, mode)
            db.execute("UPDATE result_feeds SET since = ? WHERE channel_id = ? AND user_id = ?", (time.time() - since, cid, user))

    async def poll(self, *games):
        self.reply = {'code': 200, 'message': 'Success', 'userGames': list(games)}
        self.cog.due.clear()
        await self.cog.poll()

    async def test_posts_once_per_channel(self):
        self.enable((GUILD, 7), (GUILD, 8), (OTHER, 7))
        await self.poll(game(12), game(11))
        self.assertEqual(sorted(c.args[1] for c in self.post.await_args_list), [300, 300, 400, 400])
        await self.poll(game(12), game(11))
        self.assertEqual(self.post.await_count, 4)
        result_feeds.remove(300, 7)
        await self.poll(game(12), game(11))
        self.assertEqual(self.post.await_count, 4)

    async def test_retries_failed_post_in_order(self):
        self.enable((GUILD, 7))
        self.post.side_effect = [True, False]
        await self.poll(game(13), game(12), game(11))
        self.assertEqual(self.post.await_count, 2)
        self.post.side_effect = None
        await self.poll(game(13), game(12), game(11))
        self.assertEqual(self.post.await_count, 4)

    async def test_retries_when_rank_lookup_fails(self):
        self.enable((GUILD, 7))
        with mock.patch.object(results, 'tier_after', mock.AsyncMock(side_effect=APIError('시간 초과'))):
            await self.poll(game(12))
        self.post.assert_not_awaited()
        self.cog.resume = 0
        await self.poll(game(12))
        self.assertEqual(self.post.await_count, 1)

    async def test_skips_old_normal_and_before_enable(self):
        self.enable((GUILD, 7), since=600)
        await self.poll(game(13, mode=2), game(12, ago=1200), game(11, ago=4000))
        self.post.assert_not_awaited()

    async def test_zero_rp_game_is_posted(self):
        self.enable((GUILD, 7))
        await self.poll(game(12, before=5000, after=0) | {'mmrLossEntryCost': -68}, game(11, before=20, after=0))
        self.assertEqual(self.post.await_count, 2)

    async def test_top3(self):
        self.enable((GUILD, 7), mode='top3')
        await self.poll(game(12, rank=4), game(11, rank=3))
        self.assertEqual(self.post.await_count, 1)

    async def test_same_channel_mixed_modes(self):
        self.enable((GUILD, 7), mode='top3')
        self.enable((GUILD, 8))
        await self.poll(game(12, rank=7))
        self.assertEqual(self.post.await_count, 1)

    async def test_left_member_is_removed(self):
        self.enable((GUILD, 7))
        self.guilds[GUILD].get_member = lambda uid: None
        self.guilds[GUILD].fetch_member = mock.AsyncMock(side_effect=discord.NotFound(mock.Mock(status=404, reason=''), ''))
        await self.poll(game(12))
        self.post.assert_not_awaited()
        self.assertIsNone(result_feeds.get(300, 7))

    async def test_member_who_cannot_view_channel_is_skipped(self):
        self.enable((GUILD, 7), (OTHER, 7))
        self.hidden = {(300, 7)}
        await self.poll(game(12))
        self.assertEqual([c.args[1] for c in self.post.await_args_list], [400])
        self.hidden.clear()
        await self.poll(game(12))
        self.assertEqual([c.args[1] for c in self.post.await_args_list], [400, 300])

    async def test_left_member_of_lost_account_is_removed(self):
        self.enable((GUILD, 7), (OTHER, 7))
        self.guilds[GUILD].get_member = lambda uid: None
        self.guilds[GUILD].fetch_member = mock.AsyncMock(side_effect=discord.NotFound(mock.Mock(status=404, reason=''), ''))
        with mock.patch.object(account, 'with_account', mock.AsyncMock(side_effect=NotFoundError('없음'))):
            await self.poll()
        self.assertEqual((result_feeds.get(300, 7), result_feeds.get(400, 7)), (None, 'all'))

    async def test_removed_guild_is_forgotten(self):
        self.enable((GUILD, 7), (OTHER, 7))
        del self.guilds[OTHER]
        await self.poll(game(12))
        self.assertEqual(self.post.await_count, 1)
        self.assertEqual({f.guild_id for feeds in result_feeds.active().values() for f in feeds}, {GUILD})

    async def test_no_channel_makes_no_request(self):
        self.enable((GUILD, 7))
        guild_settings.put(GUILD, 'result_mode', 'off')
        await self.poll(game(12))
        self.client.api_client.get.assert_not_awaited()

    async def test_pause_after_errors(self):
        self.enable((GUILD, 7))
        for error, wait in ((APIError('점검'), 60), (ServiceDownError('점검'), 120), (RateLimitError('한도'), 240)):
            self.reply, self.cog.resume = error, 0
            self.cog.due.clear()
            await self.cog.poll()
            self.assertAlmostEqual(self.cog.resume - time.monotonic(), wait, delta=2)

    async def test_lost_account(self):
        self.enable((GUILD, 7))
        with mock.patch.object(account, 'with_account', mock.AsyncMock(side_effect=NotFoundError('없음'))):
            await self.poll()
        self.assertIn('/계정에서 다시 등록', helpers.text_of(results.ResultView(GUILD, 300, 7, 'foo', 'u7' in self.cog.lost)))
        result_feeds.remove(300, 7)
        await self.cog.poll()
        self.assertIn('u7', self.cog.lost)

    async def test_relink_moves_everyone(self):
        accounts.relink(7, 'new')
        self.assertEqual([accounts.get(u)[0] for u in (7, 8, 9)], ['new', 'new', 'u9'])

    async def test_changed_account_starts_over(self):
        self.enable((GUILD, 7))
        result_feeds.restart(7)
        await self.poll(game(12))
        self.post.assert_not_awaited()

    async def test_top_tier_needs_place(self):
        top = game(12, after=8400)
        for rank, tier in (({'serverRank': 200, 'serverCode': 10}, '이터니티'), ({'serverRank': 2000, 'serverCode': 10}, '미스릴'), (None, '')):
            with mock.patch.object(results, 'fetch_user_rank', mock.AsyncMock(return_value=rank)):
                self.assertEqual(await results.tier_after(self.client, 'u7', top), tier)

    async def test_text_when_card_fails(self):
        with mock.patch.object(cards, 'render', mock.AsyncMock(return_value=None)):
            view = await results.result_layout('foo_bar', game(1, before=5042, after=5000), '골드 1')
        self.assertIn('**2위** -42 RP', helpers.text_of(view))
        self.assertIn('foo\\_bar', helpers.text_of(view))

    def press(self, view, label):
        button = next(i for i in view.walk_children() if isinstance(i, discord.ui.Button) and i.label == label)
        interaction = self.interaction(300)
        return button.callback(interaction), interaction

    async def test_buttons(self):
        view = results.ResultView(GUILD, 300, 7, 'foo')
        self.assertIn('꺼짐', helpers.text_of(view))
        for label, mode in (('켜기', 'all'), ('3위 이내일 때만', 'top3'), ('끄기', None)):
            action, interaction = self.press(view, label)
            await action
            interaction.response.edit_message.assert_awaited_once()
            self.assertEqual(result_feeds.get(300, 7), mode)
        guild_settings.put(GUILD, 'result_mode', 'off')
        action, interaction = self.press(view, '켜기')
        await action
        interaction.response.edit_message.assert_not_awaited()
        self.assertIsNone(result_feeds.get(300, 7))

    async def test_channel_limit_per_member(self):
        for i in range(result_feeds.MAX_CHANNELS):
            result_feeds.put(OTHER, 500 + i, 7, 'all')
        view = results.ResultView(GUILD, 300, 7, 'foo')
        action, interaction = self.press(view, '켜기')
        await action
        interaction.response.edit_message.assert_not_awaited()
        self.assertIsNone(result_feeds.get(300, 7))
        result_feeds.remove(500, 7)
        action, _ = self.press(view, '켜기')
        await action
        result_feeds.put(OTHER, 500, 7, 'all')
        action, _ = self.press(view, '3위 이내일 때만')
        await action
        self.assertEqual(result_feeds.get(300, 7), 'top3')

    async def test_off_and_on_keeps_next_check(self):
        self.enable((GUILD, 7))
        await self.poll()
        result_feeds.remove(300, 7)
        await self.cog.poll()
        self.enable((GUILD, 7))
        await self.cog.poll()
        self.assertEqual(self.client.api_client.get.await_count, 1)

    def interaction(self, channel, hidden=()):
        guild = SimpleNamespace(get_channel=lambda c: SimpleNamespace(
            mention=f'<#{c}>', permissions_for=lambda m: SimpleNamespace(view_channel=c not in hidden)))
        return SimpleNamespace(guild_id=GUILD, channel_id=channel, guild=guild, user=SimpleNamespace(id=7),
                               response=SimpleNamespace(edit_message=mock.AsyncMock(), send_message=mock.AsyncMock()))

    def test_only_channels_turned_on(self):
        guild_settings.put(GUILD, 'result_channels', [300, 301])
        self.assertIsNone(results.closed(self.interaction(301)))
        self.assertEqual(results.closed(self.interaction(302)), '<#300> <#301> 채널에서 사용해주세요.')
        self.assertEqual(results.closed(self.interaction(302, hidden=(300,))), '<#301> 채널에서 사용해주세요.')
        guild_settings.put(GUILD, 'result_mode', 'off')
        self.assertEqual(results.closed(self.interaction(300)), results.NO_CHANNEL)

    async def test_several_channels(self):
        guild_settings.put(GUILD, 'result_channels', [300, 301])
        self.enable((GUILD, 7))
        self.enable((GUILD, 7), channel=301, mode='top3')
        await self.poll(game(12, rank=7), game(11, rank=1))
        self.assertEqual(sorted(c.args[1] for c in self.post.await_args_list), [300, 300, 301])
        guild_settings.put(GUILD, 'result_channels', [301])
        result_feeds.prune(GUILD)
        self.assertEqual((result_feeds.get(300, 7), result_feeds.get(301, 7)), (None, 'top3'))
        self.enable((OTHER, 7))
        guild_settings.put(GUILD, 'result_mode', 'off')
        result_feeds.prune(GUILD)
        self.assertEqual((result_feeds.get(301, 7), result_feeds.get(400, 7)), (None, 'all'))

    async def test_missing_channel_or_permission_turns_off(self):
        guild_settings.put(GUILD, 'result_channels', [300, 301])
        self.enable((GUILD, 7))
        self.enable((GUILD, 7), channel=301)
        blocked = mock.Mock(spec=discord.TextChannel)
        blocked.send = mock.AsyncMock(side_effect=discord.Forbidden(mock.Mock(status=403, reason=''), ''))
        guild = SimpleNamespace(id=GUILD, get_channel={300: blocked}.get)
        post = results.Results(self.client).post
        self.assertFalse(await post(guild, 300, discord.ui.LayoutView()))
        self.assertEqual((guild_settings.result_channels(GUILD), result_feeds.get(300, 7)), ([301], None))
        self.assertFalse(await post(guild, 301, discord.ui.LayoutView()))
        self.assertEqual((guild_settings.get(GUILD, 'result_mode'), result_feeds.get(301, 7)), ('off', None))
        blocked.send.reset_mock()
        self.assertFalse(await post(guild, 300, discord.ui.LayoutView()))
        blocked.send.assert_not_awaited()

    async def test_slow_account_does_not_hold_other_accounts(self):
        self.enable((GUILD, 7), (OTHER, 9))
        checked = []

        async def check(uid, feeds):
            checked.append(uid)
            await asyncio.sleep(60 if uid == 'u7' else 0)
            return time.time()
        self.cog.check = check
        with mock.patch.object(results, 'CHECK_LIMIT', 0.01):
            await self.cog.poll()
            await self.cog.poll()
        self.assertEqual(sorted(checked), ['u7', 'u9'])
        self.assertEqual((self.cog.resume, self.cog.errors), (0, 0))

    async def test_result_cut_by_time_limit_is_sent_later(self):
        self.enable((GUILD, 7))
        sent = []

        async def post(guild, channel_id, view):
            sent.append(channel_id)
            await asyncio.sleep(60 if len(sent) == 1 else 0)
            return True
        self.cog.post = post
        with mock.patch.object(results, 'CHECK_LIMIT', 0.05):
            for count in (1, 2, 2):
                await self.poll(game(11))
                self.assertEqual(len(sent), count)

    async def test_new_account_waits_behind_due_accounts(self):
        self.enable((GUILD, 7), (OTHER, 9))
        self.cog.check = mock.AsyncMock(return_value=time.time())
        self.cog.due = {'u7': time.monotonic() - 10}
        await self.cog.poll()
        await self.cog.poll()
        self.assertEqual([c.args[0] for c in self.cog.check.await_args_list], ['u7', 'u9'])

    async def test_slow_member_lookups_still_post_everywhere(self):
        channels = [300, 301, 302, 303]
        guild_settings.put(GUILD, 'result_channels', channels)
        for channel in channels:
            self.enable((GUILD, 7), channel=channel)

        async def fetch(uid):
            await asyncio.sleep(0.06)
            return uid
        self.guilds[GUILD].get_member = lambda uid: None
        self.guilds[GUILD].fetch_member = fetch
        with mock.patch.object(results, 'CHECK_LIMIT', 0.15):
            for _ in channels:
                await self.poll(game(11))
        self.assertEqual(sorted(c.args[1] for c in self.post.await_args_list), channels)

    async def test_dashboard_shares_member_lookup(self):
        from web import server
        answer = asyncio.Event()

        async def fetch(uid):
            await answer.wait()
            return uid
        guild = SimpleNamespace(id=GUILD, fetch_member=mock.AsyncMock(side_effect=fetch))
        waiting = [asyncio.create_task(server.lookup_member(guild, uid)) for uid in (5, 5, 5, 6)]
        await asyncio.sleep(0)
        waiting[0].cancel()
        await asyncio.sleep(0)
        answer.set()
        self.assertEqual(await asyncio.gather(*waiting[1:]), [5, 5, 6])
        self.assertEqual(guild.fetch_member.await_count, 2)
        await asyncio.sleep(0)
        self.assertEqual(server.lookups, {})
        await server.lookup_member(guild, 5)
        self.assertEqual(guild.fetch_member.await_count, 3)

    async def test_dashboard_turns_channels_on_and_off(self):
        from web import server
        db.execute("DELETE FROM guild_settings")
        guild_settings._cache.clear()
        channels = {c: helpers.FakeChannel(c) for c in (300, 301)}
        channels[301].perms = discord.Permissions(view_channel=True, send_messages=True)
        guild = SimpleNamespace(id=GUILD, get_channel=channels.get)
        groups = [{'name': None, 'channels': [{'id': c, 'name': f'채널{c}'} for c in channels]}]

        async def save(mode, *ids):
            body = {'key': 'result_scope', 'value': {'mode': mode, 'channels': [str(i) for i in ids]}}
            request = mock.MagicMock(headers={}, json=mock.AsyncMock(return_value=body))
            request.__getitem__.return_value = {'user_id': 5, 'username': '관리자'}
            with mock.patch.multiple(server, managed_guild=mock.AsyncMock(return_value=guild), check_csrf=mock.Mock(),
                                     verify_manager=mock.AsyncMock(return_value=None), channel_groups=mock.Mock(return_value=groups)):
                return (await server.save_setting(request)).status
        self.assertEqual(await save('only', 300, 301), 409)
        self.assertEqual(await save('only'), 400)
        self.assertEqual(await save('only', 300), 200)
        self.assertEqual(guild_settings.result_channels(GUILD), [300])
        self.enable((GUILD, 7))
        self.assertEqual(await save('off', 300), 200)
        self.assertIsNone(result_feeds.get(300, 7))
        self.assertEqual([r['text'] for r in guild_settings.history(GUILD)][:2], ['경기 결과 채널: 끔', '경기 결과 채널: #채널300'])

    async def test_uses_skin_of_the_game(self):
        await results.result_layout('foo', {**game(1), 'skinCode': 1006002}, '골드 1')
        cards.character_art.assert_awaited_once_with(6, 1006002)

    async def test_gain_from_zero(self):
        with mock.patch.object(cards, 'render', mock.AsyncMock(return_value=None)):
            view = await results.result_layout('foo', game(1, before=0, after=45), '아이언 4')
        self.assertIn('+45 RP', helpers.text_of(view))

    def test_card_draws(self):
        for place, gain, nick in ((1, 0, 'a'), (18, -1234, '가나다라마바사아자차카타파하가나')):
            self.assertTrue(cards.result_card(nick, place, gain, '양손검 데비&마를렌, 12킬 24어시', '메테오라이트 4', '7,412 RP', '7', None))


if __name__ == '__main__':
    unittest.main()
