# 共享构建缓存(CI 前端资源包)

Flask + SQLite 的共享构建缓存:工作器按缓存键领回执、凭回执交 ZIP 包,
服务端计算 SHA-256;同轮出现不同摘要即隔离该键,维护者可开一轮复验,
两台不同工作器交出相同摘要后才恢复下载。登记摘要只作声明:查询、下载与复验
计票均对包体重算实际 SHA-256,损坏副本不会被供出或计票,全部损坏时隔离并在网页说明原因。

## 启动

```bash
docker compose up --build        # 监听 8000 端口,数据存 named volume
# 本地直跑:pip install -r app/requirements.txt && python3 app/app.py
```

环境变量:`MAINTAINER_TOKEN`(复验接口令牌,默认 `dev-token`)、
`DB_PATH`(默认 `/data/cache.db`)、`PORT`(默认 `8000`)。

## 实现

**数据模型(SQLite,WAL)**
- `keys`:cache_key、轮次 round、状态(`empty`/`available`/`quarantined`/`reverifying`)、已确认摘要、
  `quarantine_reason`(`conflict` 同轮摘要冲突 / `all_copies_corrupt` 现存副本实际哈希全部不符 / NULL)。
- `receipts`:一次性回执 token,绑定 (cache_key, worker_id, round);上传时校验未消费且轮次匹配。
- `bundles`:资源包 BLOB + **登记**摘要 + 工作器 + 轮次 + `verified` 标记(实际 SHA-256 复验相符才置 1)。
  登记摘要只是声明,服务/计票前一律以对当前字节重算的实际 SHA-256 为准。
- 旧 SQLite 卷(无 `verified`/`quarantine_reason` 两列)启动时自动 `ALTER TABLE` 就地迁移,幂等且不丢数据。

**损坏包防护(恢复旧卷后的核心修复)**
- 按键查询 `GET /api/keys/<key>`、列表 `GET /api/keys`、下载 `GET /download/<key>` 都会惰性触发完整性核对:
  只在同轮、登记摘要与确认值相同的副本里找**实际 SHA-256 相符**的副本;有一份完好就继续供包
  (下载自动跳过坏行、换到好行),一份完好的都没有就转为 `quarantined` 并写明
  `quarantine_reason=all_copies_corrupt` 与中文说明,网页表格首屏即展示原因。
- 复验计票只统计本轮实际哈希与登记值相符的包,且同一摘要必须来自 **2 台不同工作器**才恢复;
  损坏副本永远不产生有效票。
- 所有核对只看该键**当前轮**的行(查询带 `round=?`),旧轮的校验/损坏结果不可能更改新轮状态。
- 重哈希在读连接、写事务之外完成,写锁只在打标记/翻转状态的短事务内持有,核对一个键不阻塞其他键
  领回执、交包;写事务内对核对期间新插入的同轮行复检并补哈希,新包不会被漏判。
- 全损隔离后若又收到确认摘要的完好同轮包,自动恢复 `available`;冲突隔离仍须维护者开复验。

**状态机(每个缓存键)**
- 第 1 轮(常规):首包确认摘要即可下载;同轮再收到不同摘要 → `quarantined`(原因 `conflict`),
  下载与查询命中立即停止。
- 复验轮(≥2):维护者 `POST /api/keys/<key>/reverify`(需令牌)开新轮,旧回执因轮次不匹配全部失效;
  同一摘要集齐 **2 台不同工作器**的完好包才恢复 `available`;
  恢复后同轮再遇不同摘要会再次隔离,可再开一轮复验。
- 上传全程在 `BEGIN IMMEDIATE` 事务内完成,回执校验、落包、状态迁移原子提交;锁外只读预检与预哈希
  缩短写锁占用,锁内对预检后变化全部复检。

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

- `python3 scripts/selftest.py`(仅用标准库,自动起临时服务)—— **44 项检查全部通过**,覆盖原有
  状态机:首包可下载、同轮冲突隔离、令牌鉴权、旧回执失效、`wait` 限时等待与唤醒、复验双工作器恢复、
  回执一次性等。
- `python3 scripts/corruption_selftest.py` —— **74 项损坏恢复检查全部通过**。测试停服后用独立 SQLite
  连接就地翻转 BLOB 字节(保持包体大小、登记摘要不变、`verified` 清零),再重启同一数据库,模拟恢复
  旧卷后的 ZIP 损坏。覆盖本次要求的全部场景:
  - **换用好包**:同摘要多副本中最新行损坏时,查询仍命中、下载自动换到完好副本,坏行不打验证标记;
  - **全部损坏**:所有副本实际哈希不符 → 查询/列表/下载一致转为 `all_copies_corrupt` 隔离,
    JSON 与网页首屏均带中文原因;随后完好同摘要包入库即自动恢复;
  - **复验计票**:损坏副本不计票,仅 1 台有效提交不恢复、同工作器重复不计数,两台不同工作器完好包才恢复;
    冲突隔离(`conflict`)与全损隔离(`all_copies_corrupt`)原因可区分;
  - **核对期间交包**:128 MiB 大 BLOB 的核对与同轮上传并发,最终新包不丢、键仍可下载;
    另含进程内白盒用事件确定性覆盖"读阶段扫描期间新行插入 → 锁内复检捞回"分支;
  - **不阻塞其他键**:大键核对期间,其他键照常领回执、交包并变为 available;
  - **轮次隔离**:第 3 轮恢复后再损坏第 2 轮的包,第 3 轮状态与下载不受影响;
  - **旧卷迁移**:按旧 schema 手工建库写数据,新版启动自动加列、幂等可重复,旧完好包迁移后仍可下载。
- 冒烟:`GET /` 页面(含隔离说明列)服务端首屏渲染正常;Jinja 自动转义经 XSS 载荷验证;
  `docker-compose.yml` 内容与挂载点(`cache-data:/data`)静态校验通过,沿用原 named volume。

## 待补项

- 本环境无 Docker 守护进程,`docker compose up --build` 未实机跑过;Dockerfile/compose 仅做静态检查,
  迁移逻辑已用同版本 SQLite 本地建库验证,建议交付后在有 Docker 的机器上对**原 named volume**
  实跑一次构建、迁移与持久化。
- 生产化:换 gunicorn、回执/上传加认证与限流、维护者令牌改密管;包体可改存对象存储(SQLite 仅存元数据)。
- 大 BLOB 的完整性核对为按需全量重哈希(有 `verified` 标记后同副本不再重复计算);若要求启动即全量巡检,
  可加后台扫描任务。等待唤醒仍为 0.2s 轮询,可换条件变量/通知。
- 无包体大小分片、断点续传与保留策略(旧轮次包体清理);全损隔离目前不主动告警,仅页面/API 可见。
