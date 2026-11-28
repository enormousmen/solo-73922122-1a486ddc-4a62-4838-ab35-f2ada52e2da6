# 双节点训练调度台（Flask + Docker Compose）

一个单文件调度核心 + Flask 页面的模拟系统：集群固定有 `node-1`、`node-2` 两台模拟训练节点，每台节点同一时刻最多执行一个任务。页面可提交双机单/单机单、把单机单标记为不可暂停、结束任务、按节点暂扣或放行回执、模拟保存失败，并实时查看节点归属、训练步数、保存点、回执围栏和调度事件。

双机单开工失败后，值班员还可在训练页挑选故障前的**拍末现场开启复盘**，在独立副本上手动推进拍、调整回执放行次序、模拟保存失败，复盘过程与线上调度完全隔离。

## 启动

### Docker Compose

```bash
docker compose up --build
```

打开 <http://localhost:5000>。

健康检查：

```bash
curl http://localhost:5000/healthz
```

### 本地 Python 运行

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python app.py
```

打开 <http://127.0.0.1:5000>。

也可用确定性 tick 做 HTTP 试跑（不启用后台计时器）：

```bash
SCHEDULER_BACKGROUND=0 SAVE_DELAY_TICKS=1 STEPS_PER_TICK=1 \
  PORT=5000 python app.py

