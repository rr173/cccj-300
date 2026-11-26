# 展馆多屏控台

多屏展馆的"下一幕准备 / 正式切场"后台，以及配套的**团体售票**后台。
Python + FastAPI + 标准库 SQLite，不做任何视频渲染：素材是编号，屏幕代理只模拟
预载与本地上屏；支付不经平台，只以"确认付款"触发出票。

## 关键概念

### 展控

| 概念 | 含义 |
| --- | --- |
| 屏位 screen | 一块物理屏，绑定一个注册代理 |
| 绑定 binding | 屏位当前由哪个代理负责；每次换绑 `binding_gen` +1（换走再换回也算新绑定） |
| 草稿 draft | 正在准备的下一幕，同一时刻最多一个 |
| 素材选择 selection | 草稿里每个屏位选哪个素材；每次真正改变 `selection_version` +1 |
| 预载回执 prep ack | 代理证明"已把某版本素材准备好"，**不改变任何正式画面** |
| 切场 cutover | 一次事务把草稿的选择发布为全场正式配置 |
| 实际回执 applied ack | 代理证明"已把某正式版本真正显示出来"，唯一能证实现场状态的依据 |

### 售票

| 概念 | 含义 |
| --- | --- |
| 售票场次 ticket session | 一幕展演对应唯一售票场次；各自拥有固定座位布局 |
| 座位 seat | 按 `(区域 zone, 排段 row_section, 段内顺序 ordinal)` 标识；过道两侧是不同排段 |
| 保留 hold | 只承诺"能安排"，不承诺座号；有到期时刻，到期未出票即失效、不再占座 |
| 封座 block | 工作人员因设施问题持久封闭若干座位；不影响已出票座位，且必须留足有效保留的兑现空间 |
| 订单 order | 确认付款时由保留出票，带确切座号；座号一经出票不可挪动 |
| 验票 check-in | 只对已出票且未取消订单，每单最多整组入场一次 |
| 改签申请 exchange request | 一张已出票团体票（一个订单/一团）对另一场次的待处理愿望；不占新座，每票最多一份 pending |
| 批量结算 settlement | 指定两个场次和至多 12 份其间申请，在一个事务内选最大可行子集并完成换票；请求号幂等 |

## 必须维持的不变量

### 展控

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

### 售票

9. **逐幕唯一场次**：一幕展演只能绑定一个售票场次；场次各自管理座位。
10. **固定布局与小场次上限**：座位按区域、排段、段内顺序标明，含无障碍标记。
    本地每场 ≤ 60 座、每团 ≤ 8 人。
11. **保留 = 可同时安排**：接受新团当且仅当新团与所有有效保留能同时安排。
    每个团须在**同一可接受区域、同一排段**内 `ordinal` **连续**落座；需要无障碍
    时该段至少一个座位符合。任何团都不得占用已出票或封闭座位。不满足即整笔
    拒绝，绝不留下半个占座；保留本身不分配座号。
12. **保留到期即失效**：`expires_at <= now` 的未出票保留不能再出票，也不再占座
    （新团可立刻使用这些座位）。
13. **封座是原子操作**：一次封闭/恢复同场若干座位；不能封闭已出票座位；封闭后
    必须仍能安排所有有效保留，否则整次变更失败且座位状态不变。恢复不改变
    已出票或保留约束。
14. **出票给确切座号且不再移动**：确认付款时为保留落定座号，并保证其余有效保留
    仍可兑现；座号一经出票不可改动。
15. **取消释放座位**：未验票订单可取消并释放其座位需求；已验票订单不能取消。
16. **验票门槛只影响现场放行**：只对已出票且未取消订单验票，每单最多整组入场
    一次。要求场次关联的幕**正在正式展演**（`show.status='published'`），且
    **每个当前屏位的当前代理**都已对该幕当前正式配置提交实际显示回执；仅预载、
    仅发布、换绑后缺新代理确认、或已切到别幕，均不放行。幕与屏位状态只决定能否
    验票，**不影响**有效保留与已出票座号。
