"""
봇이 보내는 LayoutView를 디스코드 다크 테마와 비슷한 HTML로 변환. 웹 미리보기용
"""
import hashlib
import html
import io
import re
from datetime import datetime, timedelta, timezone

from discord import ButtonStyle, ui
from PIL import Image

from utils.visual import attached

KST = timezone(timedelta(hours=9))

INLINE = [
    (re.compile(r'\*\*(.+?)\*\*'), r'<strong>\1</strong>'),
    (re.compile(r'`([^`]+)`'), r'<code>\1</code>'),
]
TIER_ICON = re.compile(r'^https://cdn\.mongsil\.dev/mongsilbot/tier2/(\d+)\.png$')
TIMESTAMP = re.compile(r'&lt;t:(\d+):([tTdDfFR])&gt;')
CUSTOM_EMOJI = re.compile(r'&lt;(a?):(\w+):(\d+)&gt;')


def _timestamp(m: re.Match) -> str:
    t = datetime.fromtimestamp(int(m[1]), KST)
    style = m[2]
    if style == 't':
        text = f"{'오전' if t.hour < 12 else '오후'} {t.hour % 12 or 12}:{t.minute:02d}"
    elif style == 'd':
        text = f"{t.year}. {t.month}. {t.day}."
    else:
        text = f"{t.year}년 {t.month}월 {t.day}일 {t:%H:%M}"
    return f'<span class="dc-time">{text}</span>'


def _inline(text: str) -> str:
    out = html.escape(text, quote=False)
    for pattern, repl in INLINE:
        out = pattern.sub(repl, out)
    out = CUSTOM_EMOJI.sub(lambda m: f'<img class="dc-custom-emoji" src="https://cdn.discordapp.com/emojis/{m[3]}.{"gif" if m[1] else "png"}" alt="">', out)
    return TIMESTAMP.sub(_timestamp, out)


def _line(tag: str, text: str) -> str:
    # 구분 기호가 줄 끝에 남지 않게 항목마다 나눠 두고 CSS가 줄 첫 기호를 가린다
    parts = text.split(' | ')
    if len(parts) > 1 and all(part.count('**') % 2 == 0 and part.count('`') % 2 == 0 for part in parts):
        return f'<div class="dc-{tag} dc-segs">{"".join(f"<span>{_inline(part)}</span>" for part in parts)}</div>'
    return f'<div class="dc-{tag}">{_inline(text) or "&nbsp;"}</div>'


def markdown(text: str) -> str:
    lines = []
    for line in text.split('\n'):
        for prefix, tag in (('### ', 'h3'), ('## ', 'h2'), ('# ', 'h1'), ('-# ', 'small')):
            if line.startswith(prefix):
                lines.append(_line(tag, line[len(prefix):]))
                break
        else:
            lines.append(_line('line', line))
    return ''.join(lines)


def _button(b: ui.Button) -> str:
    style = {
        ButtonStyle.primary: 'primary', ButtonStyle.success: 'success',
        ButtonStyle.danger: 'danger', ButtonStyle.link: 'secondary',
    }.get(b.style, 'secondary')
    emoji = f'<span class="dc-emoji">{html.escape(str(b.emoji))}</span>' if b.emoji else ''
    label = html.escape(b.label or '')
    external = ('<svg class="dc-ext" width="14" height="14" viewBox="0 0 24 24" aria-hidden="true">'
                '<path fill="currentColor" d="M15 3h6v6h-2V6.41l-7.29 7.3-1.42-1.42L17.59 5H15V3ZM5 5h6v2H5v12h12v-6h2v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Z"/></svg>'
                if b.style == ButtonStyle.link else '')
    disabled = ' is-disabled' if b.disabled else ''
    return f'<span class="dc-button dc-{style}{disabled}">{emoji}{label}{external}</span>'


# 카드 차트 이미지. HTML에 넣으면 첫 화면이 150KB를 넘어 주소로 따로 받게 함
images: dict[str, bytes] = {}


def _media(url: str, files: dict) -> str:
    name = url.removeprefix('attachment://')
    if url.startswith('attachment://') and name in files:
        key = hashlib.sha1(files[name]).hexdigest()[:16]
        images[key] = files[name]
        return f'/preview/{key}.png'
    return url


def _size(url: str, files: dict) -> str:
    """첨부 그림의 가로세로. 자리를 미리 확보해 그림이 늦게 표시돼도 화면 배치가 바뀌지 않음"""
    data = files.get(url.removeprefix('attachment://'))
    if not data:
        return ''
    width, height = Image.open(io.BytesIO(data)).size
    return f' width="{width}" height="{height}"'


def _select(item) -> str:
    picked = ', '.join(o.label for o in getattr(item, 'options', []) if o.default)
    text = html.escape(picked or item.placeholder or '')
    arrow = ('<svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true"><path fill="none" stroke="currentColor"'
             ' stroke-width="2" d="m6 9 6 6 6-6"/></svg>')
    return f'<span class="dc-select{"" if picked else " is-empty"}"><span>{text}</span>{arrow}</span>'


def _item(item, files: dict) -> str:
    if isinstance(item, ui.TextDisplay):
        return f'<div class="dc-text">{markdown(item.content)}</div>'
    if isinstance(item, ui.Separator):
        return '<hr class="dc-sep">' if item.visible else '<div class="dc-gap"></div>'
    if isinstance(item, ui.Section):
        body = ''.join(_item(c, files) for c in item.children)
        acc = item.accessory
        side = ''
        if isinstance(acc, ui.Thumbnail):
            # 티어 엠블럼 원본은 800px라 웹에는 160px 사본을 씀
            src = TIER_ICON.sub(r'/static/tier/\1.png', _media(acc.media.url, files))
            side = f'<img class="dc-thumb" src="{html.escape(src)}" alt="" width="80" height="80" loading="lazy" decoding="async">'
        elif isinstance(acc, ui.Button):
            side = _button(acc)
        return f'<div class="dc-section"><div class="dc-section-body">{body}</div>{side}</div>'
    if isinstance(item, ui.ActionRow):
        children = [c.item if isinstance(c, ui.DynamicItem) else c for c in item.children]
        return '<div class="dc-row">' + ''.join(
            _button(c) if isinstance(c, ui.Button) else _select(c) for c in children) + '</div>'
    if isinstance(item, ui.MediaGallery):
        return '<div class="dc-gallery">' + ''.join(
            f'<img src="{html.escape(_media(m.media.url, files))}" alt="{html.escape(m.description or '')}"{_size(m.media.url, files)} loading="lazy" decoding="async">'
            for m in item.items) + '</div>'
    if isinstance(item, ui.Container):
        accent = f' style="--accent:#{item.accent_colour.value:06x}"' if item.accent_colour else ''
        return f'<div class="dc-container"{accent}>' + ''.join(_item(c, files) for c in item.children) + '</div>'
    return ''


def render_view(view: ui.LayoutView) -> str:
    files = attached(view)
    return ''.join(_item(c, files) for c in view.children)
