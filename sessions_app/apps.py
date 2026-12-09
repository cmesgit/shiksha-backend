from django.apps import AppConfig


class SessionsAppConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "sessions_app"
    verbose_name = "Private Sessions"

    def ready(self):
        # Registers the durable-transfer system check (COLLAB_DURABLE_ROOT
        # must never sit under the public MEDIA_ROOT).
        from .collaboration import storage  # noqa: F401