17. **幂等与请求号作用域**：出票、验票各接受一个成功请求号。成功的请求号随订单
    落库，重启后可用同一请求号取回原结果，不会再次出票或放行；同一操作的成功
    请求号不能用于另一订单；**被拒绝的请求不消耗请求号**。
18. **并发与持久化**：所有售票写入与展控写入共用同一 `Database`（单连接 +
    可重入锁 + `BEGIN IMMEDIATE` 事务），并发保留 / 封座 / 出票 / 取消 / 验票
    串行化执行；所有状态在 SQLite，服务重启不丢订单与座号。
19. **改签申请是愿望，不是新占座**：只有当前 `ticketed`（未验票、未取消、未
    改签）的团体订单能申请；每张票最多一份 `pending`，可撤回后重新申请。申请
    后原票和原座照常有效、可验票/取消；原票先验票或取消时，申请在同一事务内
    转为 `invalid`。已取消或显式结束（`ended`）的幕不能作为目的幕。
20. **批量优化目标固定**：一次结算指定两个场次和其间至多 12 份申请。按当时
    状态枚举可行子集，先最大化成交团数；团数相同时，按 `accept_seq`（受理先后）
    做字典序优先，满足较早申请。每团必须整团进入其指定目的场次，仍须同一排段
    内连续并满足原无障碍需求；目的场次不限制区域。
21. **同批腾座、整体落定**：只有成交团删除旧 `order_seat` 并把旧订单置为
    `exchanged`，这些座位可立即分配给同批对向团。求解同时纳入两场所有仍有效
    的保留，且继续排除封座和未成交票座位。票、新座、申请状态、结算结果和幂等
    记录在同一 SQLite 事务提交；未成交且仍有效的申请保持 `pending`，原票/原座
    不变。
22. **改签后的票身份独立**：旧订单保留原场次、原始 `seats_json`，状态为
    `exchanged`，并通过 `exchanged_to_order_id` 链接新订单；查询旧票同时返回
    `new_ticket`。新订单有新的 `order_id` 和确切座号，按目的场次自己的展控门槛
    验票，也能再次申请改签。旧票之后的取消返回冲突且不会删除新票座位；原出票
    请求号的成功重放仍返回当时保存的旧出票结果。
23. **结算请求号持久幂等**：结算请求号和完整结果写入 `exchange_settlement`。
    重启后可用同一请求号（或返回的 `settlement_id`）取回原结果；同号但两个
    场次或申请名单不同会被拒绝。被拒绝/未创建结算记录的请求不消耗该请求号。
24. **改签并发安全**：结算与验票、取消、售票、封座及其它结算共用同一写事务
    串行路径；`order_seat` 的 `(session_id, seat_id)` 主键继续阻止一座两卖，
    不会出现只换一半的团体票。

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

