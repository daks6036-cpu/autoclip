#!/usr/bin/env python
"""单进程服务器：一个进程 = API + 构建好的前端 + 任务执行，不需要 Redis / Celery。

    python scripts/ops/serve_all.py                 # 0.0.0.0:8000，任务在进程内线程里跑
    python scripts/ops/serve_all.py --port 8080
    python scripts/ops/serve_all.py --celery        # 改回 Redis + Celery worker 拓扑

单进程模式做的事：
  * 打开 ``AUTOCLIP_LOCAL_TASKS=1``：``delay()`` / ``apply_async()`` / ``send_task()``
    都在当前进程的后台线程里执行（backend/core/celery_app.py），进度写 SQLite 供前端轮询；
  * 用 ``DATABASE_URL`` / ``AUTOCLIP_DATA_DIR`` 固定数据目录，前端 dist 由后端直接托管；
  * 关掉本地视频文件导入（``AUTOCLIP_ALLOW_FILE_IMPORT=0``）：素材只从链接来；
  * 自动发现 ffmpeg / ffprobe（环境变量 → 仓库 resources → .venv/bin → PATH）。

注意：单进程适合个人/单机部署。多用户、需要横向扩容时用 ``--celery``
（Redis + worker，见 DEPLOY.md）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _find_binary(name: str, env_var: str) -> Path | None:
    """按后端自己的顺序找 ffmpeg/ffprobe：环境变量 → resources → .venv/bin → PATH。"""
    from_env = os.getenv(env_var)
    if from_env:
        candidate = Path(from_env).expanduser()
        if candidate.is_file():
            return candidate
    candidates = [
        ROOT / "resources" / name / "bin" / name,
        ROOT / "resources" / name / name,
        ROOT / "resources" / name,
        ROOT / ".venv" / "bin" / name,
    ]
    if os.name == "nt":
        candidates.insert(0, ROOT / ".venv" / "Scripts" / f"{name}.exe")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    found = shutil.which(name)
    return Path(found) if found else None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="单进程启动 AutoClip（API + Web UI + 任务执行）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default=os.getenv("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    parser.add_argument("--data-dir", default=os.getenv("AUTOCLIP_DATA_DIR", str(ROOT / "data")))
    parser.add_argument(
        "--allowed-origins",
        default=os.getenv("AUTOCLIP_ALLOWED_ORIGINS", ""),
        help="逗号分隔的额外来源，支持 https://*.example.com 通配",
    )
    parser.add_argument(
        "--celery",
        action="store_true",
        help="不用进程内执行，改由 Redis + Celery worker 消费任务（需要它们已在运行）",
    )
    parser.add_argument("--log-level", default=os.getenv("AUTOCLIP_LOG_LEVEL", "info"))
    return parser


def configure_environment(args: argparse.Namespace) -> None:
    data_dir = Path(args.data_dir).expanduser().resolve()
    for sub in ("projects", "uploads", "temp", "output", "logs"):
        (data_dir / sub).mkdir(parents=True, exist_ok=True)

    os.environ["AUTOCLIP_DATA_DIR"] = str(data_dir)
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{data_dir / 'autoclip.db'}")
    os.environ.setdefault("ENVIRONMENT", "production")
    os.environ.setdefault("DEBUG", "false")

    if args.allowed_origins:
        os.environ["AUTOCLIP_ALLOWED_ORIGINS"] = args.allowed_origins

    for name, env_var in (("ffmpeg", "AUTOCLIP_FFMPEG_PATH"), ("ffprobe", "AUTOCLIP_FFPROBE_PATH")):
        if os.getenv(env_var):
            continue
        found = _find_binary(name, env_var)
        if found:
            os.environ[env_var] = str(found)

    # 切片服务：不接收本地视频上传（只认链接）。桌面应用不受影响。
    os.environ.setdefault("AUTOCLIP_ALLOW_FILE_IMPORT", "0")

    if args.celery:
        os.environ.pop("AUTOCLIP_LOCAL_TASKS", None)
    else:
        os.environ["AUTOCLIP_LOCAL_TASKS"] = "1"
    # 单进程部署仍然按 web 模式跑（路由、来源守卫、设置都按 web 处理）
    os.environ.pop("AUTOCLIP_DESKTOP_MODE", None)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    configure_environment(args)

    if not (ROOT / "frontend" / "dist" / "index.html").is_file():
        print(
            "frontend/dist 不存在：先执行 (cd frontend && npm ci && npm run build)",
            file=sys.stderr,
        )
        return 2

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    import uvicorn

    mode = "Redis + Celery" if args.celery else "单进程（进程内执行任务）"
    ffmpeg = os.getenv("AUTOCLIP_FFMPEG_PATH", "未找到")
    print(f"AutoClip 启动：{args.host}:{args.port}｜{mode}", flush=True)
    print(f"  数据目录: {os.environ['AUTOCLIP_DATA_DIR']}", flush=True)
    print(f"  数据库:   {os.environ['DATABASE_URL']}", flush=True)
    print(f"  ffmpeg:   {ffmpeg}", flush=True)
    print(f"  文件导入: {'允许' if os.getenv('AUTOCLIP_ALLOW_FILE_IMPORT') in {'1','true','yes','on'} else '关闭（只接受链接）'}", flush=True)
    if not args.celery:
        print("  Redis / Celery worker 不需要启动", flush=True)

    uvicorn.run(
        "backend.main:app",
        host=args.host,
        port=args.port,
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level=args.log_level,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
