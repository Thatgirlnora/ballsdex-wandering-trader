from typing import TYPE_CHECKING

import discord

from ..models import TraderShopItem, TraderVisit

if TYPE_CHECKING:
    from .cog import WanderingTraderCog


class BuySlotButton(discord.ui.Button["TraderShopView"]):
    def __init__(self, visit_code: str, item: TraderShopItem, visit_ended: bool = False) -> None:
        self.visit_code = visit_code
        self.slot = item.slot
        sold_out = item.stock <= 0 or visit_ended

        ball_name = item.ball.country
        special_name = item.special.name if item.special else None
        label = f"#{item.slot + 1} [{special_name}] {ball_name}" if special_name else f"#{item.slot + 1} {ball_name}"
        if len(label) > 55:
            label = label[:52] + "..."

        if visit_ended:
            label = f"{label} (Left)"
        elif item.stock <= 0:
            label = f"{label} (SOLD OUT)"
        else:
            label = f"{label} • {item.price:,}"

        super().__init__(
            style=discord.ButtonStyle.secondary if sold_out else discord.ButtonStyle.success,
            label=label,
            custom_id=f"wtrader:buy:{visit_code}:{item.slot}",
            disabled=sold_out,
            row=item.slot // 2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.cog.handle_purchase(interaction, self.visit_code, self.slot)


class BalanceButton(discord.ui.Button["TraderShopView"]):
    def __init__(self, visit_code: str, row: int, disabled: bool = False) -> None:
        super().__init__(
            style=discord.ButtonStyle.primary,
            label="My Ballsbux & Limits",
            emoji="💰",
            custom_id=f"wtrader:info:{visit_code}",
            disabled=disabled,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        await self.view.cog.handle_balance_check(interaction)


class TraderShopView(discord.ui.View):
    def __init__(
        self,
        cog: "WanderingTraderCog",
        visit: TraderVisit,
        items: list[TraderShopItem],
        visit_ended: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog

        for item in items:
            self.add_item(BuySlotButton(visit.visit_code, item, visit_ended=visit_ended))

        info_row = (len(items) + 1) // 2
        self.add_item(BalanceButton(visit.visit_code, row=min(4, info_row), disabled=visit_ended))