售票（展控 / 售票处；演示仅绑 127.0.0.1）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/admin/ticket-sessions` | 为一幕建唯一售票场次并定义布局（`show_id`、`zones`） |
| GET | `/api/admin/ticket-sessions` | 场次清单（含座位统计） |
| GET | `/api/admin/ticket-sessions/{id}` | 场次详情：布局、每个座位状态、保留、订单 |
| POST | `/api/admin/ticket-sessions/{id}/holds` | 团体保留（人数、可接受区域、无障碍、时长） |
| GET | `/api/admin/ticket-sessions/{id}/holds` | 保留清单（**不含座号**） |
| POST | `/api/admin/ticket-sessions/{id}/seats/block` | 一次封闭若干座位 |
| POST | `/api/admin/ticket-sessions/{id}/seats/restore` | 一次恢复若干座位 |
| GET | `/api/admin/ticket-sessions/{id}/orders` | 该场次订单清单 |
| GET | `/api/admin/ticket-sessions/{id}/checkin-gate` | 该场次此刻能否验票及原因 |
| POST | `/api/tickets/holds/{hold_id}/issue` | 确认付款出票，返回确切座号；带 `request_id` 幂等 |
| GET | `/api/orders/{order_id}` | 订单状态与已出票座号 |
| POST | `/api/orders/{order_id}/cancel` | 取消未验票订单并释放座位 |
| POST | `/api/checkin/{order_id}` | 整组验票；带 `request_id` 幂等，可选 `entrance` |
| POST | `/api/orders/{order_id}/exchange-requests` | 为当前未验票、未取消的团体票提交改签申请；body：`target_session_id` |
| GET | `/api/exchange-requests` | 改签申请清单，可按 `session_id` / `order_id` / `status` 过滤 |
| GET | `/api/exchange-requests/{request_id}` | 查看申请及当前是否仍有效 |
| POST/DELETE | `/api/exchange-requests/{request_id}/withdraw` | 撤回待处理申请（`DELETE /api/exchange-requests/{id}` 同义） |
| GET | `/api/admin/ticket-sessions/{id}/exchange-requests` | 该场次作为原场或目的场的申请 |
| POST | `/api/exchanges/settle` | 两场批量结算（动作接口，200）；body：`request_id`、`session_ids:[a,b]`、`exchange_request_ids:[...]`（≤12） |
| POST | `/api/exchange-settlements` | 创建/重放结算记录（REST 接口，201；参数同上，也接受 `Idempotency-Key` 头） |
| GET | `/api/exchange-settlements/{request_id_or_settlement_id}` | 重启后取回原结算结果，含成交团与新票 |
| POST | `/api/admin/shows/{show_id}/end` | 显式结束一幕；结束/取消幕后不能作为改签目的场 |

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
python3 -m pytest tests -q                          # 全部规则测试（含并发/改签）
python3 -m demo.scenario                            # 展控演示
python3 -m demo.ticketing_scenario                  # 售票演示
python3 -m demo.exchange_scenario                   # 满座对向团批量改签演示
HALL_DB=/tmp/hall.db HALL_PORT=8000 python3 -m hall.server
```

### 改签 HTTP 用法

下面的 `ORDER_A` / `SESSION_B` 等均由出票、建场接口返回：

```bash
# 1. A 团申请改到 B 场
curl -sS -X POST http://127.0.0.1:8000/api/orders/ORDER_A/exchange-requests \
  -H 'Content-Type: application/json' \
  -d '{"target_session_id":"SESSION_B"}'

# 2. 查看/撤回
curl -sS 'http://127.0.0.1:8000/api/exchange-requests?session_id=SESSION_A'
curl -sS -X POST http://127.0.0.1:8000/api/exchange-requests/EXREQ_A/withdraw

# 3. 两场、至多 12 份申请批量结算（不收款）
curl -sS -X POST http://127.0.0.1:8000/api/exchanges/settle \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "settle-20261126-01",
    "session_ids": ["SESSION_A", "SESSION_B"],
    "exchange_request_ids": ["EXREQ_A", "EXREQ_B"]
  }'

# 4. 重放/重启后取回原结果；同 request_id 改场次或名单会 409
curl -sS http://127.0.0.1:8000/api/exchange-settlements/settle-20261126-01

# 5. 查旧票：仍有原场、原座，并含 new_ticket
curl -sS http://127.0.0.1:8000/api/orders/ORDER_A
```

`demo/exchange_scenario.py` 构造两个各 4 座且售满的场次，演示只结算一单时
0 团成交、两份对向申请同批结算时交换成功，并在重启临时服务后按请求号取回结果。

`demo/scenario.py` 会起真实 uvicorn + 临时 SQLite，覆盖：

1. 注册 3 代理 / 3 屏位，首幕 A 预载、切场、实际回执，形成"正在展演"；
2. 新建下一幕 B，1 号屏离线不预载；切场被拒并指出未就绪屏；
3. 准备期间 2 号屏甲→乙→甲，旧预载作废、3 号屏不受影响；
4. 3 号屏换绑新代理：旧代理迟到回执被拒，新代理只拿到最新正式画面 A-3；
5. 1 号屏上线预载后切场成功，`pending_applied` 为全部三屏；
6. 1 号屏重连只同步最新正式场景；旧代理迟到"实际回执"被拒且不把新代理
   标为到位；重放上一场 `config_version` 的回执被拒；
