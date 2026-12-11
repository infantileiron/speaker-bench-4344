# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| POST | /v1/shift | shift、可选 threshold_bp（默认 4500）、preference（entrance/inquiry）、legacy_desks |
| GET | /v1/shift?shift=… | 班次岗卡：新台来客人数、全班扑空比例区间和机动岗位 |
| POST | /v1/shift/lookup | shift、desk、ticket、query；同台带原号重查返回首次回条 |
| POST | /v1/shift/receipt | shift、desk、ticket 或 receipt、found、items、query；导入离线回条 |
| POST | /v1/shift/reprint | shift、receipt；补打回条，不改变任何读数 |

班次在开门前用 roster 的一个发布代次固定名册；重开同一班次须给出相同代次、校验和与门槛，否则 409。
岗卡里的“新台来客”是新台发出的取号数，同号在不同台各算一位，重试与补打都不新增来宾。
旧台没有取号的回条无法确定归属，因此“全班扑空比例”给出最低与最高两个百分数；只有两端相同才是确切值。
门槛落在区间内时，`assignment.rule` 为 interval_straddles_threshold，
记录 `favored`、`deferred` 和 `deferral_minutes`（30）说明这次派人照顾了哪一边、让哪一边等待。
人数确定时按实际比例派人，`rule` 为 exact_ratio。

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。
