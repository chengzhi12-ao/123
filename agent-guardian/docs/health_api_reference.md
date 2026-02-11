# Health API 接入参考方案

## 1. 接口规范

所有被 Guardian 监控的服务**必须**提供 `GET /health` 接口。

### 请求

```
GET /health HTTP/1.1
Host: <service_host>:<service_port>
```

### 成功响应 (HTTP 200)

```json
{
  "status": "healthy",
  "service": "deepsearch",
  "active_tasks": 3,
  "vram_used_mb": 4096
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `status` | string | ✅ | 固定值 `"healthy"` 表示正常，其他值（如 `"unhealthy"`）Guardian 视为异常 |
| `service` | string | ✅ | 服务名，与 config YAML 中的 `service_name` 一致 |
| `active_tasks` | int | ✅ | 当前正在处理的长耗时任务数（Frank 要求）。无任务时返回 `0` |
| `vram_used_mb` | int | 推荐 | 当前 GPU 显存占用（MB），无 GPU 服务可省略 |

### 异常响应 (HTTP 500)

当服务内部出错时仍应尽量返回 JSON（便于 Guardian 提取 `active_tasks` 做智能容忍判断）：

```json
{
  "status": "unhealthy",
  "service": "deepsearch",
  "active_tasks": 5,
  "vram_used_mb": 8192
}
```

> **关键**：即使返回 500，也请带上 `active_tasks`。Guardian 会根据此值决定是立即重启还是延长容忍窗口。

---

## 2. 智能判定逻辑（Guardian 侧）

Guardian 收到 500 或超时时的处理流程：

1. 从失败响应 body 中提取 `active_tasks`（如果 body 不可解析，使用上一次成功时的缓存值）
2. 如果 `active_tasks > 0`：
   - 计算容忍次数 = `1 + active_tasks × busy_tolerance_per_task`（默认 0.5）
   - 上限 = `busy_tolerance_max`（默认 6 次）
   - 仅当连续失败次数 ≥ 容忍次数时才触发重启
3. 如果 `active_tasks == 0` 或无法获取：立即重启

**示例**：`active_tasks=6` 时，容忍次数 = `1 + 6×0.5 = 4`，即连续失败 4 次后才重启。

---

## 3. 五个服务接入示例

### 3.1 lightrag (FastAPI)

```python
from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI()
_active = 0  # 全局计数器，由业务逻辑 inc/dec

@app.get("/health")
def health():
    return JSONResponse(status_code=200, content={
        "status": "healthy",
        "service": "lightrag",
        "active_tasks": _active,
    })
```

### 3.2 deepsearch (Flask)

```python
from flask import Flask, jsonify

app = Flask(__name__)
_active = 0

@app.route("/health")
def health():
    return jsonify(status="healthy", service="deepsearch", active_tasks=_active, vram_used_mb=get_vram())
```

### 3.3 text_extraction (Express.js)

```javascript
app.get('/health', (req, res) => {
  res.json({
    status: 'healthy',
    service: 'text_extraction',
    active_tasks: activeTaskCounter,
  });
});
```

### 3.4 document_service (非 HTTP 服务)

该服务无法直接提供 HTTP API，需使用 **Sidecar 模式**：

- Guardian 项目已提供 `src/sidecars/doc_svc_health.py`
- Sidecar 通过 `psutil` 监测 document_service 主进程的 IO 读写频率
- 对外暴露标准 `/health` 接口供 Guardian 调用

启动方式：
```bash
DOCSVC_CMD_KEYWORDS=document_service \
DOCSVC_IO_WINDOW_SECONDS=600 \
uvicorn src.sidecars.doc_svc_health:app --port 9100
```

### 3.5 aap_util

```python
@app.get("/health")
def health():
    return {"status": "healthy", "service": "aap_util", "active_tasks": len(running_jobs)}
```

---

## 4. active_tasks 计数建议

### 推荐实现模式（上下文管理器）

```python
import threading

_lock = threading.Lock()
_active_tasks = 0

class TaskTracker:
    def __enter__(self):
        global _active_tasks
        with _lock:
            _active_tasks += 1
        return self

    def __exit__(self, *args):
        global _active_tasks
        with _lock:
            _active_tasks -= 1

# 业务代码中使用
async def handle_request(req):
    with TaskTracker():
        # ... 处理长耗时任务 ...
        pass
```

### 语义定义

- `active_tasks` = **正在处理中的请求/任务数**（in-flight）
- 不是队列积压长度（那更适合用 `queue_depth` 指标，后续可扩展）
- 计数应在请求开始时 +1，结束（含异常）时 -1

---

## 5. Guardian 对 Health API 的使用方式

| 场景 | Guardian 行为 |
|------|-------------|
| HTTP 200 + `status=healthy` | ✅ 正常，提取 `active_tasks` 用于过载预警 |
| HTTP 200 + `status≠healthy` | ❌ 异常，触发重启流程 |
| HTTP 500 | ❌ 异常，先读 `active_tasks` 做容忍判断 |
| 超时 | ❌ 异常，用上次缓存的 `active_tasks` 做容忍判断 |
| 连接拒绝 | ❌ 进程可能已死，立即重启 |

---

## 6. CloudWatch 上报

Guardian 会将以下指标推送到 CloudWatch（供 Liam 的 ASG 和 Frank 的调度使用）：

- **`ServerBadStatus`** (0/1)：每 60s 上报，有重启或严重异常时为 1
- **`ActiveTasks`** (per service)：每 60s 上报每个服务的 active_tasks 值
- **`HighLoad`** (0/1, per service)：当 active_tasks ≥ active_tasks_max 时每 10s 上报

维度：`InstanceId` + `ServiceName`
