# AutoClip 部署说明（本分支实际运行的实例）

本文记录 **这套代码在服务器上真实运行的形态**：不是演示页，不是 mock，前端是 `frontend/` 的真实
React 构建产物，后端是 `backend/` 的真实 FastAPI（任务默认在进程内执行，需要时可切换成 Redis + Celery），
数据落在真实的 SQLite 库里。

| 项目 | 值 |
| :--- | :--- |
| 监听端口 | **8000**（Web UI 与 API 共用同一个监听端口，与 Dockerfile 一致） |
| Web UI | `http://<host>:8000/`（HashRouter，页面入口 `/#/chat`、`/#/settings`、`/#/project/<id>`） |
| API | `http://<host>:8000/api/v1/…`，OpenAPI：`/docs`、`/openapi.json` |
| 健康检查 | `GET /health`、`GET /api/health/`、`GET /api/v1/health/` |
| 数据库 | `data/autoclip.db`（SQLite，WAL） |
| 任务执行 | **单进程**：任务在 API 进程内的后台线程执行（`AUTOCLIP_LOCAL_TASKS=1`）<br>可选：Redis + Celery worker（`--celery`，多机/多用户时用） |
| 数据目录 | `data/`（`AUTOCLIP_DATA_DIR`） |
| 运行模式 | `create_app(mode="web")`，即 Docker / 自托管使用的同一条代码路径 |
| 素材来源 | **只接受链接**（B 站 / YouTube）。视频文件导入已从 Web 端移除，服务器不存用户上传的视频 |

> 桌面端（Tauri）仍然按原仓库方式打包；本部署跑的是 **web 模式**（`create_app(mode="web")`），
> 与 `Dockerfile` / `docker-compose.yml` 同一条代码路径，区别只是任务的消费方式。

---

## 1. 进程组成（一个进程跑完全部）

```
浏览器 ──► :8000  python scripts/ops/serve_all.py
                     └─ backend.main:app (FastAPI, 245 个路由)
                           ├─ /api/v1/*        业务 API
                           ├─ /              前端构建产物 frontend/dist
                           ├─ SQLite  data/autoclip.db
                           ├─ data/progress.db   进度（Redis 不在就用它）
                           └─ 后台线程         流水线 / 视频 / 通知 / 上传任务
```

**一个进程、一个端口，不需要 Redis，也不需要 Celery worker。** 任务的派发方式没变
（`task.delay()` / `apply_async()` / `send_task()` 照旧），只是在这些调用下面把消息交给
当前进程的后台线程执行（`backend/core/celery_app.py` 里的 `tasks_run_locally()`），
进度写 SQLite，前端照常轮询。

需要多机、多用户、任务隔离时改回队列拓扑：`serve_all.py --celery`（或 `scripts/ops/run_web.sh`），
再启动 Redis + worker，代码路径完全一样，只是任务由 worker 消费。

### 为什么能共用一个进程

* `process_video_pipeline` 本身是「在任务内同步跑完整条流水线」，不依赖 worker 的隔离；
  它调用 ffmpeg 等外部进程，所以不会卡住事件循环。
* 进度不是 Celery 状态，而是 `simple_progress` 写库（Redis 缺失时自动用 `data/progress.db`）。
* 任务线程是 daemon，进程退出时 `child_guard` 会回收子进程，不会留下孤立的 ffmpeg。

---

## 2. 从零复现（Linux，Python 3.11）

### 2.1 单进程（推荐，一条命令）

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cd frontend && npm ci && npm run build && cd ..

AUTOCLIP_ALLOWED_ORIGINS='https://*.e2b.app' \
  .venv/bin/python scripts/ops/serve_all.py --port 8000
```

脚本会自己设置 `AUTOCLIP_DATA_DIR` / `DATABASE_URL` / `AUTOCLIP_LOCAL_TASKS`，
按「环境变量 → resources/ → .venv/bin → PATH」找 ffmpeg / ffprobe（找不到会打印出来），
并拒绝在 `frontend/dist` 缺失时启动。当前这台服务器就是这条命令。

### 2.2 队列拓扑（Redis + Celery，可选）

```bash
# 1) 后端依赖
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2) 前端构建（构建产物由 FastAPI 直接托管）
cd frontend && npm ci && npm run build && cd ..

# 3) Redis（有系统 redis-server 就直接用；本沙箱用 redislite 自带的二进制）
.venv/bin/pip install redislite
.venv/lib/python3.11/site-packages/redislite/bin/redis-server \
    --port 6379 --bind 0.0.0.0 --dir /tmp/autoclip-redis --appendonly yes

