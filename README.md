# SIP 寻线演练台 / 媒体连通验收台

一个值班台号码打一次电话，让 2～6 台本地样例分机都获得接听机会；并提供新旧话机的
**媒体连通验收**：在端口限额内用真实 SIP 报文交换 SDP、协商收包地址，再实发 RTP
测试包和 RTCP 接收报告。用 FastAPI 构建，全部信令与媒体都走容器内真实 UDP。

## 它做什么

### 1. SIP 寻线演练

1. 在 `/docs`（Swagger UI）填写 2～6 台样例分机各自的振铃秒数、总时限，以及最多
   同时振铃几台。
2. 先做可行性排程：把每台分机的振铃时段放进总时限内，任何时刻同时振铃的分机数
   不超过上限。这是一个精确的非抢占式排程（每台分机就是一个作业，容量就是并行
   机台数），有解才拨号。
3. **无解时不发任何 SIP 包**，返回 422 并用中文说明原因、总需求/供给秒数，以及
   最短可行方案需要多少秒。
4. 有解时按排程通过真实 UDP 向本地样例分机发送 SIP：`INVITE → 180 → ...`。
   - 首台分机在**自己的振铃时段内**接听后：立即停拨还未拨出的分机，向仍在振铃的
     分支发送 `CANCEL`。
   - 未被选中的分支即使在取消之后才回 `200 OK` 给 INVITE，演练台也会补发 `ACK`
     和 `BYE`（样例分机支持"CANCEL 时恰好回 INVITE 的 200"的竞态行为）。
5. 查询接口返回接通分机、每台话机是否仍在通话、以及实际收发的每一条信令。

### 2. 媒体连通验收（RTP/RTCP）

在 `/docs` 调 `POST /api/media/batches`，选一到两对本地话机组成 1～6 通通话，给每台
话机选择端口模式、SSRC，并填写本批允许同时绑定的 UDP 媒体端口数：

- 每台话机 `port_mode` 取 `separate`（只支持 RTP/RTCP 分口，RTP 偶端口 + RTCP 下一
  奇端口，RFC 3550）或 `mux`（也支持 `a=rtcp-mux`，RFC 5761）。**只有双方都支持
  复用时**，同一端口才同时收 RTP 和 RTCP；任一端只支持分口就整体回退到分口。
- 允许两通通话的**同侧话机使用相同 SSRC**。规划器会检查每个共享端口能否用
  （源 IP、源端口、SSRC）三元组分清通话；分不清时自动把对应一侧改成每通独立端口，
  并据此重新计算最少端口数。
- 同一通话两端的接收端口绝不重叠；同侧同类端口可跨通话共用，但 mux 组与分口组
  之间不共享端口。
- 规划通过后才真实绑定 UDP 端口，再跑真实 SIP 事务
  `INVITE(SDP offer) → 100 → 180 → 200(SDP answer) → ACK → 媒体 → BYE → 200`，
  收包地址全部以 SDP 协商结果为准。
- 每台话机从**自己协商的接收端口**向对端协商地址实发 RTP（PCMU，PT=0）测试包；
  随后按本通实收的 RTP 生成 RTCP RR（RFC 3550 6.4.1 的 24 字节报告块），RR 只引用
  本通话内的 SSRC。
- 返回每通的协商地址、按 SSRC 汇总的双向实收记录、RTCP 报告引用核对，以及本批
  **端口占用峰值**。
- **限额不够或端口绑定失败时返回 422 并说明原因，本批不发任何 SIP/媒体包**；绑定
  失败会回滚已绑定的全部 socket。

## 样例分机行为

每台分机可设置为：

- `no_answer`：一直响铃不接，收到 `CANCEL` 回 `200`，并给 INVITE 回 `487`。
- `answer`：收到 INVITE 后第 `answer_after_seconds` 秒接听（须小于振铃秒数）。
- `answer_on_cancel`：收到 `CANCEL` 时恰好给仍在等待的 INVITE 回 `200 OK`，
  用来演练竞态下的补 `ACK` + `BYE`。

