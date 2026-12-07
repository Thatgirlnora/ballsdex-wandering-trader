from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from bd_models.models import Ball, Player, Special


class TraderSettings(models.Model):
    """Singleton configuration editable directly in the Django Admin Panel."""

    min_interval_hours = models.FloatField(
        default=3.0,
        validators=[MinValueValidator(0.05)],
        help_text="Minimum hours between trader visits.",
    )
    max_interval_hours = models.FloatField(
        default=6.0,
        validators=[MinValueValidator(0.05)],
        help_text="Maximum hours between trader visits.",
    )
    min_stay_minutes = models.PositiveIntegerField(
        default=45,
        validators=[MinValueValidator(1)],
        help_text="Minimum minutes the trader stays once he arrives.",
    )
    max_stay_minutes = models.PositiveIntegerField(
        default=90,
        validators=[MinValueValidator(1)],
        help_text="Maximum minutes the trader stays once he arrives.",
    )
    shop_slots = models.PositiveSmallIntegerField(
        default=4,
        validators=[MinValueValidator(1), MaxValueValidator(4)],
        help_text="Number of distinct countryballs offered per visit (1 to 4).",
    )
    min_stock_per_slot = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        help_text="Minimum stock rolled for a shop slot.",
    )
    max_stock_per_slot = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1)],
        help_text="Maximum stock rolled for common items.",
    )
    max_purchases_per_user = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        help_text="Maximum copies of each shop slot one player can buy per visit.",
    )
    base_price = models.PositiveBigIntegerField(
        default=250,
        validators=[MinValueValidator(1)],
        help_text="Price (in Ballsbux) for the most common countryball in your dex.",
    )
    max_price = models.PositiveBigIntegerField(
        default=250_000,
        validators=[MinValueValidator(1)],
        help_text="Maximum price cap (in Ballsbux) for the rarest cards.",
    )
    rarity_exponent = models.FloatField(
        default=1.15,
        validators=[MinValueValidator(0.1)],
        help_text="Controls how steeply prices rise for rarer cards (1.0 = linear, 1.2 = steeper).",
    )
    special_chance = models.FloatField(
        default=0.20,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        help_text="Probability (0.0 to 1.0) that a shop slot rolls an active Special variant.",
    )
    special_price_multiplier = models.FloatField(
        default=1.75,
        validators=[MinValueValidator(1.0)],
        help_text="Price multiplier applied when a shop slot rolls a Special.",
    )
    allow_server_admins_summon = models.BooleanField(
        default=True,
        help_text="Allow server admins with Manage Server permission to run /trader summon and /trader dismiss.",
    )

    class Meta:
        verbose_name = "Trader Settings"
        verbose_name_plural = "Trader Settings"

    def __str__(self) -> str:
        return "Wandering Tradesman Global Settings"

    @classmethod
    async def aget_solo(cls) -> "TraderSettings":
        obj, _ = await cls.objects.aget_or_create(pk=1)
        return obj


class TraderGuildChannel(models.Model):
    """Per-server channel configuration."""

    guild_id = models.BigIntegerField(unique=True, help_text="Discord Server (Guild) ID.")
    channel_id = models.BigIntegerField(help_text="Discord Text Channel ID for trader announcements.")
    active_message_id = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="Message ID of the current visit embed (managed automatically).",
    )

    class Meta:
        verbose_name = "Server Channel"
        verbose_name_plural = "Server Channels"

    def __str__(self) -> str:
        return f"Guild {self.guild_id} -> Channel {self.channel_id}"


class TraderScheduleState(models.Model):
    """Tracks the next scheduled arrival timestamp across restarts."""

    next_arrival_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Schedule State"
        verbose_name_plural = "Schedule State"

    def __str__(self) -> str:
        return f"Next arrival: {self.next_arrival_at or 'Unscheduled'}"

    @classmethod
    async def aget_solo(cls) -> "TraderScheduleState":
        obj, _ = await cls.objects.aget_or_create(pk=1)
        return obj


class TraderVisit(models.Model):
    """Represents a single arrival/visit of the Wandering Tradesman."""

    visit_code = models.CharField(max_length=16, unique=True)
    active = models.BooleanField(default=True, db_index=True)
    arrived_at = models.DateTimeField(auto_now_add=True)
    depart_at = models.DateTimeField()
    ended_reason = models.CharField(max_length=128, blank=True, default="")

    class Meta:
        ordering = ["-arrived_at"]
        verbose_name = "Trader Visit"
        verbose_name_plural = "Trader Visits"

    def __str__(self) -> str:
        status = "ACTIVE" if self.active else "ENDED"
        return f"Visit {self.visit_code} ({status})"


class TraderShopItem(models.Model):
    """An individual card slot sold during a TraderVisit."""

    visit = models.ForeignKey(TraderVisit, on_delete=models.CASCADE, related_name="items")
    slot = models.PositiveSmallIntegerField(help_text="0-indexed button slot.")
    ball = models.ForeignKey(Ball, on_delete=models.CASCADE)
    special = models.ForeignKey(Special, on_delete=models.SET_NULL, null=True, blank=True)
    price = models.PositiveBigIntegerField()
    stock = models.PositiveSmallIntegerField()
    max_stock = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ["slot"]
        unique_together = [("visit", "slot")]
        verbose_name = "Shop Item"
        verbose_name_plural = "Shop Items"

    def __str__(self) -> str:
        sp = f" [{self.special.name}]" if self.special_id else ""
        return f"#{self.slot + 1} {self.ball.country}{sp} ({self.stock}/{self.max_stock})"


class TraderPurchase(models.Model):
    """Audit log of every purchase and per-user limit tracker."""

    visit = models.ForeignKey(TraderVisit, on_delete=models.CASCADE, related_name="purchases")
    shop_item = models.ForeignKey(TraderShopItem, on_delete=models.CASCADE, related_name="purchases")
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="trader_purchases")
    price_paid = models.PositiveBigIntegerField()
    purchased_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-purchased_at"]
        verbose_name = "Purchase Log"
        verbose_name_plural = "Purchase Logs"

    def __str__(self) -> str:
        return f"{self.player} bought {self.shop_item.ball.country} for {self.price_paid:,}"
