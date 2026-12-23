import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import CODE, FakeChannel, FakeClient, FakeGuild, add_board, board, db, edited_text, reset, t, text_of

import discord


class ChannelListTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset()

    def test_permission_check(self):
        full = discord.Permissions(view_channel=True, send_messages=True, read_message_history=True,
                                   attach_files=True)
        user = discord.Permissions(view_channel=True, send_messages=True)
        self.assertTrue(t.channel_allowed(user, full))
        self.assertFalse(t.channel_allowed(discord.Permissions(view_channel=True), full))
        for missing in ('view_channel', 'send_messages', 'read_message_history', 'attach_files'):
            bot = discord.Permissions(full.value)
            setattr(bot, missing, False)
            self.assertFalse(t.channel_allowed(user, bot), missing)

    async def test_failed_guild_left_out_and_cached(self):
        ok, gone, other = FakeGuild(1, '나 서버'), FakeGuild(2, '가 서버'), FakeGuild(3, '다 서버')
        ok.fetch_member = mock.AsyncMock(return_value=object())
        gone.fetch_member = mock.AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason=''), ''))
        other.fetch_member = mock.AsyncMock(return_value=object())
        client = FakeClient()
        client.guilds = {1: ok, 2: gone, 3: other}
        db.execute("INSERT INTO command_log (ts, guild_id, user_id, command, status) VALUES (0, 1, 7, '대회', 'ok')")
        db.execute("INSERT INTO command_log (ts, guild_id, user_id, command, status) VALUES (0, 2, 7, '대회', 'ok')")
        db.execute("INSERT INTO command_log (ts, guild_id, user_id, command, status) VALUES (0, 3, 7, '대회', 'ok')")
        db.execute("INSERT INTO command_log (ts, guild_id, user_id, command, status) VALUES (0, 9, 7, '대회', 'ok')")
        chans = [{'id': '5', 'name': '결과'}]
        with mock.patch.object(t, 'guild_channels', return_value=chans):
            result = await t.channel_list(client, 7)
            again = await t.channel_list(client, 7)
        self.assertEqual([g['name'] for g in result['guilds']], ['나 서버', '다 서버'])
        self.assertIs(again, result)
        ok.fetch_member.assert_awaited_once()


class RefreshTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset()
        self.ch = FakeChannel(101)
        self.cog = t.Tournament(FakeClient(self.ch))
        patcher = mock.patch.object(t, 'fetch_info_image', mock.AsyncMock(return_value=b'info'))
        self.info = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_one_refresh_per_board(self):
        mid = add_board(self.ch)
        gate, calls = asyncio.Event(), []

        async def tick(row):
            calls.append(row['message_id'])
            await gate.wait()

        with mock.patch.object(self.cog, 'tick', tick):
            first = asyncio.create_task(self.cog.refresh(mid))
            await asyncio.sleep(0)
            await asyncio.gather(self.cog.refresh(mid), self.cog.refresh(mid))
            self.assertEqual(calls, [mid])
            gate.set()
            await first
        self.assertEqual(calls, [mid, mid])

    async def test_no_requests_to_discord_without_permission(self):
        t.copy_set(101, 1, CODE, 'A')
        mid = add_board(self.ch)
        self.ch.guild.me = object()
        self.ch.perms = discord.Permissions(view_channel=True, read_message_history=True, send_messages=True)
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(played=1, version=2))), \
                mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')) as image:
            await self.cog.refresh(mid)
            self.assertFalse(await self.cog.show_board(self.ch, {'code': CODE, 'group': 'B'}, (None, 0)))
            image.assert_not_called()
            self.assertEqual((self.ch.sent, self.ch.edits), ([], []))
            self.ch.perms = discord.Permissions.all()
            await self.cog.refresh(mid)
        self.assertEqual(len(self.ch.sent), 1)

    async def test_repeated_changes_are_merged(self):
        gate, calls = asyncio.Event(), []

        async def sync(code):
            calls.append(code)
            await gate.wait()

        with mock.patch.object(self.cog, 'sync_code', sync), mock.patch.object(t, 'CHANGED_SECONDS', 0):
            first = asyncio.create_task(self.cog.on_changed(CODE))
            await asyncio.sleep(0)
            for _ in range(20):
                await self.cog.on_changed(CODE)
            other = asyncio.create_task(self.cog.on_changed('ZZZZZZ'))
            await asyncio.sleep(0)
            self.assertEqual(calls, [CODE, 'ZZZZZZ'])
            gate.set()
            await asyncio.gather(first, other)
        self.assertEqual(sorted(calls), sorted([CODE, CODE, 'ZZZZZZ']))
        self.assertEqual(self.cog._changed, {})

    async def test_notice_edited_only_when_changed(self):
        t.copy_set(101, 1, CODE, 'A')
        mid = add_board(self.ch, notice=None)
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=t.UNCHANGED)):
            await self.cog.refresh(mid)
            await self.cog.refresh(mid)
        # 배포 전 보드는 첫 tick에서 한 번만 새 형식으로 고침
        self.assertEqual(len(self.ch.edits), 1)
        b = board(version=2)
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=b)):
            await self.cog.refresh(mid)
        self.assertEqual(len(self.ch.edits), 1)
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value={**b, 'version': 3, 'plannedRounds': 5})):
            await self.cog.refresh(mid)
        self.assertEqual(len(self.ch.edits), 2)

    async def test_round_messages_leave_notice(self):
        t.copy_set(101, 1, CODE, 'A')
        mid = add_board(self.ch)
        t.live_note(mid, t.notice_key(board()))
        nxt = {'roundNo': 2, 'main': '비', 'sub': None, 'bans': []}

        def buttons(view):
            return [i for i in view.walk_children() if isinstance(i, discord.ui.Button)]

        with mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')):
            with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(played=1, version=2, next=nxt))):
                await self.cog.refresh(mid)
            self.assertEqual(self.ch.edits, [])
            view = self.ch.sent[-1][1]['view']
            self.assertIn("2라운드 | 날씨 비", text_of(view))
            self.assertEqual(len(buttons(view)), 1)
            with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(played=4, version=3, ended=True))):
                await self.cog.refresh(mid)
        self.assertEqual(len(self.ch.sent), 2)
        self.assertEqual(len(buttons(self.ch.sent[-1][1]['view'])), 1)
        # 끝나면 정보 이미지와 순위표 버튼만 남김
        ended = [e for e in self.ch.edits if e[0] == mid][-1][1]
        self.assertNotIn('attachments', ended)
        self.assertEqual(text_of(ended['view']), "")
        self.assertTrue(any(isinstance(i, discord.ui.MediaGallery) for i in ended['view'].walk_children()))

    async def test_replay_codes_under_final_ranking(self):
        mid = add_board(self.ch)
        replays = [{'roundNo': 1, 'gameId': 12345678}, {'roundNo': 2, 'gameId': 23456789}]
        ended = {**board(played=4, version=3, ended=True), 'replays': replays}
        with mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')):
            with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=ended)):
                await self.cog.refresh(mid)
                await self.cog.refresh(mid)
        # 최종 순위 이미지 한 장에 게임 ID를 붙이고 따로 보내지 않음
        self.assertEqual(len(self.ch.sent), 1)
        self.assertEqual(text_of(self.ch.sent[-1][1]['view']), "-# 리플레이 코드\n1R `12345678`   2R `23456789`")
        self.assertIsNone(t.live_get(mid))
        self.assertEqual(edited_text(self.ch, mid), "### 테스트 대회\n-# 경기가 끝났습니다.")

    async def test_no_replay_codes_without_replays(self):
        for replays in (None, [], [{'roundNo': 1, 'gameId': None}]):
            mid = add_board(self.ch)
            sent = len(self.ch.sent)
            ended = {**board(played=4, version=3, ended=True), 'replays': replays}
            if replays is None:
                del ended['replays']
            with mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')):
                with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=ended)):
                    await self.cog.refresh(mid)
            self.assertEqual(len(self.ch.sent), sent + 1)
            self.assertEqual(text_of(self.ch.sent[-1][1]['view']), "")
            self.assertIsNone(t.live_get(mid))

    async def test_notice_info_image(self):
        t.copy_set(101, 1, CODE, 'A')
        nxt = {'roundNo': 1, 'main': '비', 'sub': None, 'bans': []}
        await self.cog.start(self.ch, 1, board(next=nxt), None, 5)
        mid, kwargs = self.ch.sent[0]
        galleries = [i for i in kwargs['view'].walk_children() if isinstance(i, discord.ui.MediaGallery)]
        self.assertEqual((len(self.ch.sent), len(galleries), len(kwargs['files'])), (1, 1, 1))
        self.assertNotIn("포인트제", text_of(kwargs['view']))
        # 다음 라운드 줄이 빠지면 안내 이미지를 다시 받아 고침
        with mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')), \
                mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(played=1, version=2))):
            await self.cog.refresh(mid)
        edit = [e for e in self.ch.edits if e[0] == mid][-1][1]
        self.assertEqual(len(edit['attachments']), 1)
        self.assertEqual(self.info.await_count, 2)
        await self.cog.stop(t.live_get(mid), 'unlinked')
        stopped = [e for e in self.ch.edits if e[0] == mid][-1][1]
        self.assertNotIn('attachments', stopped)
        self.assertEqual(text_of(stopped['view']), "-# 이 채널에는 더 이상 순위를 올리지 않습니다.")

    async def test_info_image_failure_keeps_round_state(self):
        t.copy_set(101, 1, CODE, 'A')
        mid = add_board(self.ch)
        self.info.side_effect = t.ServiceDownError("down", "down")
        with mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')), \
                mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(played=1, version=2))):
            await self.cog.refresh(mid)
            await self.cog.refresh(mid)
        self.assertEqual(len(self.ch.sent), 1)
        self.assertEqual(t.live_get(mid)['last_round'], 1)

    async def test_text_fixed_while_info_image_fails(self):
        t.copy_set(101, 1, CODE, 'A')
        mid = add_board(self.ch)
        t.live_note(mid, t.notice_key(board(), t.IMAGE))
        self.info.side_effect = t.ServiceDownError("down", "down")
        nxt = {'roundNo': 1, 'main': '비', 'sub': None, 'bans': []}
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(version=2, next=nxt))):
            await self.cog.refresh(mid)
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=t.UNCHANGED)):
            await self.cog.refresh(mid)
        # 이미지는 못 받아도 글은 한 번 고치고 옛 이미지는 그대로 둠
        self.assertEqual(len(self.ch.edits), 1)
        self.assertNotIn('attachments', self.ch.edits[0][1])
        self.assertEqual(text_of(self.ch.edits[0][1]['view']), "-# 1라운드 | 날씨 비")
        self.assertEqual(t.notice_mark(t.live_get(mid)['notice']), t.IMAGE)
        # 기다린 뒤에는 정보 이미지로 바꿈
        self.info.side_effect = None
        self.cog._info_failed[mid] = 0
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=t.UNCHANGED)):
            await self.cog.refresh(mid)
        self.assertEqual(len(self.ch.edits[-1][1]['attachments']), 1)
        self.assertEqual(t.notice_mark(t.live_get(mid)['notice']), t.INFO)

    async def test_text_notice_gets_image_once(self):
        t.copy_set(101, 1, CODE, 'A')
        mid = add_board(self.ch)
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=t.UNCHANGED)):
            await self.cog.refresh(mid)
            await self.cog.refresh(mid)
        self.assertEqual(len(self.ch.edits), 1)
        self.assertEqual(len(self.ch.edits[0][1]['attachments']), 1)
        self.assertTrue(t.has_image(t.live_get(mid)['notice']))

    async def test_rounds_cleared_deletes_last_image(self):
        t.copy_set(101, 1, CODE, 'A')
        mid = add_board(self.ch)
        image = mock.AsyncMock(return_value=b'png')
        with mock.patch.object(t, 'fetch_image', image):
            with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(played=1, version=2))):
                await self.cog.refresh(mid)
            first = self.ch.sent[-1][0]
            with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(played=0, version=3))):
                await self.cog.refresh(mid)
        self.assertEqual(self.ch.deleted, [first])
        self.assertEqual(image.await_count, 1)
        self.assertIsNone(t.live_get(mid)['image_id'])

    async def test_stop_during_upload_keeps_stopped_notice(self):
        t.copy_set(101, 1, CODE, 'A')
        mid = add_board(self.ch)

        async def upload(channel, b, png, image_id):
            await self.cog.stop(t.live_get(mid), 'unlinked')
            return 900

        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board(played=1, version=2))), \
                mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')), \
                mock.patch.object(t, 'post_round', upload):
            await self.cog.refresh(mid)
        self.assertIn("더 이상 순위를 올리지", edited_text(self.ch, mid))


class CommandTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset()
        self.ch = FakeChannel(101)
        self.cog = t.Tournament(FakeClient(self.ch))

    async def test_blocked_operator_gets_card(self):
        sent, private = [], []

        async def send_message(**kwargs):
            sent.append(kwargs)
            response.is_done = lambda: True
            return SimpleNamespace(resource=None)

        async def followup_send(**kwargs):
            private.append(kwargs)

        response = SimpleNamespace(is_done=lambda: False, send_message=send_message)
        inter = SimpleNamespace(channel=self.ch, guild=self.ch.guild, user=SimpleNamespace(id=5),
                                app_permissions=discord.Permissions.none(), response=response,
                                followup=SimpleNamespace(send=followup_send), extras={},
                                created_at=discord.utils.utcnow(),
                                original_response=mock.AsyncMock(return_value=SimpleNamespace(id=900)))
        put = mock.AsyncMock()
        with mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=board())), \
                mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')), \
                mock.patch.object(t, 'put_links', put):
            await self.cog.tournament_command.callback(self.cog, inter, CODE)
        self.assertEqual(len(sent), 1)
        self.assertTrue(any(isinstance(i, discord.ui.MediaGallery) for i in sent[0]['view'].walk_children()))
        self.assertTrue(private[0]['ephemeral'])
        self.assertIn("권한이 없어", text_of(private[0]['view']))
        put.assert_not_awaited()
        self.assertEqual(t.copy_rows(), {})
        self.assertEqual(db.execute("SELECT COUNT(*) FROM live_boards").fetchone()[0], 0)


