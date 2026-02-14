# 智能体平台服务健康接口 (Health API) 接入规范

## 1. 目标

为所有运行中的服务提供标准化的健康监测接口，使守护进程（Guardian）能够识别服务是“正常”、“假死”还是“繁忙”。

- **正常**：接口可访问，服务自检通过。
- **假死/不可用**：接口不可访问，或服务自检失败（例如内部崩溃、死锁）。
- **繁忙**：服务仍在工作，但处理任务较多；通过 `active_tasks` 告知 Guardian 与上层调度系统，用于避免误杀与负载治理。

---

## 2. 接口定义

- **路径**：`GET /health`
- **认证**：无需鉴权（仅限内网/安全组/网段访问）
- **响应格式**：JSON

### 2.1 状态码

- **200**：服务健康（Guardian 视为通过）
- **500 / 503**：服务不健康或不可用（Guardian 视为失败）

> 建议：即使返回 500/503，也尽量返回 JSON body，包含 `active_tasks`，让 Guardian 在“繁忙但短暂失败”场景下进行更合理的容忍判断。

---

## 3. 关键字段要求（必须）

响应 **必须** 包含以下字段：

- **`status`**：字符串，固定为 `"healthy"` 或 `"unhealthy"`。
- **`service`**：字符串，当前服务名称（如 `s3_watcher`）。
- **`active_tasks`**：整数，必填。当前服务正在处理的并发请求/任务数量。

### 3.1 推荐字段（可选）

- **`reason`**：字符串，不健康原因（用于排障）。
- **`vram_used_mb`**：整数，GPU 显存占用（MB）。
- **`timestamp`**：字符串，ISO8601 时间戳。

---

## 4. 语义约束与实现要点

### 4.1 `status` 的语义

- `status="healthy"`：表示服务当前可用，能够对外提供能力。
- `status="unhealthy"`：表示服务不可用或自检失败。

> 注意：Guardian 当前对 Health API 的判定非常严格：**只有 HTTP 200 且 `status=="healthy"` 才认为健康**。因此“繁忙”不应通过 `status` 表达，而应通过 `active_tasks` 表达。

### 4.2 `active_tasks` 的语义

- `active_tasks` = **正在处理中的 in-flight 请求/任务数**。
- 不等同于队列积压长度（queue depth）。
- 必须保证异常路径也会正确减计数（避免负数或永远不归零）。

---

## 5. 实现建议（代码参考）

核心建议：使用 Web 框架中间件（Middleware）在进入业务逻辑前 `+1`，处理完成后（无论成功/异常）`-1`，确保 `active_tasks` 准确。

### 5.1 FastAPI 示例（推荐）

建议将实现放到独立文件（例如 `health_api.py`），再在 `main.py` 启动时引入注册。

```python
import threading
import time
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

_lock = threading.Lock()
_active_tasks = 0


def get_active_tasks() -> int:
    with _lock:
        return int(_active_tasks)


def inc() -> None:
    global _active_tasks
    with _lock:
        _active_tasks += 1


def dec() -> None:
    global _active_tasks
    with _lock:
        _active_tasks -= 1
        if _active_tasks < 0:
            _active_tasks = 0


def register_health_api(app: FastAPI, *, service_name: str) -> None:
    @app.middleware("http")
    async def _track_active_tasks(request: Request, call_next):
        if request.url.path == "/health":
            return await call_next(request)

        inc()
        try:
            return await call_next(request)
        finally:
            dec()

    @app.get("/health")
    async def health():
        return JSONResponse(
            status_code=200,
            content={
                "status": "healthy",
                "service": service_name,
                "active_tasks": get_active_tasks(),
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
```

### 5.2 Flask 示例（WSGI）

```python
import threading
import time
from flask import Flask, jsonify, request

app = Flask(__name__)
_lock = threading.Lock()
_active_tasks = 0


def _inc():
    global _active_tasks
    with _lock:
        _active_tasks += 1


def _dec():
    global _active_tasks
    with _lock:
        _active_tasks -= 1
        if _active_tasks < 0:
            _active_tasks = 0


@app.before_request
def before():
    if request.path == "/health":
        return
    _inc()


@app.after_request
def after(resp):
    if request.path == "/health":
        return resp
    _dec()
    return resp


@app.get("/health")
def health():
    return jsonify(
        status="healthy",
        service="your_service",
        active_tasks=int(_active_tasks),
        timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    ), 200
```

### 5.3 Express 示例（Node.js）

```js
let activeTasks = 0;

app.use((req, res, next) => {
  if (req.path === '/health') return next();

  activeTasks += 1;
  res.on('finish', () => {
    activeTasks -= 1;
    if (activeTasks < 0) activeTasks = 0;
  });
  next();
});

app.get('/health', (req, res) => {
  res.status(200).json({
    status: 'healthy',
    service: 'your_service',
    active_tasks: activeTasks,
  });
});
```

---

## 6. 部署位置（工程组织建议）

- 建议在各服务的 `main.py` / 启动类中完成注册（FastAPI/Flask/Express 的 app 初始化完成后）。
- 建议将 Health API 的实现放在独立文件中（例如 `health_api.py` / `health.py` / `health.ts`），并提供一个 `register_health_api(app, service_name=...)` 的注册函数，避免把计数器逻辑散落在业务代码中。

---

## 7. 返回示例

### 7.1 正常（HTTP 200）

```json
{
  "status": "healthy",
  "service": "s3_watcher",
  "active_tasks": 3
}
```

### 7.2 异常（HTTP 503/500）

```json
{
  "status": "unhealthy",
  "service": "s3_watcher",
  "active_tasks": 7,
  "reason": "dependency_timeout"
}
```
