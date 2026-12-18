"""대시보드 채널 목록은 요청자가 볼 수 없는 채널을 내보내지 않음"""
from types import SimpleNamespace

import helpers  # noqa: F401

from web import server


class Channel:
    def __init__(self, cid, name, hidden_from=()):
        self.id, self.name, self.hidden_from = cid, name, hidden_from

    def permissions_for(self, who):
        return SimpleNamespace(view_channel=who not in self.hidden_from)

    def is_news(self):
        return False


def make_guild(channels):
    return SimpleNamespace(me='bot', by_category=lambda: [(None, channels)])


def ids(groups):
    return [c['id'] for g in groups for c in g['channels']]


def test_owner_sees_bot_visible_channels():
    guild = make_guild([Channel(1, 'a'), Channel(2, 'b', hidden_from=('bot',)), Channel(3, 'c', hidden_from=('m',))])
    assert ids(server.channel_groups(guild, Channel)) == [1, 3]


def test_viewer_does_not_see_hidden_channel():
    guild = make_guild([Channel(1, 'a'), Channel(3, 'c', hidden_from=('m',))])
    assert ids(server.channel_groups(guild, Channel, 'm')) == [1]


def test_names_count_hidden_channels():
    guild = SimpleNamespace(get_channel={1: Channel(1, 'a')}.get)
    assert server.channel_names(guild, [1], 2) == "#a 외 2개"
    assert server.channel_names(guild, [], 2) == "채널 2개"
    assert server.channel_names(guild, [1]) == "#a"