def interaction(channel, user_id=5, manage=False):
    return SimpleNamespace(channel=channel, guild=channel.guild, user=SimpleNamespace(id=user_id),
                           permissions=discord.Permissions(manage_channels=manage),
                           app_permissions=discord.Permissions.all())


class RaceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        reset()
        self.ch = FakeChannel(101)
        self.cog = t.Tournament(FakeClient(self.ch))
        self.link = [{'group': 'A', 'channelId': '101', 'guild': '서버', 'channel': '채널101'}]

    async def test_changed_during_command_posts_once(self):
        b = board()
        changed = []

        async def put_links(code, actor, links, group=None):
            # Labs가 커밋하고 알림을 보낸 뒤 응답이 돌아옴
            changed.append(asyncio.create_task(self.cog.on_changed(code)))
            await asyncio.sleep(0.01)
            return self.link

        with mock.patch.object(t, 'put_links', put_links), mock.patch.object(t, 'CHANGED_SECONDS', 0), \
                mock.patch.object(t, 'fetch_links', mock.AsyncMock(return_value=self.link)), \
                mock.patch.object(t, 'fetch_board', mock.AsyncMock(return_value=b)), \
                mock.patch.object(t, 'fetch_image', mock.AsyncMock(return_value=b'png')):
            live = {}
            await self.cog.link_here(interaction(self.ch), b, live)
            # /대회는 안내 메시지를 인터랙션 응답으로 올림
            await self.cog.start(self.ch, 1, b, None, 5, 999)
            t._starting.discard(live['key'])
            await asyncio.gather(*changed)
        self.assertEqual(self.ch.sent, [])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM live_boards").fetchone()[0], 1)

    async def test_link_tells_labs_whether_the_user_manages_the_channel(self):
        for manage in (False, True):
            put = mock.AsyncMock(return_value=self.link)
            with mock.patch.object(t, 'put_links', put):
                live = {}
                await self.cog.link_here(interaction(self.ch, manage=manage), board(), live)
                t._starting.discard(live['key'])
            self.assertIs(put.await_args.args[2][0]['manage'], manage)

    async def test_stale_full_sync_keeps_new_link(self):
        b = board()
        fetched = asyncio.Event()
        release = asyncio.Event()

        async def stale_links():
            fetched.set()
            await release.wait()
            return []

        async def put_links(code, actor, links, group=None):
            return self.link

        with mock.patch.object(t, 'fetch_all_links', stale_links), mock.patch.object(t, 'put_links', put_links):
            sync = asyncio.create_task(self.cog.sync_all())
            await fetched.wait()
            command = asyncio.create_task(self.cog.link_here(interaction(self.ch), b, {}))
            await asyncio.sleep(0.01)
            release.set()
            await asyncio.gather(sync, command)
        self.assertEqual(t.copy_rows(), {101: (CODE, 'A')})
        self.assertIn(101, t.linked)

    async def test_already_linked(self):
        b = board()
        add_board(self.ch)
        with self.assertRaises(t.AlreadyLinked) as caught:
            await self.cog.link_here(interaction(self.ch), b, {})
        self.assertEqual(caught.exception.text, "이 채널은 이미 테스트 대회에 연결돼 있습니다.")


if __name__ == '__main__':
    unittest.main()