# 另一个终端
python scripts/smoke_http.py
```

## 已实现的调度规则

1. **每台节点一单**：节点有 `idle / running / checkpointing / reserved / dual` 状态和当前租约任务。
2. **提交双机单和单机单**：单机单可勾选“不可暂停”；双机单始终需要两台节点。
3. **遮挡时回填**：队首双机单被不可暂停单机单挡住时，空闲节点会跳过队列后面的不可暂停单，优先接最早的可暂停单机单，避免再增加一个无法抢占的阻挡者。
4. **停止派发并准备双机**：当两台都空闲，或占用者全部是可暂停单机单时，队首双机单进入 `preparing`，不再派发新的单机单；空闲节点立即预留给双机单。
5. **凭回执收回节点**：对运行中的可暂停单机单发起“保存步数并停算”请求后，节点仍归原单所有；只有处理了 `checkpoint_ack`（含保存步数、`stopped=true`、epoch）后，节点才变为预留给双机单。
6. **齐机启动**：两台节点都成为同一双机单的 `reserved` 租约后，才在同一次调度决策中一起进入 `dual/running`。
7. **保存失败处理**：任一节点的保存失败回执被接收后，双机单标记为 `start_failed`；保存失败的模拟进程没有停算，会继续增加步数。
8. **保存点续跑**：已确认并暂停的单机单，在双机单启动失败、被结束或正常完成后，从 `checkpoint_step` 恢复。
9. **旧回执围栏**：每次派发、保存请求、强制结束、失败撤销和续跑都会增加节点 `active_epoch`。放行旧回执时会同时校验 `receipt.epoch == node.active_epoch`、任务归属和节点状态；不匹配则标记为 `stale`，不会释放或改动当前节点。
10. **按节点控制回执**：每个节点可“暂扣回执”；暂扣的回执进入该节点的待放行列表，可整节点放行并取消暂扣，也可单张放行。
11. **模拟保存失败**：每个节点有“模拟保存失败”开关；若当前已有保存请求，也会令本次保存失败，否则作用于下一次保存。
12. **结束任务**：
    - 排队单直接移出队列；
    - 运行中的单机单由用户显式结束并注销节点租约，旧回执随后会被 epoch 围栏拒绝；
    - 暂停单结束后不再续跑；
    - 准备中/运行中的双机单结束后，撤销未完成的保存请求，并让已暂停单机单从保存点续跑。
13. **可观测页面/API**：节点归属、当前步数、保存点、epoch、暂扣/失败标记、任务进度、队列、回执处理结果和事件日志均可见；页面在非填写状态下约每 4 秒自动刷新，填写表单时会暂停刷新。

## 故障复盘（拍末现场回放）

双机单开工失败后，值班员可在训练页“故障复盘”区挑一个故障前的拍末现场，开启复盘来试验不同的回执放行次序。

1. **现场保留**：每个已完成的 tick（拍）结束时，调度器完整快照一次现场；每轮只保留**最近 20 个**已完成拍的现场（环形覆盖，更早的拍点开提示已过期）。
2. **轮次标识**：每次“重置演示”都会开启一轮新调度并生成随机 `round_id`、轮次号 +1。旧页面带着旧轮 `round_id` 打开同号拍时，即使新轮已经有相同拍号，也会明确提示旧轮现场已过期（HTTP 410 + 过期提示页）。
3. **独立副本**：开启复盘会把现场深拷贝成一个独立的 `Scheduler` 实例（锁等运行时对象不参与拷贝，副本自带新锁）。复盘里的手动推进、暂扣/取消暂扣、整节点/单张放行回执、模拟保存失败，全部只作用于副本，**线上调度照常推进、状态完全不变**。
4. **复盘可做的操作**：手动推进任意拍数、暂扣或放行回执（整节点或单张）、开关“模拟保存失败”、查看副本的双机单状态、节点归属、步数、epoch、回执围栏结果和副本事件日志；并可随时“回到原拍重试”，丢弃副本改动、重新载入最初的现场。
5. **挂起保存按剩余拍数触发**：若现场里保存请求尚未到期，复盘推进时会按当时剩余的拍数正常到期并生成回执（可能被节点暂扣），不需要也没有额外的“补保存”按钮。
6. **暂扣回执仍可放行**：复盘副本保留现场时刻被暂扣的回执；即使线上后来已经处理了同一情形，复盘里仍可放行自己那份独立副本回执，观察另一种放行次序的结果。
7. **复盘生命周期**：复盘会话由独立的 `ReplayManager` 持有，**不随线上重置清空**。已开启的复盘可继续操作、可回到原拍重试——即使来源拍在线上已被 20 拍环形淘汰、或线上已经重置。未知/已不存在的复盘 ID 打开时返回 410 过期提示。
8. **复盘为纯手动推进**：副本不启动后台 tick 线程，只有值班员点击“推进拍”才前进；复盘页不自动刷新，避免误跳拍。

## 主要 HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/state` | 完整调度状态 JSON |
| `POST` | `/api/jobs` | 提交任务：`{"kind":"dual|single","pausable":true,"target_steps":0}` |
| `POST` | `/api/jobs/<id>/end` | 结束任务 |
| `POST` | `/api/nodes/<id>/hold` | `{"hold":true|false}` 暂扣/取消暂扣后续回执 |
| `POST` | `/api/nodes/<id>/release-receipts` | 放行该节点所有暂扣回执，可传 `{"unhold":true}` |
| `POST` | `/api/nodes/<id>/fail-save` | `{"enabled":true|false}` 设置/取消模拟保存失败 |
| `POST` | `/api/receipts/<id>/release` | 放行单张暂扣回执 |
| `POST` | `/api/tick` | 手动推进模拟 tick：`{"count":N}` |
| `POST` | `/api/reset` | 清空并重置演示状态（开启新一轮） |
| `POST` | `/api/replays` | 用拍末现场开启复盘：`{"round_id":"...","tick":N}`，现场过期返回 410 |
| `GET` | `/api/replays` | 列出所有已开启的复盘会话 |
| `GET` | `/api/replays/<id>` | 复盘会话元信息 + 副本完整状态 |
| `POST` | `/api/replays/<id>/restart` | 回到来源原拍，重建副本重试 |
| `POST` | `/api/replays/<id>/tick` | 在副本上手动推进拍：`{"count":N}` |
| `POST` | `/api/replays/<id>/nodes/<n>/hold` | 副本节点暂扣/取消暂扣回执 |
| `POST` | `/api/replays/<id>/nodes/<n>/release-receipts` | 放行副本节点全部暂扣回执 |
| `POST` | `/api/replays/<id>/nodes/<n>/fail-save` | 副本节点模拟/取消保存失败 |
| `POST` | `/api/replays/<id>/receipts/<r>/release` | 放行副本中的单张暂扣回执 |
| `GET` | `/replays/<id>` | 复盘页面（HTML，手动操作） |
| `GET` | `/healthz` | 健康检查 |

HTML 表单使用同名无 `/api` 路由，提交后重定向回原页面（复盘操作重定向回复盘页）。现场过期或复盘不存在时，API 返回 `410 {"ok":false,"expired":true,...}`，HTML 返回过期提示页。

## 代码结构

