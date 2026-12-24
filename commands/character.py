import asyncio
from typing import List, Optional

import discord
from discord import app_commands, ui
from discord.ext import commands

from client import ERClient
from utils import cards, labs_tier, visual
from utils.config import config, labs_link
from utils.errors import APIError, NotFoundError, handle_errors
from utils.labs_tier import Combo, Mate
from utils.layouts import CooldownLayoutView, send_card
from utils.logging_config import get_logger

logger = get_logger('실험체')

FAILED = "실험체 정보를 가져오는 중 오류가 발생했습니다.\n잠시 후 다시 시도해주세요."


def pick(text: str) -> Combo:
    if not labs_tier.combos():
        raise APIError("실험체 통계 파일 없음", "실험체 통계를 불러오지 못했습니다.\n잠시 후 다시 시도해주세요.")
    combo = labs_tier.find(text)
    if combo:
        return combo
    known = labs_tier.other_weapons(text)
    if known:
        raise NotFoundError(f"쓰지 않는 무기: {text}",
                            f"{known[0].name}의 랭크 기록은 {', '.join(c.weapon_name for c in known)}만 있습니다.")
    raise NotFoundError(f"실험체를 찾을 수 없습니다: {text}",
                        f"'{discord.utils.escape_markdown(text)}' 실험체를 찾을 수 없습니다.\n목록에서 선택해주세요.")


def head_line(combo: Combo) -> str:
    return f"{combo.label} {combo.games:,}게임" + (f", {combo.caution}" if combo.caution else "")


def rank_line(combo: Combo) -> str:
    return f'{combo.ranks.total}개 중 {combo.ranks.score}위'


def stat_items(combo: Combo) -> List[tuple]:
    """이름, 값, 전체 조합 가운데 순위. 「위」는 순위에만 붙이고 평균 순위 값에는 붙이지 않음"""
    ranks = combo.ranks
    return [('평균 순위', f'{combo.place:.2f}', f'{ranks.place}위'), ('승률', f'{combo.win:.1f}%', f'{ranks.win}위'),
            ('픽률', f'{combo.pick:.2f}%', f'{ranks.pick}위')]


def place_text(mate: Mate) -> str:
    return f'평균 순위 {mate.place:.2f}'


class CharacterView(CooldownLayoutView):
    """무기가 여러 개인 실험체는 버튼으로 같은 메시지에서 무기를 바꿈"""

    def __init__(self, combo: Combo, owner: Optional[int] = None):
        super().__init__(timeout=config.view_timeout_interactive)
        self.combo, self.owner = combo, owner

    async def build(self) -> 'CharacterView':
        combo = self.combo
        mates, season = labs_tier.mates(combo)
        many = len(labs_tier.weapons_of(combo.char)) > 1
        art, weapons, icons, faces = await asyncio.gather(
            cards.art_of(combo.key), cards.weapon_icons() if many else asyncio.sleep(0),
            asyncio.gather(*(cards.loadout_icon(*used.icon) for used in combo.loadout)), asyncio.gather(*(cards.face_of(m.key) for m in mates)))
        image = await cards.render(
            cards.character_card, combo.title, head_line(combo), combo.grade, (combo.ranks.total, combo.ranks.score), stat_items(combo),
            [(used.label, used.name, used.share, icon) for used, icon in zip(combo.loadout, icons)], art,
            season, [(m.title, place_text(m), face) for m, face in zip(mates, faces)],
            (weapons, labs_tier.WEAPON_ORDER.index(combo.weapon)) if weapons and combo.weapon in labs_tier.WEAPON_ORDER else None)
        # 그리는 동안 다른 무기를 눌렀으면 나중에 누른 쪽만 반영
        if self.combo != combo:
            return self
        self.clear_items()
        visual.attached(self).clear()
        if image:
            self.add_item(ui.MediaGallery(discord.MediaGalleryItem(visual.attach(self, 'character.webp', image))))
        else:
            items = [ui.TextDisplay(f"### {combo.title}\n-# {head_line(combo)}"),
                     ui.TextDisplay(" | ".join([f"**{combo.grade}** 티어 {rank_line(combo)}", *(f'{k} **{v}** {rank}' for k, v, rank in stat_items(combo)),
                                               *(f'{used.label} **{used.name}** {used.share}' for used in combo.loadout)]))]
            if mates:
                items += [ui.Separator(), ui.TextDisplay("\n".join(
                    [f"잘 맞는 팀원\n-# {season}", *(f'{m.title} **{place_text(m)}**' for m in mates)]))]
            self.add_item(ui.Container(*items, accent_colour=discord.Colour(visual.GRADE_COLOURS.get(combo.grade, visual.GRADE_COLOURS['D']))))
        row = ui.ActionRow()
        weapons = labs_tier.weapons_of(combo.char)
        for other in weapons if len(weapons) > 1 else []:
            button = ui.Button(label=other.weapon_name, style=discord.ButtonStyle.secondary, disabled=other.weapon == combo.weapon)
            button.callback = self.switch(other)
            row.add_item(button)
        row.add_item(ui.Button(label="Labs 티어", style=discord.ButtonStyle.link, url=labs_link(combo.path, "character")))
        self.add_item(row)
        return self

    def switch(self, combo: Combo):
        async def callback(interaction: discord.Interaction):
            await interaction.response.defer()
            if self.owner and interaction.user.id != self.owner:
                # 다른 사람이 보던 카드를 바꾸지 않게 누른 사람에게만 새로 보냄
                view = await CharacterView(combo, interaction.user.id).build()
                view.message = await interaction.followup.send(view=view, files=visual.files_of(view), ephemeral=True, wait=True)
                return
            self.combo = combo
            await self.build()
            if self.combo != combo:
                return
            await interaction.edit_original_response(view=self, attachments=visual.files_of(self))
        return callback


class Character(commands.Cog):
    def __init__(self, client: ERClient):
        self.client = client

    @app_commands.command(name="실험체", description="실험체 랭크 티어와 잘 맞는 팀원")
    @app_commands.describe(실험체="예: 나딘, 활 나딘")
    @app_commands.checks.cooldown(3, 10)
    @handle_errors(user_message=FAILED)
    async def character_command(self, interaction: discord.Interaction, 실험체: app_commands.Range[str, 1, 30]):
        combo = pick(실험체)
        view, message = await send_card(interaction, "실험체 조회 중",
                                        CharacterView(combo, interaction.user.id).build, fast_reply=0)
        if view is not None:
            view.message = message

    @character_command.autocomplete('실험체')
    async def suggest(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        found = labs_tier.search(current) if current.strip() else labs_tier.combos()
        return [app_commands.Choice(name=c.title, value=c.title) for c in found[:25]]


async def setup(client: ERClient):
    await client.add_cog(Character(client))
