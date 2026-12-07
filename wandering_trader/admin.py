from django.contrib import admin

from .models import (
    TraderGuildChannel,
    TraderPurchase,
    TraderScheduleState,
    TraderSettings,
    TraderShopItem,
    TraderVisit,
)


@admin.register(TraderSettings)
class TraderSettingsAdmin(admin.ModelAdmin):
    fieldsets = (
        (
            "Schedule & Stay Duration",
            {
                "fields": (
                    ("min_interval_hours", "max_interval_hours"),
                    ("min_stay_minutes", "max_stay_minutes"),
                )
            },
        ),
        (
            "Shop Stock & Player Limits",
            {
                "fields": (
                    "shop_slots",
                    ("min_stock_per_slot", "max_stock_per_slot"),
                    "max_purchases_per_user",
                )
            },
        ),
        (
            "Dynamic Rarity Pricing",
            {
                "fields": (
                    ("base_price", "max_price"),
                    "rarity_exponent",
                )
            },
        ),
        (
            "Special Variants & Permissions",
            {
                "fields": (
                    ("special_chance", "special_price_multiplier"),
                    "allow_server_admins_summon",
                )
            },
        ),
    )

    def has_add_permission(self, request) -> bool:
        return not TraderSettings.objects.exists()

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(TraderGuildChannel)
class TraderGuildChannelAdmin(admin.ModelAdmin):
    list_display = ("guild_id", "channel_id", "active_message_id")
    search_fields = ("guild_id", "channel_id")


@admin.register(TraderScheduleState)
class TraderScheduleStateAdmin(admin.ModelAdmin):
    list_display = ("next_arrival_at",)

    def has_add_permission(self, request) -> bool:
        return not TraderScheduleState.objects.exists()

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


class TraderShopItemInline(admin.TabularInline):
    model = TraderShopItem
    extra = 0
    autocomplete_fields = ("ball", "special")
    fields = ("slot", "ball", "special", "price", "stock", "max_stock")


@admin.register(TraderVisit)
class TraderVisitAdmin(admin.ModelAdmin):
    list_display = ("visit_code", "active", "arrived_at", "depart_at", "ended_reason")
    list_filter = ("active",)
    search_fields = ("visit_code",)
    inlines = [TraderShopItemInline]


@admin.register(TraderPurchase)
class TraderPurchaseAdmin(admin.ModelAdmin):
    list_display = ("purchased_at", "player", "shop_item", "price_paid", "visit")
    list_filter = ("purchased_at",)
    search_fields = ("player__discord_id", "shop_item__ball__country", "visit__visit_code")
    autocomplete_fields = ("player", "shop_item", "visit")