```text
app.py                     # Flask 路由、后台 tick 线程、复盘会话路由
scheduler_core.py          # 无线程框架依赖的调度状态机、拍末现场、复盘副本与 ReplayManager
templates/index.html       # 服务端渲染的训练页（含故障复盘入口）
templates/replay.html      # 复盘操作页（独立副本视图）
templates/replay_expired.html # 旧轮/淘汰现场的过期提示页
static/style.css           # 页面样式
scripts/smoke_http.py      # 真实 HTTP 链路冒烟试跑（原有调度规则）
scripts/smoke_replay_http.py # 复盘功能 HTTP 冒烟试跑
tests/test_scheduler.py    # 调度规则单元测试
tests/test_replay.py       # 拍末现场与复盘规则单元测试
Dockerfile
docker-compose.yml
```

## 交付前验证

已在本工作区执行：

```bash
python3 -m py_compile app.py scheduler_core.py scripts/smoke_http.py scripts/smoke_replay_http.py
python3 -m unittest discover -s tests -v
```

结果：**15 个测试全部通过**——原 8 个调度规则测试保持通过，新增 7 个复盘测试，覆盖：

- 每轮仅保留最近 20 个拍末现场、淘汰拍与旧轮入口抛 `ReplayExpired`；
- 复盘在深拷贝副本上运行，推进/放行回执不改变线上任何状态；
- 副本中暂扣回执即使线上后来已处理，仍可独立放行；
- 现场中尚未到期的保存按剩余拍数在复盘内自动到期生成回执；
- 线上重置后旧轮同号拍入口过期（410），但已开启的复盘仍可继续；
- 来源拍被淘汰且线上重置后，“回到原拍重试”仍能从会话内快照重建；
- 同一现场可对比“正常放行齐机启动”与“模拟 node-2 保存失败 → start_failed”两条路径。

另用临时安装的 Flask 3.1.3 启动真实 HTTP 服务（确定性 tick、无后台线程）运行两个冒烟脚本：

- `scripts/smoke_http.py`（`SAVE_DELAY_TICKS=1`）：输出 `SMOKE_HTTP_OK`，关键结果与既有基线一致（齐机启动、失败续跑、旧回执围栏）。
- `scripts/smoke_replay_http.py`（`SAVE_DELAY_TICKS=2`）：输出 `SMOKE_REPLAY_HTTP_OK`，关键实际输出为：

```text
[scene] tick 3 both saves pending, no receipts yet
[replay-open] RP-0004 第 7 轮 · 第 3 拍现场
[replay-tick] receipts materialized: [('applied', 'node-2'), ('held', 'node-1')]
[replay-release] dual now: running
[live-untouched] dual still preparing at tick 3
[replay-restart] back to source tick 3
[replay-fail-save] dual: start_failed | 节点 node-2 保存失败
[live-caught-up] live dual running after its own release
[replay-still-held] independent receipt released despite live processing
[expired-old-round] 410: 该复盘入口来自上一轮调度（线上已重置）...
[replay-survives-reset] RP-0004 still usable at tick 5
[expired-evicted] 410: 第 1 拍现场已过期：调度器只保留本轮最近 20 ...
[unknown-replay] 410
```

同时人工用 `curl` 核对了网页链路：`GET /` 与 `GET /replays/<id>` 返回 200、训练页含轮次标识与 3 个“开启复盘”入口、复盘页含“推进拍/回到原拍重试/暂扣回执/模拟保存失败”控件、所有复盘表单 POST 返回 302 并回到复盘页、旧轮/淘汰现场与未知复盘 ID 返回 410 过期提示页、`/static/style.css` 返回 200，并用 PyYAML 解析 `docker-compose.yml` 通过。

## 未完成 / 环境限制

- 当前交付环境没有 `docker` / `docker compose` 可执行程序和 Docker daemon（且沙箱内无法替换占用端口的旧进程），因此**未能在这里实际执行 `docker compose up --build`**；Dockerfile 无需改动（已包含新模板目录的 `COPY templates ./templates`），Compose 配置已通过 YAML 语法解析与健康检查核对，需在有 Docker 的环境再跑一次容器内验证。
- 节点是进程内确定性模拟，不是真实 GPU/NCCL/SSH 训练进程；“保存”和“停算”由 tick 推进。
- 状态（含现场与复盘会话）保存在内存中，容器重启会清空；没有登录鉴权、多用户协作锁，也没有复盘会话数量上限。
- 复盘页刻意不提供提交/结束任务等线上操作，只保留与“回执放行次序复盘”相关的控制；复盘副本自身不保留二级现场（不能对复盘再开复盘）。
