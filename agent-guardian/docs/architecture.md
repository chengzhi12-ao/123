## Guardian 架构设计

## 1. 范围目标

## 该架构用于监控并对以下服务进行自愈:

- `s3_watcher`
- `text_extraction`

目标:

- **稳定性**: 快速检测不健康或挂起的状态并安全重启.
- **可观测性**: 在重启前收集故障现场证据，以便进行原因分析.
- **子进程可视化**: 报告每个子进程的 CPU / 内存 / 显存使用情况，以精确定位资源热点.


## 2. 组件与职责

### 2.1 Guardian 

- **入口**: `src/main.py`
  - 从 `AG_CONFIG_DIR`加载 YAML 配置文件
  - 仅加载 `s3_watcher` 和 `text_extraction` (可通过 `AG_SERVICE_ALLOWLIST`)
- **调度器**: `src/core/scheduler.py`
  - 执行周期性任务 (tick)
- **监控引擎**: `src/core/engine.py`
  - 解析服务 PID (通过端口或 `cmd_keyword`)
  - 执行各项检查:
    - 主机 CPU / 内存
    - 磁盘剩余空间
    - GPU 显存使用量
    - HTTP 健康检查 (Sidecar `/health`)
    - **进程树资源快照** (主进程 + 子 PID)
  - 强制执行冷却时间，防止一直重启
- **进程控制**: `src/core/process_ctrl.py`
  - 在重启前捕获证据
  - 终止进程树
  - 等待端口释放 (如果有)
  - 使用配置的启动命令启动服务

### 2.2 健康检查 Sidecar (`/health`)

**目的**: 因为不是http服务，所以需要一个稳定的健康检查接口.

- 实现: `src/sidecars/doc_svc_health.py`
- 进程匹配:
  - `DOCSVC_CMD_KEYWORDS` (逗号分隔)
- 行为:
  - 通过 `psutil.process_iter` 找到 PID
  - 计算 IO 字节 + CPU百分比， 并在时间窗口内检测阻塞
  - 返回 JSON 格式的健康响应

环境变量:

- `DOCSVC_CMD_KEYWORDS` (默认值: `document_service`, 但在容器内默认是 `s3_watcher` / `text_extraction`)
- `DOCSVC_IO_WINDOW_SECONDS` (默认值: `600`)
- `DOCSVC_SERVICE_NAME` (默认值: `document_service`, 但在容器内默认是 `s3_watcher` / `text_extraction`)

### 2.3 被监控的服务

- `s3_watcher` 和 `text_extraction` 
- 服务可能会生成多个子进程
- Guardian 监控内容:
  - 通过 Sidecar 健康接口监控存活状态
  - 通过进程树采样监控资源使用情况

## 3. 数据流

### 3.1 正常循环

- Guardian 周期任务 (每 `check_interval_seconds`):
  - 解析 PID
  - 评估阈值和健康状况
  - 记录当前状态

### 3.2 健康 API 流程

- Guardian 调用 sidecar:
  - `GET http://127.0.0.1:18080/health`
- Sidecar:
  - 定位 PID
  - 检测 IO/CPU 阻塞
  - 返回 JSON 格式的状态

### 3.3 取证流程 (重启时)

当触发重启时，Guardian 会将证据捕获到 `AG_EVIDENCE_DIR`:

- `*.proc.txt`: 进程基础信息（命令行、工作目录、状态、内存）
- `*.proc_tree.json`: 每个子 PID 的快照（CPU%、RSS、GPU 显存）
- `*.log_tail.txt`: 最后几行日志
- `*.pyspy.txt`: 堆栈转储（如果存在 py-spy）

## 4. 稳定性

### 4.1 重启策略

- 获取服务级锁（避免并发重启）
- 捕获证据
- 终止进程树
- 可选的端口释放等待（如果使用了端口匹配）
- 启动服务
- 应用冷却窗口以防止重启循环


### 4.2 子进程资源监控

- 周期性日志:
  - 默认每 60 秒记录一次 `proc_tree_usage` 
  - 汇总排名靠前的子进程（PID、CPU%、RSS、GPU 显存）
- 重启时:
  - 完整的进程树快照写入证据文件


## 5. 部署

每个主机为每个受监控的服务运行一个容器

- `SERVICE_PROFILE=s3`
  - 启动 `s3_watcher` + sidecar + Guardian
- `SERVICE_PROFILE=text`
  - 启动 `text_extraction` + sidecar + Guardian

容器入口点会在`/tmp/config_runtime`下生成运行时配置，以便:

- 服务的首次启动以及 Guardian 触发的重启

都使用相同的  `start_command`.
