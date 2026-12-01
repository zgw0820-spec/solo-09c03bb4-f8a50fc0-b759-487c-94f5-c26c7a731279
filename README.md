# 单坐席 SIP 拨号台

FastAPI 单坐席拨号、挂断、DTMF 按键提交与查询 API，通过 SIP/UDP 与话机交换信令。
挂断后坐席立即释放，可以马上拨下一通，即使前几通还在等话机回包。

接通语音菜单后，坐席可一次提交整串按键；拨号台用 SIP INFO
（`application/dtmf-relay`）逐键发送，收到当前键的 2xx 才发下一键。

## 启动

```bash
docker compose up --build -d
python3 scripts/demo.py            # DTMF：完整序列 / 超时 / 中途挂断
python3 scripts/demo_redial.py     # 原有：挂断 + 立即重拨的竞态演示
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
| POST | `/calls/{call_no}/hangup` | 挂断；立即返回当前呼叫状态，不等 INFO 回包 |
| **POST** | **`/calls/{call_no}/dtmf`** | body `{"digits":"123#","duration":100}`；已接通的呼叫才可用；立即返回 202 与序列号 |
| **GET** | **`/calls/{call_no}/dtmf`** | 当前（或最近一次）序列的进度与逐键状态 |
| **GET** | **`/calls/{call_no}/dtmf/sequences`** | 该呼叫全部序列 |
| GET | `/calls` | 全部呼叫（含已挂断但仍在收尾的旧呼叫） |
| GET | `/calls/{call_no}` | 单通呼叫状态与事件时间线 |
| GET | `/seat` | 当前坐席与全部呼叫 |
| GET | `/calls/{call_no}/phone-signals` | 话机**实收**的信令（来自话机日志） |
| GET | `/health` | 健康检查 |

### DTMF 提交

```bash
curl -s -X POST localhost:8000/calls/1/dtmf \
  -H 'Content-Type: application/json' \
  -d '{"digits":"1*2#3","duration":120}'
```

```json
{
  "call_no": 1,
  "sequence_no": 1,
  "digits": "1*2#3",
  "state": "sending",
  "confirmed_count": 0,
  "total": 5,
  "confirmed_digits": "",
  "entries": [{"index":0,"digit":"1","state":"pending", ...}, ...]
}
```

- `digits` 只允许 `0-9 * #`，最长 64 键；`duration` 为每键毫秒数（1–6000）。
- 未接通 → 409 `call_not_answered`；已挂断/已结束 → 409 `call_not_active`。
- 同一通话同时只允许一串：上一次仍在 `sending` 时再次提交 → 409
  `dtmf_sequence_in_progress`（含在途 `sequence_no`）。上一串结束后可再提交新串，
  序列号递增。
- 错误字符 → 422（FastAPI 参数校验）。

### DTMF 进度

`GET /calls/{n}/dtmf` 返回 `sequence`（无序列时为 `null`）：

| 字段 | 含义 |
| --- | --- |
| `state` | `sending` / `completed` / `stopped` |
| `stop_reason` | `timeout` / `rejected` / `call_ended`（完成时为 `null`） |
| `confirmed_digits` / `confirmed_count` | **已确认**的按键（按顺序拼接及计数） |
| `next_index` | 下一个要发送的按键下标 |
| `entries[]` | 每键 `state`：`pending`→`sending`→`confirmed`；失败时 `unknown` / `rejected` / `unsent` / `cancelled`；含 `cseq`、`attempts`（含首次）、`last_status` |

只有当前在途事务的第一个最终 2xx 能推进进度。重复回包、迟到回包（已完成或非在途
CSeq）只记事件，不改变任何按键状态。话机对同一事务的重发只录入一次按键。

## SIP DTMF 行为

- **逐键发送**：每个键一个 INFO 事务（独立 branch + 递增 CSeq），当前键收到 2xx
  才发下一键。
- **事务内重发**：`DTMF_T1`（默认 0.5 s）起按指数退避、封顶 `DTMF_T2`（4 s），
  总时限 `DTMF_TIMEOUT`（32 s）。重发使用**完全相同**的 branch 与 CSeq，
  模拟话机据此只录入一次按键。
- **停发条件**：某键收到非 2xx 最终应答（`stop_reason=rejected`，该键 `rejected`，
  其后 `unsent`）或事务超时（`stop_reason=timeout`，该键 `unknown`＝送达未知，
  其后 `unsent`）。两种情况通话都保持接通，可继续操作或再次提交新串。
- **挂断不等回包**：`hangup` 立即停发并停止重发，直接发 BYE；在途按键标为
  `unknown`，未发按键 `cancelled`。对端 BYE 或 BYE 200 同样停止发送/重发。