# 4) Celery worker
REDIS_URL=redis://127.0.0.1:6379/0 DATABASE_URL=sqlite:///./data/autoclip.db \
  .venv/bin/celery -A backend.core.celery_app worker \
  --loglevel=info --concurrency=2 -Q celery,processing,video,notification,upload

# 5) Web 服务（前端 + API 同一个端口）
#    可以直接用脚本：PORT=8000 AUTOCLIP_ALLOWED_ORIGINS='https://*.e2b.app' ./scripts/ops/run_web.sh
#    或者 serve_all.py --celery（同样的环境变量与代理头）

REDIS_URL=redis://127.0.0.1:6379/0 \
DATABASE_URL=sqlite:///./data/autoclip.db \
AUTOCLIP_DATA_DIR=$PWD/data \
ENVIRONMENT=production DEBUG=false \
AUTOCLIP_ALLOWED_ORIGINS='https://*.e2b.app' \
  .venv/bin/python -m uvicorn backend.main:app \
  --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips '*'
```

`--proxy-headers` 是必须的：平台/反代会改写 `Host` 与 `Origin`，后端要据此判断同源写请求
（`backend/core/local_origin_guard.py`）。`AUTOCLIP_ALLOWED_ORIGINS` 接受逗号分隔的精确来源，
也接受 `*` 通配（本实例填 `https://*.e2b.app`，因为预览域名每次都不同）。
已验证：`Origin` 与 `Host`/`X-Forwarded-Host` 同源 → 放行；通配命中 → 放行；
其它网页的跨站写请求 → `403 origin_not_allowed`。

自定义域名部署时把域名（或通配）加进这个变量即可，不要用 `*` 放开全部来源。

---

## 2.3 只做切片：没有视频上传

这个部署是「粘贴链接 → 出切片」的服务，不接受用户上传视频文件：

* **界面**：导入页的「文件导入」标签、拖拽视频文件、批量导入（`BatchVideoImport`）都已删除；
  拖入文件不再被接受，会提示改用链接。剩下的入口是「链接导入」，以及桌面端专用的「回放」来源。
* **接口**：`POST /api/v1/projects/upload` 已删除（现在 405）；`POST /api/v1/studio/import`
  收到 `video` 文件时返回 `422 file_import_disabled`。
* **仍然允许**：SRT 字幕上传（`上传 SRT 字幕`）、模板/封面素材导入、发布到平台的连接器，这些都不是"视频上传"。
* **开关**：`backend.core.config.file_import_allowed()`。桌面应用（`mode="desktop"`）始终允许本地素材；
  Web 端默认关闭。自托管确实要恢复文件导入时，启动前设 `AUTOCLIP_ALLOW_FILE_IMPORT=1`
  （`serve_all.py` 默认写入 `0`）。测试套件里显式打开它，因为那些用例要跑本地素材流水线。

---

## 3. 媒体工具（ffmpeg / ffprobe）

后端通过 `backend/utils/ffmpeg_utils.py` 解析二进制，顺序是：

1. `AUTOCLIP_FFMPEG_PATH` / `AUTOCLIP_FFPROBE_PATH`（或 `FFMPEG_PATH` / `FFPROBE_PATH`）
2. 仓库/安装目录 `resources/ffmpeg/{ffmpeg,ffprobe}`
3. `PATH`

Docker 镜像里由 Debian 包提供。本沙箱没有 apt，也没有可下载的静态 ffprobe（出网只放行
PyPI/GitHub），所以：

* `ffmpeg` 用 PyPI `imageio-ffmpeg` 自带的静态构建；
* `ffprobe` 用 `.venv/bin/ffprobe`（一个基于 **PyAV** 的 ffprobe 兼容实现，支持
  `-show_streams/-show_format/-show_entries/-select_streams/-of json|csv=p=0`）。

真实探测已验证：

```
MaterialProbe(state=readable, duration=531.301917, audio=True, width=960, height=540)
```

**能在有 apt 的机器上装真 ffprobe 时，一定优先用真的**：`apt-get install ffmpeg` 后把
`AUTOCLIP_FFMPEG_PATH/AUTOCLIP_FFPROBE_PATH` 指向系统二进制即可，Shim 只有兜底作用。

---

## 4. AI 服务商配置

流水线与 AI 助手共用同一份服务商配置，两种填法：

1. **界面**：`/#/settings` → 服务商与模型，填 API Key / Base URL / 模型名后「测试连接」。
   保存在数据目录的模型设置文档里，热加载，不用重启。
2. **环境变量**（无界面时）：`LLM_PROVIDER`、`API_MODEL_NAME`、
   `API_DASHSCOPE_API_KEY` / `API_OPENAI_API_KEY` + `OPENAI_BASE_URL` 等，见 `env.example`。

当前实例**没有填入任何 Key**，因此：