## 快速启动（docker compose）

```bash
docker compose up --build
```

打开 <http://localhost:8000/docs> 调接口，或 <http://localhost:8000/> 使用网页端。

> 位置：样例分机与呼叫方都是容器内的本地 UDP 端点（绑定 `127.0.0.1` 的随机端口），
> 不依赖外部 SIP 网络。

## 本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/drills/plan` | 只校验寻线排程，不拨号 |
| POST | `/api/drills` | 排程并开始真实拨号；无解返回 422 且不拨号 |
| GET | `/api/drills/{id}` | 接通分机、各分机是否在通话、信令记录 |
| POST | `/api/drills/{id}/hangup` | 对已接通通话发 BYE |
| POST | `/api/media/plan` | 只做媒体端口合规规划，不绑定、不发报文 |
| POST | `/api/media/batches` | 媒体验收：规划+绑定+真实 SIP/SDP+实发 RTP/RTCP；不合规返回 422 且不发媒体 |
| GET | `/api/media/batches/{id}` | 协商地址、双向实收记录、RTCP 引用与端口峰值 |
| GET | `/docs` | Swagger UI |

### 媒体验收请求示例

```json
{
  "calls": [
    {
      "call_id": "call-1",
      "caller": {"extension": "A1", "port_mode": "mux", "ssrc": 111111},
      "callee": {"extension": "B1", "port_mode": "mux", "ssrc": 222222}
    },
    {
      "call_id": "call-2",
      "caller": {"extension": "A2", "port_mode": "mux", "ssrc": 111111},
      "callee": {"extension": "B2", "port_mode": "mux", "ssrc": 333333}
    }
  ],
  "media_port_budget": 3,
  "rtp_packets": 5
}
```

两通的主叫侧 SSRC 相同（`111111`）：主叫侧若共用一个端口，被叫共享 socket 就无法
用（源端口、SSRC）区分通话，因此规划器把主叫侧改为每通一个端口、被叫侧仍共用，
最少需要 3 个媒体端口。预算只有 2 时返回：

```json
{
  "feasible": false,
  "reason": "budget of 2 media port(s) is too small: the smallest compliant assignment needs 3 port(s)",
  "budget_ports": 2,
  "minimum_required_ports": 3
}
```

成功响应（节选）给出协商地址、实收与端口峰值：

```json
{
  "status": "completed",
  "budget_ports": 3,
  "media_port_peak": 3,
  "calls": [
    {
      "call_id": "call-1",
      "rtcp_mux": true,
      "negotiated": {
        "caller": {"rtp_receive": "127.0.0.1:30000", "rtcp_receive": "127.0.0.1:30000"},
        "callee": {"rtp_receive": "127.0.0.1:30002", "rtcp_receive": "127.0.0.1:30002"}
      },
      "rtp_received_by_ssrc": {
        "111111": {"received": 5, "packets_lost": 0, "highest_sequence": 4},
        "222222": {"received": 5, "packets_lost": 0, "highest_sequence": 4}
      },
      "rtcp_reports": [
        {"extension": "B1", "reporter_ssrc": 111111, "referenced_ssrc": 222222,
         "references_this_call_only": true, "packets_lost": 0}
      ]
    }
  ]
}
```

## 端口与解复用规则（实现要点）

- 分口模式按 RFC 3550 约定分配偶数 RTP 端口，RTCP 固定为 `RTP+1`；绑定器对每个
  偶/奇对做原子绑定，保证配对关系。
- 复用模式（RFC 5761）下 RTP 与 RTCP 共用 m= 端口，按载荷类型区分（RTP PT 0–127，
  RTCP 类型 200–204）。
- 规划器枚举每个"侧 × 类型"组的共享/独占组合，验证共享 socket 上
  （源端口、SSRC）键唯一，取满足约束的最少端口方案；规模 ≤ 6 通时穷举代价可忽略。
- SIP 信令 socket 绑定临时端口，不计入媒体端口预算。

