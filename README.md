# 共享构建缓存(CI 前端资源包)

Flask + SQLite 的共享构建缓存:工作器按缓存键领回执、凭回执交 ZIP 包,
服务端计算 SHA-256;同轮出现不同摘要即隔离该键,维护者可开一轮复验,
两台不同工作器交出相同摘要后才恢复下载。

## 启动

```bash
docker compose up --build        # 监听 8000 端口,数据存 named volume
# 本地直跑:pip install -r app/requirements.txt && python3 app/app.py
```

环境变量:`MAINTAINER_TOKEN`(复验接口令牌,默认 `dev-token`)、
`DB_PATH`(默认 `/data/cache.db`)、`PORT`(默认 `8000`)。

## 实现

**数据模型(SQLite,WAL)**
- `keys`:cache_key、轮次 round、状态(`empty`/`available`/`quarantined`/`reverifying`)、已确认摘要。
- `receipts`:一次性回执 token,绑定 (cache_key, worker_id, round);上传时校验未消费且轮次匹配。
- `bundles`:资源包 BLOB + 摘要 + 工作器 + 轮次。

**状态机(每个缓存键)**
- 第 1 轮(常规):首包确认摘要即可下载;同轮再收到不同摘要 → `quarantined`,下载与查询命中立即停止。
- 复验轮(≥2):维护者 `POST /api/keys/<key>/reverify`(需令牌)开新轮,旧回执因轮次不匹配全部失效;
  同一摘要集齐 **2 台不同工作器**(`COUNT(DISTINCT worker_id)`)才恢复 `available`;
  恢复后同轮再遇不同摘要会再次隔离,可再开一轮复验。
- 上传全程在 `BEGIN IMMEDIATE` 事务内完成,回执校验、落包、状态迁移原子提交。

**接口**
| 方法/路径 | 说明 |
|---|---|
| `POST /api/receipts` | `{cache_key, worker_id}` → 回执 token 与所属轮次 |
| `POST /api/upload` | multipart:`receipt` + `bundle`(ZIP)→ 服务端算 SHA-256 |
| `GET /api/keys/<key>` | 查询;`?wait=N`(≤30s)在复验期间限时等待,否则立即返回未命中 |
| `GET /api/keys` | 全部键状态 + 最近上传(供页面轮询) |
| `GET /download/<key>` | 仅 `available` 可下,否则 409 + 未命中原因 |
| `POST /api/keys/<key>/reverify` | 维护者开复验(头 `X-Maintainer-Token` 或表单 `token`) |

**网页** `GET /`:状态表(3s 自动刷新,含状态、轮次、摘要、未命中原因、下载链接),
以及领回执、交包、查询(可设等待秒数)、开复验四个表单。

未命中原因:`no_artifact`(从未有包)、`quarantined`(同轮摘要冲突)、`reverifying`(复验进行中)。

## 实测

`python3 scripts/selftest.py`(仅用标准库,自动起临时服务)—— **44 项检查全部通过**,覆盖:
- 新键首包即可下载,内容 SHA-256 一致;
- 同轮不同摘要 → 隔离,下载 409,查询返回 `quarantined`;
- 错误令牌开复验被拒(403);复验后旧回执交包被拒(409 stale);
- 复验期间查询立即返回 `reverifying`;`wait=2` 约 2s 后仍返回未命中;
- 复验首包不恢复、同一工作器重复摘要不计数;第二台工作器相同摘要 → 恢复;
- 恢复瞬间 `wait=10` 的挂起查询被及时唤醒并返回命中;
- 恢复后同轮再现不同摘要 → 再次隔离,第二轮复验以新摘要恢复;
- 回执一次性(重复使用 409)、未知键 `no_artifact`。
- 另冒烟验证:`GET /` 页面渲染正常,`docker-compose.yml` YAML 语法校验通过。

## 待补项

- 本环境无 Docker,`docker compose up` 未实机跑过;Dockerfile/compose 仅做静态检查,建议交付后在有 Docker 的机器上验证一次构建与卷持久化。
- 生产化:换 gunicorn、回执/上传加认证与限流、维护者令牌改密管;包体可改存对象存储(SQLite 仅存元数据)。
- 复验轮内不同摘要并存时目前静默等待多数一致,没有冲突告警与界面明细;等待唤醒为 0.2s 轮询,可换条件变量/通知。
- 无包体大小分片、断点续传与保留策略(旧轮次包体清理)。