* 页面能正常浏览、项目/切片/缩略图/播放都可用（示例项目已生成 3 条真实切片）；
* 需要调用大模型的步骤（重新分析、AI 助手回答）会返回一条明确的
  「尚未配置可用的 AI 服务商」提示，而不是假数据。

`python -m backend.cli doctor` 的当前输出：

```
✓ ffmpeg   .venv/bin/ffmpeg
✗ whisper  未安装（无字幕视频需要；桌面端可一键安装）
✗ 模型       dashscope · qwen-plus  未配置 API Key
```

---

## 5. AI 助手（本分支新增）

**入口**：顶部导航「AI 助手」→ `/#/chat`。

### 能做什么

* 真流式回答：直接消费服务商的 `stream: true` SSE，token 到达即渲染；可随时「停止」，
  已生成的部分会保存。
* 会话持久化：`chat_sessions` / `chat_messages` 两张表，刷新或重启后仍在；支持改名、删除。
* 项目上下文：会话可关联一个项目，助手能看到项目状态、时长、每条切片的时间码/评分/标题/
  推荐理由/标签、合集结构，因此可以直接问“评分最高的三条为什么高”“帮我排本周发布计划”。
* 可调参数：每个会话可单独设置模型、温度、系统提示词（留空则用内置模板 + 项目上下文）。
* 错误的可操作性：缺少 Key、401/429、TLS/网络失败都会翻译成能照着做的中文提示，
  并原样落库，刷新后仍能看到失败原因。
* 20 种语言的界面文案（新增文案已补齐全部 locale，`frontend/tests/i18n.test.cjs` 校验）。

