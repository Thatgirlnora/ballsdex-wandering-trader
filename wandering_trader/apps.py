from django.apps import AppConfig


class WanderingTraderConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "wandering_trader"
    verbose_name = "Wandering Tradesman"
    dpy_package = "wandering_trader.ext"
