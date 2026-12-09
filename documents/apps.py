from django.apps import AppConfig


class DocumentsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "documents"
    verbose_name = "Explore Library"

    def ready(self):
        from . import checks  # noqa: F401
        from . import set_signals  # noqa: F401
        from . import thumbnails  # noqa: F401  (registers the post_save hook)
        from . import verification_signals  # noqa: F401
