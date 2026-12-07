import asyncio
import logging
import random
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks
from django.db.models import F

from bd_models.models import Ball, BallInstance, Player, Special
from settings.models import settings as dex_settings

from ..models import (
    TraderGuildChannel,
    TraderPurchase,
    TraderScheduleState,
    TraderSettings,
    TraderShopItem,
    TraderVisit,
)
from .views import TraderShopView

if TYPE_CHECKING:
    from ballsdex.core.bot import BallsDexBot

log = logging.getLogger("ballsdex.wandering_trader")


def round_clean_price(raw_price: float) -> int:
    price = max(50, int(round(raw_price)))
    if price < 500:
        step = 25
    elif price < 2_500:
        step = 50
    elif price < 10_000:
        step = 100
    elif price < 50_000:
        step = 500
    else:
        step = 1_000
    return max(step, int(round(price / step)) * step)


class WanderingTraderCog(commands.Cog):
    trader_group = app_commands.Group(
        name="trader",
        description="Interact with or configure the Wandering Tradesman.",
    )

    def __init__(self, bot: "BallsDexBot") -> None:
        self.bot = bot
        self._purchase_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[None] | None = None
        self._active_view: TraderShopView | None = None

    async def cog_load(self) -> None:
        cfg = await TraderSettings.aget_solo()
        schedule = await TraderScheduleState.aget_solo()
        now = datetime.now(timezone.utc)

        active_visit = await TraderVisit.objects.filter(active=True).order_by("-arrived_at").afirst()
        if active_visit and now < active_visit.depart_at:
            items = [
                item
                async for item in TraderShopItem.objects.filter(visit=active_visit)
                .select_related("ball", "special")
                .order_by("slot")
            ]
            self._active_view = TraderShopView(self, active_visit, items, visit_ended=False)
            self.bot.add_view(self._active_view)
            log.info("Restored active Wandering Trader visit %s.", active_visit.visit_code)
        elif not active_visit and not schedule.next_arrival_at:
            schedule.next_arrival_at = now + self._roll_interval(cfg)
            await schedule.asave()

        self.trader_scheduler.start()

    async def cog_unload(self) -> None:
        self.trader_scheduler.cancel()
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()

    # -------------------------------------------------------------------------
    # Scheduling Loop
    # -------------------------------------------------------------------------

    @staticmethod
    def _roll_interval(cfg: TraderSettings) -> timedelta:
        low = min(cfg.min_interval_hours, cfg.max_interval_hours)
        high = max(cfg.min_interval_hours, cfg.max_interval_hours)
        return timedelta(hours=random.uniform(low, high))

    @staticmethod
    def _roll_stay(cfg: TraderSettings) -> timedelta:
        low = min(cfg.min_stay_minutes, cfg.max_stay_minutes)
        high = max(cfg.min_stay_minutes, cfg.max_stay_minutes)
        return timedelta(minutes=random.uniform(low, high))

    @tasks.loop(minutes=1)
    async def trader_scheduler(self) -> None:
        try:
            async with self._lifecycle_lock:
                cfg = await TraderSettings.aget_solo()
                schedule = await TraderScheduleState.aget_solo()
                now = datetime.now(timezone.utc)

                active_visit = await TraderVisit.objects.filter(active=True).order_by("-arrived_at").afirst()
                if active_visit:
                    if now >= active_visit.depart_at:
                        await self._depart_trader(active_visit, cfg, reason="His caravan schedule has ended.")
                else:
                    if not schedule.next_arrival_at:
                        schedule.next_arrival_at = now + self._roll_interval(cfg)
                        await schedule.asave()
                    elif now >= schedule.next_arrival_at:
                        await self._arrive_trader(cfg)
        except Exception:
            log.exception("Unhandled error in Wandering Trader 1-minute scheduler loop.")

    @trader_scheduler.before_loop
    async def before_trader_scheduler(self) -> None:
        await self.bot.wait_until_ready()

    # -------------------------------------------------------------------------
    # Stock Generation & Dynamic Rarity Pricing
    # -------------------------------------------------------------------------

    async def _create_shop_items(self, visit: TraderVisit, cfg: TraderSettings) -> list[TraderShopItem]:
        balls = [b async for b in Ball.objects.filter(enabled=True, rarity__gt=0).order_by("-rarity")]
        if not balls:
            return []

        max_rarity = max(b.rarity for b in balls)
        specials = [s async for s in Special.objects.filter(hidden=False, rarity__gt=0)]
        special_weights = [getattr(s, "rarity", 1.0) for s in specials]

        pool = list(balls)
        weights = [b.rarity for b in pool]
        count = min(cfg.shop_slots, len(pool))
        created_items: list[TraderShopItem] = []

        min_stock = min(cfg.min_stock_per_slot, cfg.max_stock_per_slot)
        max_stock = max(cfg.min_stock_per_slot, cfg.max_stock_per_slot)

        for slot in range(count):
            chosen = random.choices(pool, weights=weights, k=1)[0]
            idx = pool.index(chosen)
            pool.pop(idx)
            weights.pop(idx)

            scarcity_ratio = max(1.0, max_rarity / max(chosen.rarity, 1e-6))
            raw_price = cfg.base_price * (scarcity_ratio ** cfg.rarity_exponent)

            if scarcity_ratio >= 12.0:
                stock = min_stock
            elif scarcity_ratio >= 4.0:
                stock = random.randint(min_stock, max(min_stock, max_stock - 1))
            else:
                stock = random.randint(min_stock, max_stock)

            chosen_special: Special | None = None
            if specials and random.random() < cfg.special_chance:
                chosen_special = random.choices(specials, weights=special_weights, k=1)[0]
                raw_price *= cfg.special_price_multiplier

            final_price = round_clean_price(min(raw_price, float(cfg.max_price)))

            item = await TraderShopItem.objects.acreate(
                visit=visit,
                slot=slot,
                ball=chosen,
                special=chosen_special,
                price=final_price,
                stock=stock,
                max_stock=stock,
            )
            item.ball = chosen
            item.special = chosen_special
            created_items.append(item)

        return created_items

    # -------------------------------------------------------------------------
    # Embeds & Live Message Broadcasting
    # -------------------------------------------------------------------------

    def _format_ball_emoji(self, emoji_id: int | None) -> str:
        if not emoji_id:
            return "🌐"
        emoji = self.bot.get_emoji(emoji_id)
        return str(emoji) if emoji else "🌐"

    def _build_shop_embed(
        self,
        visit: TraderVisit,
        items: list[TraderShopItem],
        max_per_user: int,
        visit_ended: bool = False,
    ) -> discord.Embed:
        if visit_ended:
            embed = discord.Embed(
                title="🏕️ The Wandering Tradesman Has Packed Up",
                description="The caravan has moved on to distant lands. Keep an eye out for his next visit!",
                color=discord.Color.dark_grey(),
            )
        else:
            depart_ts = int(visit.depart_at.timestamp())
            embed = discord.Embed(
                title="🧳 The Wandering Tradesman Has Arrived!",
                description=(
                    f"A mysterious merchant has set up camp with rare goods from across the world.\n"
                    f"**Departs:** <t:{depart_ts}:R> (<t:{depart_ts}:t>)\n"
                    f"**Limit:** `{max_per_user}` per item per player"
                ),
                color=discord.Color.gold(),
            )

        for item in items:
            ball_emoji = self._format_ball_emoji(item.ball.emoji_id)
            special_tag = ""
            if item.special:
                sp_icon = getattr(item.special, "emoji", None) or "✨"
                special_tag = f" • {sp_icon} **{item.special.name}**"

            if visit_ended:
                status_line = f"Price: **{item.price:,}** Ballsbux • *(Closed)*"
            elif item.stock <= 0:
                status_line = f"Price: ~~{item.price:,}~~ Ballsbux • **SOLD OUT**"
            else:
                status_line = f"Price: **{item.price:,}** Ballsbux • Stock: **{item.stock}/{item.max_stock}**"

            embed.add_field(
                name=f"#{item.slot + 1} — {ball_emoji} {item.ball.country}{special_tag}",
                value=status_line,
                inline=False,
            )

        embed.set_footer(text=f"Visit ID: {visit.visit_code}")
        return embed

    async def _arrive_trader(self, cfg: TraderSettings, stay_delta: timedelta | None = None) -> bool:
        now = datetime.now(timezone.utc)
        duration = stay_delta if stay_delta is not None else self._roll_stay(cfg)

        visit = await TraderVisit.objects.acreate(
            visit_code=uuid.uuid4().hex[:10],
            active=True,
            depart_at=now + duration,
        )

        items = await self._create_shop_items(visit, cfg)
        if not items:
            await visit.adelete()
            schedule = await TraderScheduleState.aget_solo()
            schedule.next_arrival_at = now + timedelta(minutes=30)
            await schedule.asave()
            log.warning("Wandering Trader skipped arrival: no enabled balls with rarity > 0 found.")
            return False

        view = TraderShopView(self, visit, items, visit_ended=False)
        self._active_view = view
        self.bot.add_view(view)
        embed = self._build_shop_embed(visit, items, cfg.max_purchases_per_user, visit_ended=False)

        channels = [c async for c in TraderGuildChannel.objects.all()]
        for entry in channels:
            guild = self.bot.get_guild(entry.guild_id)
            if not guild:
                continue
            channel = guild.get_channel(entry.channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                msg = await channel.send(embed=embed, view=view)
                entry.active_message_id = msg.id
                await entry.asave(update_fields=["active_message_id"])
            except Exception:
                log.exception("Failed to post trader arrival in guild %s.", entry.guild_id)

        return True

    async def _depart_trader(
        self,
        visit: TraderVisit,
        cfg: TraderSettings,
        reason: str = "Time has run out.",
    ) -> None:
        items = [
            item
            async for item in TraderShopItem.objects.filter(visit=visit)
            .select_related("ball", "special")
            .order_by("slot")
        ]
        closed_embed = self._build_shop_embed(visit, items, cfg.max_purchases_per_user, visit_ended=True)
        closed_view = TraderShopView(self, visit, items, visit_ended=True)

        goodbye_embed = discord.Embed(
            title="👋 The Wandering Tradesman Packed Up His Caravan",
            description=f"{reason}\nHe thanked everyone for their business and vanished down the road.",
            color=discord.Color.orange(),
        )

        channels = [c async for c in TraderGuildChannel.objects.all()]
        for entry in channels:
            guild = self.bot.get_guild(entry.guild_id)
            if not guild:
                continue
            channel = guild.get_channel(entry.channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue

            if entry.active_message_id:
                try:
                    old_msg = await channel.fetch_message(entry.active_message_id)
                    await old_msg.edit(embed=closed_embed, view=closed_view)
                except Exception:
                    pass
                entry.active_message_id = None
                await entry.asave(update_fields=["active_message_id"])

            try:
                await channel.send(embed=goodbye_embed)
            except Exception:
                log.exception("Failed to send trader goodbye in guild %s.", entry.guild_id)

        if self._active_view:
            self._active_view.stop()
            self._active_view = None

        visit.active = False
        visit.ended_reason = reason[:128]
        await visit.asave(update_fields=["active", "ended_reason"])

        schedule = await TraderScheduleState.aget_solo()
        schedule.next_arrival_at = datetime.now(timezone.utc) + self._roll_interval(cfg)
        await schedule.asave()

    async def _edit_guild_shop_message(self, entry: TraderGuildChannel, visit: TraderVisit) -> None:
        if not entry.active_message_id:
            return
        guild = self.bot.get_guild(entry.guild_id)
        if not guild:
            return
        channel = guild.get_channel(entry.channel_id)
        if not isinstance(channel, discord.TextChannel):
            return

        cfg = await TraderSettings.aget_solo()
        items = [
            item
            async for item in TraderShopItem.objects.filter(visit=visit)
            .select_related("ball", "special")
            .order_by("slot")
        ]
        embed = self._build_shop_embed(visit, items, cfg.max_purchases_per_user, visit_ended=not visit.active)
        view = TraderShopView(self, visit, items, visit_ended=not visit.active)
        try:
            msg = await channel.fetch_message(entry.active_message_id)
            await msg.edit(embed=embed, view=view)
        except Exception:
            pass

    def _schedule_shop_refresh(self, visit: TraderVisit, priority_guild_id: int | None) -> None:
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()
        self._refresh_task = asyncio.create_task(self._run_shop_refresh(visit, priority_guild_id))

    async def _run_shop_refresh(self, visit: TraderVisit, priority_guild_id: int | None) -> None:
        channels = [c async for c in TraderGuildChannel.objects.exclude(active_message_id__isnull=True)]
        for entry in channels:
            if priority_guild_id and entry.guild_id == priority_guild_id:
                await self._edit_guild_shop_message(entry, visit)

        await asyncio.sleep(1.5)
        for entry in channels:
            if priority_guild_id and entry.guild_id == priority_guild_id:
                continue
            await self._edit_guild_shop_message(entry, visit)
            await asyncio.sleep(0.4)

    # -------------------------------------------------------------------------
    # Atomic Purchase & Balance Handlers
    # -------------------------------------------------------------------------

    async def handle_balance_check(self, interaction: discord.Interaction) -> None:
        player, _ = await Player.objects.aget_or_create(discord_id=interaction.user.id)
        cfg = await TraderSettings.aget_solo()
        lines = [f"**Your Balance:** `{player.money:,}` Ballsbux"]

        visit = await TraderVisit.objects.filter(active=True).order_by("-arrived_at").afirst()
        if visit:
            items = [
                item
                async for item in TraderShopItem.objects.filter(visit=visit)
                .select_related("ball")
                .order_by("slot")
            ]
            lines.append("")
            for item in items:
                bought = await TraderPurchase.objects.filter(
                    visit=visit,
                    shop_item=item,
                    player=player,
                ).acount()
                lines.append(
                    f"• **#{item.slot + 1} {item.ball.country}**: Bought `{bought}/{cfg.max_purchases_per_user}` "
                    f"(Remaining stock: `{item.stock}`)"
                )
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    async def handle_purchase(
        self,
        interaction: discord.Interaction,
        visit_code: str,
        slot: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)

        async with self._purchase_lock:
            now = datetime.now(timezone.utc)
            cfg = await TraderSettings.aget_solo()

            visit = await TraderVisit.objects.filter(visit_code=visit_code, active=True).afirst()
            if not visit or now >= visit.depart_at:
                await interaction.followup.send(
                    "The Wandering Tradesman has already packed up and left!",
                    ephemeral=True,
                )
                return

            item = (
                await TraderShopItem.objects.filter(visit=visit, slot=slot)
                .select_related("ball", "special")
                .afirst()
            )
            if not item:
                await interaction.followup.send("That shop slot does not exist.", ephemeral=True)
                return

            if item.stock <= 0:
                await interaction.followup.send(f"**{item.ball.country}** just sold out!", ephemeral=True)
                return

            player, _ = await Player.objects.aget_or_create(discord_id=interaction.user.id)

            already_bought = await TraderPurchase.objects.filter(
                visit=visit,
                shop_item=item,
                player=player,
            ).acount()
            if already_bought >= cfg.max_purchases_per_user:
                await interaction.followup.send(
                    f"You have already reached the purchase limit (`{cfg.max_purchases_per_user}`) "
                    f"for **{item.ball.country}** during this visit.",
                    ephemeral=True,
                )
                return

            # Atomic DB money deduction: prevents negative balances & double-charging
            money_rows = await Player.objects.filter(
                id=player.id,
                money__gte=item.price,
            ).aupdate(money=F("money") - item.price)

            if money_rows == 0:
                await player.arefresh_from_db()
                await interaction.followup.send(
                    f"You don't have enough Ballsbux! **{item.ball.country}** costs **{item.price:,}**, "
                    f"and you currently have **{player.money:,}**.",
                    ephemeral=True,
                )
                return

            # Atomic DB stock deduction
            stock_rows = await TraderShopItem.objects.filter(
                id=item.id,
                stock__gt=0,
            ).aupdate(stock=F("stock") - 1)

            if stock_rows == 0:
                await Player.objects.filter(id=player.id).aupdate(money=F("money") + item.price)
                await interaction.followup.send(f"**{item.ball.country}** just sold out!", ephemeral=True)
                return

            max_atk = int(getattr(dex_settings, "max_attack_bonus", 20))
            max_hp = int(getattr(dex_settings, "max_health_bonus", 20))
            atk_bonus = random.randint(-max_atk, max_atk)
            hp_bonus = random.randint(-max_hp, max_hp)

            try:
                instance = await BallInstance.objects.acreate(
                    ball=item.ball,
                    player=player,
                    special=item.special,
                    attack_bonus=atk_bonus,
                    health_bonus=hp_bonus,
                    server_id=interaction.guild_id,
                )
                await TraderPurchase.objects.acreate(
                    visit=visit,
                    shop_item=item,
                    player=player,
                    price_paid=item.price,
                )
            except Exception:
                log.exception(
                    "Failed creating BallInstance for user %s (slot %d). Issuing automatic refund.",
                    interaction.user.id,
                    slot,
                )
                await Player.objects.filter(id=player.id).aupdate(money=F("money") + item.price)
                await TraderShopItem.objects.filter(id=item.id).aupdate(stock=F("stock") + 1)
                await interaction.followup.send(
                    "Something went wrong while handing over your card. "
                    f"Your **{item.price:,} Ballsbux** have been automatically refunded.",
                    ephemeral=True,
                )
                return

        self._schedule_shop_refresh(visit, interaction.guild_id)
        await player.arefresh_from_db()

        special_text = ""
        if item.special:
            sp_icon = getattr(item.special, "emoji", None) or "✨"
            special_text = f" ({sp_icon} **{item.special.name}**)"

        confirm_embed = discord.Embed(
            title="🤝 Purchase Complete!",
            description=(
                f"You bought **{item.ball.country}**{special_text} from the Wandering Tradesman!\n\n"
                f"**Stats Rolled:** ATK `{atk_bonus:+d}%` • HP `{hp_bonus:+d}%`\n"
                f"**Paid:** `{item.price:,}` Ballsbux\n"
                f"**Remaining Balance:** `{player.money:,}` Ballsbux"
            ),
            color=discord.Color.green(),
        )

        try:
            _, card_file, _ = await instance.prepare_for_message(interaction)
            confirm_embed.set_image(url=f"attachment://{card_file.filename}")
            await interaction.followup.send(embed=confirm_embed, file=card_file, ephemeral=True)
        except Exception:
            await interaction.followup.send(embed=confirm_embed, ephemeral=True)

    # -------------------------------------------------------------------------
    # Slash Commands
    # -------------------------------------------------------------------------

    async def _can_manage_trader(self, interaction: discord.Interaction, cfg: TraderSettings) -> bool:
        if await self.bot.is_owner(interaction.user):
            return True
        if (
            cfg.allow_server_admins_summon
            and interaction.guild is not None
            and isinstance(interaction.user, discord.Member)
            and interaction.user.guild_permissions.manage_guild
        ):
            return True
        return False

    @trader_group.command(name="channel", description="Set or clear the Wandering Tradesman channel for this server.")
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(channel="Text channel for announcements (leave empty to disable).")
    async def cmd_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("This command can only be used inside a server.", ephemeral=True)
            return

        if channel is None:
            await TraderGuildChannel.objects.filter(guild_id=interaction.guild.id).adelete()
            await interaction.response.send_message(
                "Wandering Tradesman announcements have been **disabled** for this server.",
                ephemeral=True,
            )
            return

        perms = channel.permissions_for(interaction.guild.me)
        if not perms.send_messages or not perms.embed_links:
            await interaction.response.send_message(
                f"I need **Send Messages** and **Embed Links** permissions in {channel.mention} first.",
                ephemeral=True,
            )
            return

        await TraderGuildChannel.objects.aupdate_or_create(
            guild_id=interaction.guild.id,
            defaults={"channel_id": channel.id, "active_message_id": None},
        )
        await interaction.response.send_message(
            f"The Wandering Tradesman will now appear in {channel.mention}!",
            ephemeral=True,
        )

    @trader_group.command(name="view", description="View the Wandering Tradesman's current shop privately.")
    async def cmd_view(self, interaction: discord.Interaction) -> None:
        now = datetime.now(timezone.utc)
        visit = await TraderVisit.objects.filter(active=True).order_by("-arrived_at").afirst()
        if not visit or now >= visit.depart_at:
            await interaction.response.send_message(
                "The Wandering Tradesman is not currently in town. Use `/trader status` to check his schedule.",
                ephemeral=True,
            )
            return

        cfg = await TraderSettings.aget_solo()
        items = [
            item
            async for item in TraderShopItem.objects.filter(visit=visit)
            .select_related("ball", "special")
            .order_by("slot")
        ]
        embed = self._build_shop_embed(visit, items, cfg.max_purchases_per_user, visit_ended=False)
        view = TraderShopView(self, visit, items, visit_ended=False)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @trader_group.command(name="status", description="Check whether the Wandering Tradesman is currently visiting.")
    async def cmd_status(self, interaction: discord.Interaction) -> None:
        now = datetime.now(timezone.utc)
        visit = await TraderVisit.objects.filter(active=True).order_by("-arrived_at").afirst()
        if visit and now < visit.depart_at:
            depart_ts = int(visit.depart_at.timestamp())
            items = [item async for item in TraderShopItem.objects.filter(visit=visit)]
            remaining_stock = sum(i.stock for i in items)
            await interaction.response.send_message(
                f"🧳 **The Wandering Tradesman is currently here!**\n"
                f"• **Items left in stock:** `{remaining_stock}`\n"
                f"• **Leaves:** <t:{depart_ts}:R> (<t:{depart_ts}:t>)\n"
                f"Use `/trader view` to browse and buy!",
                ephemeral=True,
            )
        else:
            schedule = await TraderScheduleState.aget_solo()
            next_dt = schedule.next_arrival_at or (now + timedelta(minutes=1))
            next_ts = int(max(now.timestamp() + 60, next_dt.timestamp()))
            await interaction.response.send_message(
                f"🏜️ **The Wandering Tradesman is currently traveling.**\n"
                f"• **Expected arrival:** <t:{next_ts}:R> (<t:{next_ts}:t>)",
                ephemeral=True,
            )

    @trader_group.command(name="summon", description="[Admin] Summon the Wandering Tradesman immediately.")
    @app_commands.describe(duration_minutes="How many minutes he should stay (optional).")
    async def cmd_summon(
        self,
        interaction: discord.Interaction,
        duration_minutes: app_commands.Range[int, 5, 720] | None = None,
    ) -> None:
        cfg = await TraderSettings.aget_solo()
        if not await self._can_manage_trader(interaction, cfg):
            await interaction.response.send_message("You don't have permission to summon the trader.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._lifecycle_lock:
            existing = await TraderVisit.objects.filter(active=True).afirst()
            if existing:
                await interaction.followup.send(
                    "The Wandering Tradesman is already visiting! Use `/trader dismiss` first if you want to restock him.",
                    ephemeral=True,
                )
                return

            if not await TraderGuildChannel.objects.aexists():
                await interaction.followup.send(
                    "No servers have configured a trader channel yet. Run `/trader channel #channel` first!",
                    ephemeral=True,
                )
                return

            stay_delta = timedelta(minutes=duration_minutes) if duration_minutes else None
            success = await self._arrive_trader(cfg, stay_delta=stay_delta)

        if success:
            await interaction.followup.send("🧳 The Wandering Tradesman has been summoned!", ephemeral=True)
        else:
            await interaction.followup.send(
                "Could not summon the trader—make sure you have at least one enabled countryball with `rarity > 0`.",
                ephemeral=True,
            )

    @trader_group.command(name="dismiss", description="[Admin] Force the Wandering Tradesman to pack up and leave now.")
    async def cmd_dismiss(self, interaction: discord.Interaction) -> None:
        cfg = await TraderSettings.aget_solo()
        if not await self._can_manage_trader(interaction, cfg):
            await interaction.response.send_message("You don't have permission to dismiss the trader.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._lifecycle_lock:
            visit = await TraderVisit.objects.filter(active=True).order_by("-arrived_at").afirst()
            if not visit:
                await interaction.followup.send("The Wandering Tradesman is not currently active.", ephemeral=True)
                return
            await self._depart_trader(visit, cfg, reason="An administrator asked him to pack up early.")

        await interaction.followup.send("👋 The Wandering Tradesman has packed up and left.", ephemeral=True)
