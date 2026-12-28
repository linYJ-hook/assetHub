# AssetHub

企业内部素材库，支持共享盘增量入库、图片和视频打标、结构化筛选、以图搜图、视频关键帧检索和原件路径交付。

| 目录 | 功能 |
| --- | --- |
| [src/assethub_backend](src/assethub_backend) | FastAPI、检索、入库、模型分析与 Celery 任务 |
| [web](web) | 由 FastAPI 交付的页面和静态资源 |
| [cli](cli) | Python CLI、Windows 客户端与安装器源码 |
| [skills](skills) | Codex 和 WorkBuddy 的 Skill、操作说明及安装脚本 |

## 增量入库进度

- 手动入库默认快速增量，扫描选定目录的直接子目录，并按持久化待办续扫。旧批次内部发生变更时使用逐文件核对。详情见 [批次目录增量发现](docs/BATCH-IMPORT.md#批次目录增量发现)。

## 开发与测试

使用 Python 3.12 和 uv。Windows 使用根目录的 windows.ps1。API 服务处理网页和检索，AI 服务处理预检、向量及 Celery 后台任务。主 API 在进程内调用原 AI 网关的业务，Celery worker 和 Beat 仍独立运行，共用根目录 .venv。pyproject.toml 和 uv.lock 统一管理依赖，批量入库继续共用 API 的入库逻辑。

后端代码统一位于 src/assethub_backend，按业务职责分包。分层与前端约定见 [项目架构](docs/architecture.md)。单元测试位于 tests/api 和 tests/ai，Linux systemd 模板位于 deploy/linux。当前 Windows 数据库为 MySQL Community Server 8.0.27。任务迁移、验证和恢复见 [状态库迁移](deploy/mysql-task-state.md)。

```bash
uv sync --frozen --python 3.12
uv run --frozen python -m unittest discover -s tests/api
uv run --frozen python -m unittest discover -s tests/ai
uv run --frozen python -m unittest discover -s cli
```

## Windows 本机配置

首次运行可复制 `.env.example` 为根目录 `.env`，执行 `.\windows.ps1 start`。启动脚本只读取列出的变量，已设置的进程环境变量优先。网页保存的模型设置优先于启动默认值。建议通过系统设置保存密钥。修改后在任务空闲时重启服务。

`AH_HEIC_CACHE_MIB` 为单次 HEIC 解码的像素缓存上限，默认 512 MiB。其他格式为 256 MiB。`AH_REDIS_PORT` 须与本机 AssetHub Redis 实例一致，默认 16379。

新视频默认启用 PySceneDetect 场景检测，最多选择 8 帧。检测失败时回退到 FFmpeg 抽帧。设置 `AH_SCENE_DETECT=0` 可恢复原采样方式，已有视频重建索引时沿用记录的采样版本和时间点。

## 部署约定

本仓库只包含源码和服务模板。运行数据、模型缓存、共享盘凭据、Windows 二进制文件及主机私有配置均未纳入版本控制。服务单元采用现有主机的路径，部署到其他主机时需相应调整。

- Linux 服务单元是历史部署模板，保留原主机路径和依赖约定。本次验证环境为 Windows。Linux 部署前需核实装机数据库服务名称、Python 环境和实际路径。
- 素材库表定义见 [schema.sql](src/assethub_backend/maintenance/schema.sql)。连接配置由 Windows 服务从本机 AssetHub 数据目录读取，Linux 模板使用 `/etc/assethub-native.json`。共享来源与挂载点根据部署主机配置。
- 主 API 和 worker 从服务账户配置读取百炼凭据。Qdrant 使用名为 visual 的向量。Windows 启动时读取 .env 中的 AH_VECTOR_DIM，1024 对应 assethub_native_v1，2560 对应 assethub_native_2560。切换前需在对应集合重建并校验全部在线向量，切换后重启 API 和 Worker。切换配置不会自动迁移历史数据。
- 网页默认监听 127.0.0.1 的 8282 端口，API 使用 8788。后台队列状态在 `/api/v1/health/workers`。入口路径为 `/library`、`/imports`、`/connect` 和 `/health`。本机访问素材库即可管理素材，无需登录。
- 在 Windows 项目根目录运行 [构建脚本](cli/windows/build.ps1) 生成 CLI、Codex 和 WorkBuddy 安装器。文件输出到 cli/windows，由开发者接入页提供下载。

参阅 [批量入库说明](docs/BATCH-IMPORT.md)、[CLI 文档](cli/README.md) 和 [Skill 文档](skills/README.md)。
