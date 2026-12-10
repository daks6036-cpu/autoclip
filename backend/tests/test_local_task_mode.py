"""单进程任务执行（AUTOCLIP_LOCAL_TASKS）与队列模式的边界。

单进程部署不需要 Redis / Celery worker：`delay()` / `apply_async()` / `send_task()`
都必须在当前进程的后台线程里跑，并且返回一个带 id 的结果对象（调用方会读 `.id`）。
队列模式必须保持原样：仍然是 `send_task` 派发，不能被本地线程截胡。
"""
from __future__ import annotations

import threading
import time

import pytest

from backend.core import celery_app as celery_module
from backend.core.celery_app import celery_app, tasks_run_locally


@pytest.fixture
def local_tasks(monkeypatch):
    monkeypatch.setenv("AUTOCLIP_LOCAL_TASKS", "1")
    monkeypatch.delenv("AUTOCLIP_DESKTOP_MODE", raising=False)
    yield
    monkeypatch.delenv("AUTOCLIP_LOCAL_TASKS", raising=False)


def test_local_flag_does_not_flip_desktop_mode(monkeypatch):
    monkeypatch.setenv("AUTOCLIP_LOCAL_TASKS", "true")
    monkeypatch.delenv("AUTOCLIP_DESKTOP_MODE", raising=False)

    assert tasks_run_locally() is True
    # 单进程部署仍然按 web 模式运行，不能因为任务本地执行就变成桌面模式
    assert celery_module._is_desktop_mode() is False


def test_desktop_mode_still_runs_tasks_locally(monkeypatch):
    monkeypatch.delenv("AUTOCLIP_LOCAL_TASKS", raising=False)
    monkeypatch.setenv("AUTOCLIP_DESKTOP_MODE", "1")

    assert tasks_run_locally() is True


@pytest.fixture
def probe_task():
    ran = threading.Event()
    seen: dict[str, object] = {}

    @celery_app.task(name="backend.tests.probe.local_task", bind=True)
    def _probe(self, value=None):  # noqa: ANN001
        seen["value"] = value
        seen["task_id"] = self.request.id
        ran.set()
        return value

    yield type("Probe", (), {"event": ran, "seen": seen})()

    celery_app.tasks.pop("backend.tests.probe.local_task", None)


def test_send_task_runs_in_process_without_broker(local_tasks, probe_task, monkeypatch):
    def _no_broker(*_args, **_kwargs):
        raise AssertionError("本地执行模式不应该碰 broker")

    monkeypatch.setattr(celery_module, "_original_send_task", _no_broker)

    result = celery_app.send_task("backend.tests.probe.local_task", args=["hello"])

    assert probe_task.event.wait(5), "本地任务没有被执行"
    assert probe_task.seen["value"] == "hello"
    assert result.id == probe_task.seen["task_id"]
    assert result.state == "PENDING"


def test_legacy_dotted_task_name_still_resolves(local_tasks, probe_task, monkeypatch):
    monkeypatch.setattr(
        celery_module, "_original_send_task", lambda *a, **k: pytest.fail("不该派发到队列")
    )

    celery_app.send_task("tests.probe.local_task", args=[1])

    assert probe_task.event.wait(5)


def test_queue_mode_keeps_using_the_broker(monkeypatch, probe_task):
    monkeypatch.delenv("AUTOCLIP_LOCAL_TASKS", raising=False)
    monkeypatch.delenv("AUTOCLIP_DESKTOP_MODE", raising=False)
    calls = {}

    def _send(name, args=None, kwargs=None, task_id=None, **options):
        calls["name"] = name
        calls["args"] = args
        return type("R", (), {"id": "remote-1"})()

    monkeypatch.setattr(celery_module, "_original_send_task", _send)

    result = celery_app.send_task("backend.tests.probe.local_task", args=["remote"])

    assert calls == {"name": "backend.tests.probe.local_task", "args": ["remote"]}
    assert result.id == "remote-1"
    assert not probe_task.event.wait(0.2), "队列模式不应该在本地执行任务"


def test_delay_returns_immediately_while_task_keeps_running(local_tasks):
    started = threading.Event()
    release = threading.Event()

    @celery_app.task(name="backend.tests.probe.slow_task", bind=True)
    def _slow(self):  # noqa: ANN001
        started.set()
        release.wait(5)

    try:
        begin = time.monotonic()
        result = _slow.delay()
        elapsed = time.monotonic() - begin

        assert elapsed < 2, "delay() 不能在请求线程里同步跑任务"
        assert result.id
        assert started.wait(5)
    finally:
        release.set()
        celery_app.tasks.pop("backend.tests.probe.slow_task", None)
