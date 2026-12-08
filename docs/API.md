# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 跨班组联合派单

联合派单把一批（最多 20 个）楼栋一次性分给多个班组，每栋楼恰由一个班组送达。
保温、餐盒容量、送达窗口或出勤不满足的班组不会进入结果，并在 `omissions` 中给出
排除原因。选队先看该班组已承接的已审批班次数，再看完成时刻；完全同条件时用
按“楼栋+班组”计算的稳定哈希兜底，因此不会长期偏向名字靠前的班组。

| 动作 | 作用 |
| --- | --- |
| `rerank-joint-dispatch` | 输入窗口、取餐点、每栋楼的送达点与优先级、保温秒数，返回整份联合清单并按 `plan_id` 幂等保存 |
| `open-joint-review` | 为一份联合计划打开审批 |
| `recheck-joint-dispatch` | 用当前来源版本、出勤事实和已占用资源重算整份清单 |
| `review-joint-dispatch` | 复核员审批、驳回或取消；审批在单事务内重算全部条目 |
| `inspect-joint-dispatch` | 查看一份联合计划及其原始请求 |
| `list-joint-dispatch` | 列出已保存的联合计划 |
| `active-joint-batch` | 查看当前生效的联合批次 |

整份清单通过审批时一次生效：全部条目重算仍为 `current` 才写入占用并发布当前生效
批次；任一条目失效（如 `feed_changed`、`joint_assignment_changed`）都会回滚整个
动作，旧版联合批次保持不变。同一计划用相同输入重跑、或审批重查，都只读取已提交
状态，不会重复增加已承接班次。联合派单每批 20 个楼栋，结果在 3 秒内返回。