7. 各代理确认后 `pending_applied` 清空；`stale_ack` 列出全部取证记录。

`demo/ticketing_scenario.py` 起同样的真实服务，覆盖：

1. 注册 1 代理 / 2 屏位，切上一幕并让代理实际确认，形成"正在展演"；
2. 为该幕建唯一售票场次（区域 A 两排段含无障碍位、区域 B 一排段）；
3. 保留规则：9 人被拒、5 人跨排段被拒、B 区无无障碍位被拒、4 人群保留成功
   且响应不含座号；
4. 临时封座：封闭后容量下降、恢复后恢复、封闭拆散有效保留时整案失败且座位
   状态不变；封闭已出票座位被拒；
5. 团体兑现：确认付款给出确切座号；同请求号重试返回原订单；换号不能重复出票；
6. **两处入口并发争抢同一单**：一个放行、另一个被拒，订单只验票一次；
7. 验票门槛：换绑后新代理未确认则不放行，但已出票座号不变；
8. 打印场次座位统计与订单清单。

## 结构

```
hall/db.py       表结构、事务（BEGIN IMMEDIATE + 锁），WAL
hall/service.py  展控业务规则
hall/ticketing.py 售票业务规则（座位求解、保留、封座、出票、取消、验票）
hall/exchange.py 改签申请、最大可行子集结算、结算幂等与重启取回
hall/api.py      FastAPI 路由、鉴权、错误码
hall/agent.py    本地屏幕代理（预载/上屏/离线/重连）
demo/scenario.py 展控可复跑演示
demo/ticketing_scenario.py 售票可复跑演示
demo/exchange_scenario.py 满座对向团改签可复跑演示
tests/test_hall.py 展控规则测试
tests/test_ticketing.py 售票规则测试
tests/test_exchange.py 改签申请与批量结算测试
tests/test_ticketing_concurrency.py 并发安全测试
```

`hall/api.py` 特意**不启用** `from __future__ import annotations`：依赖注入的
注解需要在本模块全局命名空间里解析。

售票的座位安排用一个确定性的回溯求解器（最少候选优先 + 剪枝）：
`plan_seating` 在"同一区域同一排段内连续、互不重叠、跳过已出票/封闭座位"
的约束下为所有有效保留加新团找一组完整安排。只有找到完整安排才接受新团或出票；
封座则先应用变更再验证所有有效保留仍可安排，失败即回滚。求解器带节点上限，
超限保守判为"不可安排"（只会多拒，不会错收）。

改签结算最多 12 份申请，因此直接按成交数从高到低枚举子集；同成交数下按受理
顺序枚举组合，第一个可行方案就是"最多团数 + 最早申请优先"的答案。每个候选
方案会把两场的有效保留和入场改签团一起送入同一个座位求解器，并把成交团原座
从占用集合中释放，所以对向团可以在满座时交换整段座位。

## 已知取舍

- 素材 payload 是按编号生成的稳定模拟元数据（`local://assets/<id>`），没有真实
  文件传输；真实系统里预载应是下载/校验本地文件。
- 单进程单连接 + 可重入锁，适合单场馆控台；测试已覆盖两个连接（相当于两进程）
  争抢同一场次的情形。多写者高并发部署需换成每请求连接或独立写队列。
- 展控与售票接口未做工作人员认证（演示绑 127.0.0.1）；代理认证是真实的令牌 +
  哈希。不接任何支付平台：出票由"确认付款"的外部调用触发。
- 座位求解是 NP 类回溯，但在"每场 ≤ 60 座、每团 ≤ 8 人"的规模下，可行实例通常
  只需数十节点即可命中；求解器带 5000 节点上限，只在难以满足（本质无解）的输入上
  触发，保守判为不可安排（只会多拒，不会错收），最坏耗时保持在亚秒级。
- 保留过期按"读取时惰性判定"实现（`expires_at <= now` 即失效），无需后台定时器，
  重启后同样成立。

