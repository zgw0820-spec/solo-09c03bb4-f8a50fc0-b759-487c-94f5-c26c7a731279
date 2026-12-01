# 单坐席 SIP 拨号台

FastAPI 单坐席拨号、挂断、查询 API，通过 SIP/UDP 与话机交换信令。
挂断后坐席立即释放，可以马上拨下一通，即使前几通还在等话机回包。

## 启动

```bash
docker compose up --build -d
python3 scripts/demo.py          # 挂断 + 立即重拨的完整演示
```

- 拨号台 API：`http://127.0.0.1:8000`
- 模拟话机 API：`http://127.0.0.1:8080`（SIP 映射到宿主机 UDP 5061）
- 容器内：console 的 SIP 为 UDP 5060，phone 的 SIP 为 UDP 5060，互不冲突。

`SIP_ADVERTISE_HOST` 默认为 `console`（容器名，供 phone 容器回包）。
本地不用 Compose 试跑时可设 `SIP_ADVERTISE_HOST=127.0.0.1`。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/calls` | body `{"number":"1001"}`，拨号；占用坐席时返回 409 |
| POST | `/calls/{call_no}/hangup` | 挂断；返回当前呼叫状态 |
| GET | `/calls` | 全部呼叫（含已挂断但仍在收尾的旧呼叫） |
| GET | `/calls/{call_no}` | 单通呼叫状态与事件时间线 |
| GET | `/seat` | 当前坐席与全部呼叫 |
| GET | `/calls/{call_no}/phone-signals` | 话机**实收**的信令（来自话机日志） |
| GET | `/health` | 健康检查 |

呼叫状态：`dialing` → `ringing` → `answered` / `cancelling` /
`hangup_pending` → `bye_pending` → `ended`，或 `failed`。
`GET /calls/{n}` 中的 `ack_count`、`bye_count`、`cancel_sent`、
`cancel_confirmed`、`final_received`、`events` 可用于验收。

## SIP 行为

- 每通呼叫独立对象，按 **Call-ID + CSeq 方法** 路由回包，不按“最近一通”。
  旧呼叫的回包只会落到旧呼叫，不会改变当前呼叫。
- 挂断即释放坐席；旧呼叫继续在自己的事务状态里收尾。
- 已有临时应答（1xx）且无最终应答 → 发 **CANCEL**。
  CANCEL 的 200 只标记 `cancel_confirmed`，仍继续等 INVITE 最终应答。
- 挂断尚早、还没收到任何 1xx → 记 `hangup_pending`；
  首个 1xx 到达时再发 CANCEL（RFC 3261 不允许在 1xx 前发）。
- 旧 INVITE 最终 200（含重发）→ 每条都回 **ACK**，整个对话只发 **一次 BYE**。
  非 2xx 最终应答（如 487）用原事务分支回 ACK，不启动 BYE。
- 旧 INVITE 的 487 / 其他最终应答只结束该旧呼叫。
- `expire_stale_calls()`：挂断后 15 秒仍无最终应答的呼叫标记结束，防止历史无限增长。

## 模拟话机

配置项（环境变量或 `POST /scenario`）：

| 字段 | 含义 |
| --- | --- |
| `provisional_delay` | 180 Ringing 延迟 |
| `final_delay` | 180 之后最终应答延迟 |
| `final_status` | 最终应答码（200 / 486 / 603 …） |
| `retransmit_200` / `retransmit_interval` | 200 重发次数与间隔 |
| `answer_after_cancel` | 收到 CANCEL 后仍回 200（竞态场景） |
| `final_after_cancel_delay` (`PHONE_CANCEL_FINAL_DELAY`) | CANCEL 后 487/200 延迟 |
| `cancel_response_status` / `bye_response_status` | CANCEL / BYE 的应答码 |

`POST /reset` 清空记录；`GET /received?call_no=N` 返回话机实收信令。

## 测试

```bash
python3 -m pytest -q
```

12 个用例走真实 UDP，覆盖：正常接通挂断、振铃挂断 CANCEL、CANCEL 200
不等同 INVITE 终态、旧 200 竞态 ACK+单次 BYE、重发 200、旧回包不影响当前呼叫、
多通旧呼叫并行收尾、临时应答前挂断、486 拒绝、坐席占用 409、HTTP 契约。

## 已知限制

- UDP 不可靠传输，无 SIP 事务层定时器（B/C/D 重传、超时 408）。
- ACK/BYE 无重传与超时重试；仅按需求保证“收到即回”。
- 单进程内存状态，重启后呼叫历史丢失；只支持单个坐席。
- 无 SIP Digest 认证、无 SDP/媒体协商（本任务只要求信令）。