请求示例：

```json
{
  "extensions": [
    {"extension": "101", "ring_seconds": 20, "behavior": "answer", "answer_after_seconds": 8},
    {"extension": "102", "ring_seconds": 15, "behavior": "no_answer"},
    {"extension": "103", "ring_seconds": 10, "behavior": "answer_on_cancel"}
  ],
  "total_limit_seconds": 60,
  "max_concurrent": 2
}
```

`POST /api/drills` 成功返回 `201` 与 `drill_id`/`plan`。无解时 `422` 的 `detail`
形如：

```json
{
  "feasible": false,
  "reason": "total ringing demand is 40s, but 1 concurrent line(s) for 30s only provide 30s",
  "demand_seconds": 40,
  "supply_seconds": 30,
  "shortest_possible_seconds": 40,
  "example_optimal_lanes": [...]
}
```

`GET /api/drills/{id}` 返回 `status`（`running`/`connected`/`no_answer`/`ended`）、
`connected_extension`、每台分机的 `state`/`still_in_call`/`ring_seconds_observed`，
以及 `signaling` 数组中按时间排序的实际收发报文（含原始 SIP 文本）。

## 排程语义

- 所有振铃窗口都落在 `[0, total_limit_seconds]` 内。
- 每台分机恰好响够配置的秒数。
- 任一时刻同时振铃的分机数 ≤ `max_concurrent`。
- 求解器对 2～6 台分机做精确分支限界，因此无解时给出的"最短可行秒数"是可证的
  最小值，而不是启发式估计。

## 测试

```bash
pip install pytest pytest-asyncio httpx
pytest
```

测试覆盖：

- 寻线排程与穷举结果逐例对照、SIP 报文编解码、真实 UDP 演练（接听停拨、
  无接听响满时长、迟到 200 补 ACK+BYE），以及 HTTP 接口；
- RTP/RTCP 报文按 RFC 3550 的编解码、序列号回绕与丢包统计、SDP offer/answer 与
  RTCP-mux 协商（`tests/test_rtp_sdp.py`）；
- 端口规划的共享/独占、同 SSRC 解复用、预算不足与输入校验
  （`tests/test_media_planner.py`）；
- 真实 UDP 绑定、偶/奇对完整性、绑定失败回滚（`tests/test_media_binder.py`）；
- 端到端媒体批次：双向实收、RR 只引用本通 SSRC、分口/复用/回退、预算与绑定失败时
  不发任何报文（`tests/test_media_batch.py`、`tests/test_media_api.py`）。

对已启动的服务做样例核对：

```bash
python scripts/media_smoke_test.py          # 默认 http://127.0.0.1:8000
DRILL_BASE_URL=http://127.0.0.1:8000 python scripts/media_smoke_test.py
```

## 实现边界与余项

- 媒体只在容器/主机回环 `127.0.0.1` 上跑真实 UDP，未实现 ICE/STUN/TURN、
  IPv6 或 NAT 穿越；`c=` 行固定 `IN IP4 127.0.0.1`。
- 只实现验收所需的 RTP（PCMU，PT=0）与 RTCP RR（类型 201）；不发 SR/SDES/BYE/
  APP，RR 块的 LSR/DLSR 为 0（本批没有可引用的 SR 时间戳）。RTP 按 20 ms 一帧
  （160/8000 秒）节拍发送，抖动按 RFC 3550 附录 A.8 在 RTP 时钟单位下累计，实测
  回环抖动约 4～5 ms。
- 不做编解码协商，SDP 只有一个 `m=audio ... RTP/AVP 0`；端口模式仅区分
  `separate` 与带 `a=rtcp-mux` 的 `mux`。
- 网页端（`/`）仍是寻线演练面板；媒体验收请用 `/docs`（Swagger UI）或直接调
  `/api/media/*` 接口，样例脚本见 `scripts/media_smoke_test.py`。
- 端口规划对 1～6 通通话做全枚举取最优，规模再大需要换成带剪枝的搜索。
