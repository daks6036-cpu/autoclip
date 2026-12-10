"""
Celery应用配置
任务队列配置和初始化
"""

import logging
import os
from celery import Celery
from celery.schedules import crontab
from pathlib import Path

from backend.core.log_redaction import install_celery_log_redaction

install_celery_log_redaction()

# 设置默认配置模块
# os.environ.setdefault('CELERY_CONFIG_MODULE', 'backend.core.celery_app')

# 创建Celery应用
celery_app = Celery('autoclip')

# 配置Celery
class CeleryConfig:
    """Celery配置类"""
    
    # 任务序列化格式
    task_serializer = 'json'
    accept_content = ['json']
    result_serializer = 'json'
    timezone = 'Asia/Shanghai'
    enable_utc = True
    
    # Redis配置
    broker_url = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
    result_backend = os.getenv('REDIS_URL', 'redis://localhost:6379/0')
    
    # 任务配置
    task_always_eager = os.getenv('CELERY_ALWAYS_EAGER', 'False').lower() == 'true'  # 生产环境异步执行
    task_eager_propagates = True
    
    # 工作进程配置
    worker_prefetch_multiplier = 1
    worker_max_tasks_per_child = 1000
    worker_disable_rate_limits = True
    worker_concurrency = 1  # 强制设置并发数为1，防止重复处理
    
    # 任务路由
    task_routes = {
        'backend.tasks.processing.*': {'queue': 'processing'},
        'backend.tasks.video.*': {'queue': 'video'},
        'backend.tasks.notification.*': {'queue': 'notification'},
        'backend.tasks.import_processing.*': {'queue': 'processing'},  # 导入任务路由
    }
    
    # 定时任务配置
    beat_schedule = {
        'cleanup-expired-tasks': {
            'task': 'backend.tasks.maintenance.cleanup_expired_tasks',
            'schedule': crontab(hour=2, minute=0),  # 每天凌晨2点
        },
        'health-check': {
            'task': 'backend.tasks.maintenance.health_check',
            'schedule': crontab(minute='*/5'),  # 每5分钟
        },
    }
    
    # 结果配置
    result_expires = 3600  # 1小时
    task_ignore_result = False
    
    # 日志配置
    worker_log_format = '[%(asctime)s: %(levelname)s/%(processName)s] %(message)s'
    worker_task_log_format = '[%(asctime)s: %(levelname)s/%(processName)s] [%(task_name)s(%(task_id)s)] %(message)s'

# 应用配置
celery_app.config_from_object(CeleryConfig)


LOCAL_TASK_VALUES = {"1", "true", "yes", "on"}


def _is_desktop_mode() -> bool:
    return os.getenv("AUTOCLIP_DESKTOP_MODE", "").lower() in {"1", "true", "yes"}


def tasks_run_locally() -> bool:
    """任务是否在当前进程里跑（不需要 broker / worker）。

    两种情况：桌面安装包（没有 Redis），以及单进程部署
    （``AUTOCLIP_LOCAL_TASKS=1``，由一个 uvicorn 进程同时提供 API 和任务执行）。
    """
    if _is_desktop_mode():
        return True
    return os.getenv("AUTOCLIP_LOCAL_TASKS", "").strip().lower() in LOCAL_TASK_VALUES


class _LocalAsyncResult:
    """轻量级 AsyncResult 替身，桌面模式本地线程执行时返回。"""

    def __init__(self, task_id: str):
        self.id = task_id
        self.task_id = task_id
        self.state = "PENDING"

    def get(self, *args, **kwargs):
        return None

    def ready(self) -> bool:
        return False


class DesktopAwareTask(celery_app.Task):
    """桌面安装包里没有 Redis broker，生产 core.celery_app 又指向 redis://localhost。

    所有端点都用 `task.delay(...)` / `apply_async(...)` 派发任务，默认会把任务塞进
    Redis 队列 —— 桌面模式下没人消费，于是永远卡在 0%「初始化中」。

    这里在桌面模式下把 apply_async 改成「在后台守护线程里同步执行 apply()」：
    不依赖任何 broker，立即返回，进度照常写库供前端轮询。生产模式行为不变。
    """

    def apply_async(self, args=None, kwargs=None, task_id=None, **options):
        if tasks_run_locally():
            import threading
            import uuid

            tid = task_id or str(uuid.uuid4())
            call_args = list(args) if args else []
            call_kwargs = dict(kwargs) if kwargs else {}

            def _run():
                try:
                    self.apply(args=call_args, kwargs=call_kwargs, task_id=tid)
                except Exception as exc:  # noqa: BLE001
                    import logging
                    logging.getLogger(__name__).error(
                        f"桌面模式本地执行任务失败 {self.name} ({tid}): {exc}", exc_info=True
                    )

            threading.Thread(target=_run, name=f"task-{self.name}", daemon=True).start()
            return _LocalAsyncResult(tid)

        return super().apply_async(args=args, kwargs=kwargs, task_id=task_id, **options)

    def update_state(self, task_id=None, state=None, meta=None, **kwargs):
        # 本地执行时没有 Redis 结果后端；任务里的 self.update_state() 会直接 ConnectionRefused，
        # 把整条导入任务拖死。用户可见进度走 simple_progress，这里丢弃即可
        if tasks_run_locally():
            return None
        return super().update_state(task_id=task_id, state=state, meta=meta, **kwargs)


# 桌面模式 / 单进程模式下让所有 @celery_app.task 使用上面的本地执行基类
celery_app.Task = DesktopAwareTask


def _resolve_registered_task(name: str):
    """按名字取已注册任务；兼容 `tasks.x.y` 这种历史写法。"""
    try:
        celery_app.loader.import_default_modules()
    except Exception:  # noqa: BLE001 - 导入失败时退回原名字查表
        pass
    tasks = celery_app.tasks
    for candidate in (name, f"backend.{name}"):
        task = tasks.get(candidate)
        if task is not None:
            return task
    suffix = f".{name}"
    for key, task in tasks.items():
        if key.endswith(suffix):
            return task
    return None


_original_send_task = celery_app.send_task


def _send_task_with_local_support(name, args=None, kwargs=None, task_id=None, **options):
    """本地执行模式下的 send_task：按名字找到任务，交给本地线程执行。

    `send_task` 不经过 Task 类，所以 DesktopAwareTask.apply_async 拦不到它。
    单进程部署里没有 broker，这里必须自己转发；远端模式行为完全不变。
    """
    if tasks_run_locally():
        task = _resolve_registered_task(name)
        if task is not None:
            return task.apply_async(args=args, kwargs=kwargs, task_id=task_id, **options)
        logging.getLogger(__name__).warning(
            "本地执行模式下找不到任务 %s，已退回队列派发（需要 broker）", name
        )
    return _original_send_task(name, args=args, kwargs=kwargs, task_id=task_id, **options)


celery_app.send_task = _send_task_with_local_support

# 自动发现任务
celery_app.autodiscover_tasks([
    'backend.tasks.processing',
    'backend.tasks.video', 
    'backend.tasks.notification',
    'backend.tasks.maintenance',
    'backend.tasks.import_processing'  # 添加导入处理任务
])

if __name__ == '__main__':
    celery_app.start()