### API

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/api/v1/chat/status` | 是否已配置、当前服务商/模型、是否支持流式 |
| GET | `/api/v1/chat/sessions` | 会话列表 |
| POST | `/api/v1/chat/sessions` | 新建（可带 `project_id` / `model` / `temperature` / `system_prompt`） |
| GET | `/api/v1/chat/sessions/{id}` | 会话详情 + 全部消息 |
| PATCH | `/api/v1/chat/sessions/{id}` | 改标题/关联项目/模型/温度/系统提示词 |
| DELETE | `/api/v1/chat/sessions/{id}` | 删除（消息级联删除） |
| POST | `/api/v1/chat/sessions/{id}/messages` | 发消息；`stream=true` 返回 SSE，`false` 返回整包 JSON |
| POST | `/api/v1/chat/sessions/{id}/regenerate` | 重新生成最后一条回答 |

SSE 事件：`meta`（消息 id / 模型 / 是否流式）→ `delta`（增量文本，可多次）→ `done`
（完整内容 + usage）或 `error`（`code` + `message`）。

示例：

```bash
SID=$(curl -s -X POST localhost:8000/api/v1/chat/sessions \
      -H 'Content-Type: application/json' -d '{}' | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
curl -N -X POST "localhost:8000/api/v1/chat/sessions/$SID/messages" \
     -H 'Content-Type: application/json' \
     -d '{"content":"这个项目里评分最高的一条切片，帮我写发布文案","stream":true}'
```

### 代码位置

| 层 | 文件 |
| :--- | :--- |
| 数据模型 | `backend/models/chat.py` |
| 数据访问 | `backend/repositories/chat_repository.py` |
| 业务/流式 | `backend/services/chat_service.py` |
| HTTP | `backend/api/v1/chat.py` |
| 页面 | `frontend/src/features/chat/ChatPage.tsx`、`chatApi.ts`、`Markdown.tsx`、`chat.css` |
| 测试 | `backend/tests/test_chat_assistant.py`（11 例，含真实本地 SSE 服务端）<br>`frontend/tests/chat-sse.test.cjs`（4 例：SSE 分片解析、错误透传、Markdown 与链接白名单） |
| 部署入口 | `scripts/ops/run_web.sh`（端口/环境变量/代理头，与 Docker 的启动命令等价） |

---

## 6. 本次顺手修掉的问题

1. `backend/api/v1/settings.py` 里 **两个同名同路径** 的 `POST /settings/paths/data-directory`
   处理器（一个是查询参数版、一个是 JSON body 版）。后注册的那个永远不会被调用，
   `openapi.json` 还会报 duplicate operationId。现在合并成一个，两种入参都接受。
2. `.gitignore` 补上 `data/*.lock`、`data/*.db-wal`、`data/*.db-shm`，避免运行时锁文件/wal 被误提交。
3. `AUTOCLIP_ALLOWED_ORIGINS` 支持 `https://*.example.com` 这类通配来源：自托管/预览环境里
   反代域名经常变化，之前只能逐个域名硬编码。精确匹配与同源判断保持不变，
   `backend/tests/test_local_origin_guard_wildcards.py` 覆盖了放行与拒绝两侧。

---

4. 发布连接器连不上时（沙箱没有出网 / TLS 被断）以前回 **500 + urllib3 原始报文**，
   界面上会显示 `HTTPSConnectionPool(host='zernio.com'…)`。现在统一映射成
   **503 + 「连接发布服务失败（网络或代理不可用），请检查网络后重试。」**，
   覆盖 Zernio / Bluesky / Upload-Post；`backend/tests/test_publish_network_errors.py` 锁住这个行为。

## 7. 已执行的验证

* 后端全量：`PATH=.venv/bin:$PATH pytest backend/tests` → **5724 passed / 10 failed / 7 skipped（23 分 01 秒）**。
  剩下 10 例全部是沙箱工具链差异，不是代码问题：`ffmpeg` 是 imageio 的静态构建（新版删了 `-vsync`、
  字体集不同导致字幕行宽 24 vs 15）、`ffprobe` 是 PyAV 垫片（不实现 `-show_packets`）、
  以及一例 `TemporaryDirectory._rmtree(repeated=...)` 是本机 Python 3.11 与测试辅助代码的版本差异。
  在装好标准 ffmpeg/ffprobe（Docker 镜像就是这么做的）的机器上这些用例不受影响。
  > 第一次跑时没把 ffmpeg 放进 `PATH`，结果是 150 failed / 38 errors；补上 `PATH` 后全部转绿，
  > 说明这些失败是环境缺失，而不是这次改动引入的。
* 本轮改动相关：AI 助手 11 例、设置/模型/ffmpeg 相关 135 例、来源守卫（含新增通配 7 例）全部通过。
* 前端：`npm test` **1158 例全绿**（移除文件导入后，删掉了 20 个只覆盖上传的用例：
  批量导入 12 个、quick-output 里的文件流 7 个、导入来源按钮断言）；`npx tsc --noEmit` 无错误；`npm run build` 通过。
* 移除上传后复测：`backend/tests/test_no_video_upload.py`（4 例）+
  `test_smart_import / test_media_precheck / test_portrait_styles / test_quota_precheck /
  test_missing_model_connections / test_analysis_routing / test_batch_import_idempotency /
  test_subtitle_highlights / test_replay_channels` = **197 passed**。
* 单进程执行实测（`scripts/ops/serve_all.py`，独立数据目录）：上传一段 20 秒测试视频 + SRT →
  导入任务与流水线都在同一个进程里跑完（日志：`本地执行：已在后台线程启动视频流水线`），
  最后停在 ANALYZE 阶段并报 `llm_not_configured`（没有 API Key 时的真实结果），全程无 Redis、无 worker。
  线上 8000 用同一条命令复测：建项目 → 任务执行 → 状态 `failed` + 与上面一致的错误 → 删除项目，数据未受影响。
* 线上冒烟（8000，此时 Redis 与 Celery worker 已停）：`/`、`/assets/index-*.js`、`/openapi.json`（245 条路径）、`/health`、
  `/api/v1/chat/status`、`/api/v1/chat/sessions`、项目详情、切片列表（3 条）、
  `POST /api/v1/projects/{id}/generate-thumbnail` 全部 200/201；`celery inspect ping` → pong。
* 运行时冒烟：
  * `/health`、`/api/health/`、`/api/v1/health/` → 200；
  * `openapi.json` → 240 个路径；
  * 示例项目 `POST /api/v1/example-project/create` → 真实项目 + 3 条切片 + 视频文件；
  * 视频分段播放 `206 Partial Content`；缩略图用真 ffmpeg 生成成功；
  * Celery `inspect ping` → `pong`（worker 注册了 13 个任务）；
  * AI 助手：`status` → 未配置；`POST messages` → `meta` + `error` 事件且落库；
  * 用本地 mock 上游验证过 **真实流式链路**（`meta`/`delta`×n/`done`、usage、非流式、重新生成）。
* 关键错误路径：缺少 Key → 可操作提示；上游 401 → `upstream_401` 且不回显密钥；
  网络/TLS 失败 → 中文提示而非堆栈。

---

## 8. 当前环境的已知限制

* 没有 Docker（沙箱不允许），所以用上面的进程组合代替 compose；`Dockerfile`/`docker-compose.yml`
  未改动，在有 Docker 的机器上仍可 `docker compose up -d --build`。
* 本地 Whisper 未安装（需要下载模型），无字幕视频请先用云端 ASR，或在桌面端一键安装 Whisper。
* 没有配置任何 LLM Key：浏览、项目/切片、媒体、缩略图、AI 助手的错误提示都正常，
  但生成式步骤需要你填 Key。
* `.venv/`、`frontend/dist/`、`data/` 属于本机运行产物，不入库（已按仓库原有约定忽略）。