- **对话内 CSeq**：INFO 与 BYE 共用同一递增计数（INVITE=1，其后每键 +1，
  BYE 取下一个）。

## 呼叫状态

`dialing` → `ringing` → `answered` / `cancelling` / `hangup_pending` →
`bye_pending` → `ended`，或 `failed`。
`GET /calls/{n}` 中的 `ack_count`、`bye_count`、`cancel_sent`、`cancel_confirmed`、
`final_received`、`dialog_cseq`、`dtmf_info_count`、`dtmf_retransmit_count`、
`dtmf`、`events` 可用于验收。

### 原有挂断/重拨语义（不变）

- 每通呼叫独立对象，按 **Call-ID + CSeq 方法** 路由回包；旧呼叫回包不影响当前呼叫。
- 挂断即释放坐席；已有 1xx 无最终应答 → CANCEL；尚未 1xx → `hangup_pending`，
  首个 1xx 到达时再发 CANCEL。
- 旧 INVITE 最终 200（含重发）→ 每条都 ACK，整个对话只发一次 BYE；
  非 2xx 最终应答用原事务分支 ACK，不启动 BYE。
- `expire_stale_calls()`：挂断后 15 秒仍无最终应答的呼叫标记结束。

## 模拟话机

配置项（环境变量或 `POST /scenario`，显式 `null` 可关闭 `dtmf_reject_after`）：

| 字段 | 含义 |
| --- | --- |
| `provisional_delay` | 180 Ringing 延迟 |
| `final_delay` | 180 之后最终应答延迟 |
| `final_status` | 最终应答码（200 / 486 / 603 …） |
| `retransmit_200` / `retransmit_interval` | 200 重发次数与间隔 |
| `answer_after_cancel` | 收到 CANCEL 后仍回 200（竞态场景） |
| `final_after_cancel_delay` (`PHONE_CANCEL_FINAL_DELAY`) | CANCEL 后 487/200 延迟 |
| `cancel_response_status` / `bye_response_status` | CANCEL / BYE 的应答码 |
| `dtmf_response_status` | INFO 应答码（默认 200） |
| `dtmf_response_delay` | INFO 应答延迟；大于 console 的 T1 即可触发重发 |
| `dtmf_response_retransmit` / `dtmf_response_retransmit_interval` | 额外 INFO 应答份数（重复回包） |
| `dtmf_reject_after` / `dtmf_reject_status` | 录满 N 键后以非 2xx 拒绝（默认 488） |
| `dtmf_drop_info` | 完全不回 INFO 应答（超时场景） |

- 同一 branch+CSeq 的 INFO 视为同一事务：应答重发、但**不重复录入按键**。
- `POST /reset` 清空记录；`GET /received?call_no=N` 返回话机实收信令，
  含 `signal`（按键）、`info_calls`（不同事务数）、`info_retransmissions`、
  `keys_recorded`。
- `POST /peer-bye` body `{"call_no":N}`：话机主动对已接通对话发 BYE。

## 测试

```bash
python3 -m pytest -q
```

19 个用例走真实 UDP，覆盖：原有 12 项（正常接通挂断、振铃挂断 CANCEL、CANCEL
200 不等同 INVITE 终态、旧 200 竞态 ACK+单次 BYE、重发 200、旧回包不影响当前
呼叫、多通旧呼叫并行收尾、临时应答前挂断、486 拒绝、坐席占用 409、HTTP 契约），
以及 DTMF 7 项：

- 完整序列逐键发送，延迟应答触发同事务重发，话机每键只录一次；BYE 取下一个 CSeq
- 重复/迟到 INFO 回包不推进进度
- 非 2xx 停发（该键 `rejected`、其余 `unsent`），通话保持，可再提交新串
- 超时停发（该键 `unknown`、其余 `unsent`），通话保持，重发同 CSeq/branch
- 中途挂断立即停发/停重发，BYE 共用对话框递增 CSeq
- 对端 BYE 停发
- 仅接通可提交、同时只允许一串
- HTTP 层提交/查询/409/422/多序列

## 已知限制

- UDP 不可靠传输；DTMF INFO 有事务内重发与总时限，但无完整 RFC 3261
  事务层定时器（B/C/D）。
- 重发次数上限由 `DTMF_TIMEOUT` 决定；到达时限即标该键送达未知。
- 同一通话的 DTMF 串严格串行；不支持并行多串或按键打断。
- INFO 发送后挂断时，在途按键一律记为送达未知（未尝试撤销 INFO）。
- 单进程内存状态，重启后呼叫历史丢失；只支持单个坐席。
- 无 SIP Digest 认证、无 SDP/媒体协商（本任务只要求信令）。
