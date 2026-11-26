# 展馆多屏控台

多屏展馆的"下一幕准备 / 正式切场"后台。Python + FastAPI + 标准库 SQLite，
不做任何视频渲染：素材是编号，屏幕代理只模拟预载与本地上屏。

## 关键概念

| 概念 | 含义 |
| --- | --- |
| 屏位 screen | 一块物理屏，绑定一个注册代理 |
| 绑定 binding | 屏位当前由哪个代理负责；每次换绑 `binding_gen` +1（换走再换回也算新绑定） |
| 草稿 draft | 正在准备的下一幕，同一时刻最多一个 |
| 素材选择 selection | 草稿里每个屏位选哪个素材；每次真正改变 `selection_version` +1 |
| 预载回执 prep ack | 代理证明"已把某版本素材准备好"，**不改变任何正式画面** |
| 切场 cutover | 一次事务把草稿的选择发布为全场正式配置 |
| 实际回执 applied ack | 代理证明"已把某正式版本真正显示出来"，唯一能证实现场状态的依据 |

## 必须维持的不变量

1. **预载不改变正式画面。** 切场以外没有任何写 `live_config` 的路径。
2. **准备粒度是"本绑定 + 本选择"**：预载回执绑定
   `(show, screen, agent, binding_gen, selection_version)`。
   - 另一个屏位改素材，本屏位准备仍有效；
   - 同一屏位甲→乙→甲，`selection_version` 已递增，旧回执作废；
   - 换绑（含换回原代理），`binding_gen` 已递增，旧回执作废。
3. **切场门槛**：当前每个屏位的**当前代理**都准备好本幕的**当前选择**才允许切场。
4. **切场是全场一次发布**：`live_config` 与 cutover 记录在同一事务内更新。
5. **已发布 ≠ 已证实**：切场后所有屏位的 `applied` 状态从零开始；只有
   携带本次 `config_version` 且绑定代次匹配的实际回执才算现场到位。
   上一次切场的回执按 `config_version` 拒绝；预载回执永远不当作实际回执。
6. **换绑继承正式画面**：新代理查询只得到最新已发布配置（`live_config`），
   看不到草稿或中间被取代的场景。旧代理的迟到回执只进 `stale_ack` 取证表，
   绝不把新代理标为到位。
7. **切场后立即可准备下一幕**，不等待上一幕的 applied 回执。
8. **展控查询明确分区**：`/api/admin/state` 的 `published_config` 是系统决定
   全场应显示什么；`verified_state` 是已证实的现场状态。断网屏会一直停在
   "未证实"，系统不承诺断网机器同时换画面。

## 接口

展控（演示仅绑 127.0.0.1）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/admin/agents` | 注册代理，返回一次性令牌 |
| POST | `/api/admin/screens` | 注册屏位并绑定代理 |
| POST | `/api/admin/screens/{id}/rebind` | 换绑（`binding_gen` 递增） |
| POST | `/api/admin/shows` | 新建下一幕草稿 |
| PATCH | `/api/admin/shows/{id}/screens/{sid}` | 改单个屏位素材 |
| GET | `/api/admin/shows/{id}` | 草稿准备看板：每屏 prepared / reason |
| POST | `/api/admin/cutovers` | 正式切场 |
| GET | `/api/admin/cutovers/latest` | 最近切场：`pending_applied` 等 |
| GET | `/api/admin/state` | 发布配置 / 现场证实的分离总览 |
| GET | `/api/admin/stale-acks` | 被拒迟到回执取证 |

代理（`Authorization: Bearer <token>`）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/agent/mission?show_id=` | 正式应显示 + （可选）该草稿应预载 |
| GET | `/api/agent/display` | 重连：仅最新正式配置 |
| POST | `/api/agent/prep-acks` | 预载回执 |
| POST | `/api/agent/applied-acks` | 实际显示回执 |

## 运行

依赖（本环境已装好）：`fastapi uvicorn httpx pytest`。

```bash
python3 -m demo.scenario     # 本地可复跑演示
python3 -m pytest tests -q   # 14 条规则测试
HALL_DB=/tmp/hall.db HALL_PORT=8000 python3 -m hall.server
```

`demo/scenario.py` 会起真实 uvicorn + 临时 SQLite，覆盖：

1. 注册 3 代理 / 3 屏位，首幕 A 预载、切场、实际回执，形成"正在展演"；
2. 新建下一幕 B，1 号屏离线不预载；切场被拒并指出未就绪屏；
3. 准备期间 2 号屏甲→乙→甲，旧预载作废、3 号屏不受影响；
4. 3 号屏换绑新代理：旧代理迟到回执被拒，新代理只拿到最新正式画面 A-3；
5. 1 号屏上线预载后切场成功，`pending_applied` 为全部三屏；
6. 1 号屏重连只同步最新正式场景；旧代理迟到"实际回执"被拒且不把新代理
   标为到位；重放上一场 `config_version` 的回执被拒；
7. 各代理确认后 `pending_applied` 清空；`stale_ack` 列出全部取证记录。

## 结构

```
hall/db.py       表结构、事务（BEGIN IMMEDIATE + 锁），WAL
hall/service.py  全部业务规则
hall/api.py      FastAPI 路由、鉴权、错误码
hall/agent.py    本地屏幕代理（预载/上屏/离线/重连）
demo/scenario.py 可复跑演示
tests/test_hall.py 规则测试
```

`hall/api.py` 特意**不启用** `from __future__ import annotations`：依赖注入的
注解需要在本模块全局命名空间里解析。

## 已知取舍

- 素材 payload 是按编号生成的稳定模拟元数据（`local://assets/<id>`），没有真实
  文件传输；真实系统里预载应是下载/校验本地文件。
- 单进程单连接 + 可重入锁，适合单场馆控台；多进程部署需换成每请求连接或
  独立写队列，`stale_ack` 的独立事务已经按此设计。
- 展控接口未做工作人员认证（演示绑 127.0.0.1）；代理认证是真实的令牌 + 哈希。
