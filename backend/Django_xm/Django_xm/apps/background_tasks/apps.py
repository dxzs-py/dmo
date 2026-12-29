from django.apps import AppConfig


class BackgroundTasksConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "Django_xm.apps.background_tasks"
    verbose_name = "异步后台任务模块"

    def ready(self):
        from Django_xm.apps.ai_engine.subagent_runtime.lifecycle import get_lifecycle_manager
        from Django_xm.apps.background_tasks.services.notifications import handle_task_terminal

        get_lifecycle_manager().register_terminal_listener(handle_task_terminal)
