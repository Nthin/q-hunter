# 订单委托消息推送（Bark）设计裁决 — 2026-08-29

## 背景与目标

模拟盘委托（买入/卖出）目前只落库 `PaperTrade`，跟单者需打开工作台逐条翻看
交易记录。本设计在委托链路上接入 iOS Bark 推送，使跟单者无需打开网页即可
同步跟单动作。

**受众是跟单订阅者，不是系统维护者**：消息内容围绕"跟不跟、跟多少"设计
（方向 + 股票名称/代码 + 价格数量 + 策略 + 状态），不暴露 trade id、
idempotency key 等内部口径。

## 评审裁决记录（2026-08-29）

1. **只通知已持久化的订单事件**。不落库的中间失败一律不推送——典型是卖单
   取不到价格（`place_sell_order` 返回 `None`）：reconciler 对 `None` 下一轮
   重试（`paper_trading_reconciler.py` retry 链路），盘中周期 60s 一轮，推送
   会形成同内容重复通知风暴。该分支维持 logger.warning 告警。
2. **未知状态 fail-closed（正常状态白名单）**。正常委托必须命中
   `order_notifier._NORMAL_STATUSES` 白名单（`submitted / filled /
   partially_filled / pending / pending_new / pending_trigger / triggered`）；
   白名单外的一切状态——包括 bridge 未识别状态码产生的 `unknown_{code}` /
   `unknown`（`bridge_adapter._GM_ORDER_STATUS_MAP` 兜底分支，且会以
   `submission_status=accepted` 原样落库）——一律按失败推送：标题加"失败"、
   `timeSensitive` 级别、正文展示"状态未知（原始值）"。黑名单方案已被否决：
   bridge 新增状态码时黑名单静默 fail-open，跟单者会把无效委托当有效跟单。
3. **reconcile 后续状态流转暂不推送**。当前仅覆盖"委托时点"终态（bridge
   place_order 响应 + 本地涨跌停拒绝）。委托先以 `submitted` 落库、之后经
   reconcile/sync 才变为 `filled` / `cancelled` 的流转不产生第二次通知。
   如需成交确认/事后撤单确认推送，须在 reconciler 状态回填处另挂通知点，
   属独立扩展，不在本设计范围内。
4. **（P2）`pending_cancel` 文案为"撤单处理中"**。该状态在
   `paper_trading_helpers._OPEN_BUY_ORDER_STATUSES` 在途集合中，但与
   `submission_unknown` 一样，对跟单者不是"可跟的有效委托"，落白名单外，
   fail-closed 推送。
5. **拒单详情唯一口径：下沉 `paper_trading_helpers.extract_rejection_detail_text`**。
   gmtrade 的 `ord_rej_reason` 可为数字拒单码（bridge 原样透传，
   `gmtrade_bridge/main.py` 订单查询响应），`submission_error` / 
   `raw_error_message` 亦可为任意 JSON 结构（dict/list）。历史上工作台 API
   （`extract_trade_execution_outcome`）与 Bark 推送各自实现了取值与字符串化，
   同一 trade 两条出口文本漂移（dict 走 Python repr vs 排序 JSON、空串处理
   不一致、Bark 侧曾遗漏 `raw_error_message`），且数字码在切片链路上抛
   `TypeError` 使拒单通知整条丢失。裁决：
   - 取值优先级（唯一）：**非空 `rejection_reason` → `submission_error` →
     `raw_error_message`**；"非空" = 非 None 且字符串 strip 后非空（数字码
     `0` 视为存在）。
   - 字符串化（唯一）：str strip 保留；dict/list 走
     `json.dumps(ensure_ascii=False, sort_keys=True)`；其余 `str()`；不可
     序列化回退 `str()`。
   - API 与 Bark 均只调用该函数，禁止任何一侧自行实现选择/字符串化逻辑。
     该口径覆盖工作台 API 的全部出口：`list_trades` DTO 的
     `rejection_reason` 亦只取 `extract_trade_execution_outcome` 结果
     （历史第三套实现 `_extract_trade_rejection_reason` 及其 `or` 回退已
     删除，并有"持久化 → list_trades() → DTO 对比 Bark 快照"的一致性
     测试锁定）。
   - API 侧随之显化的行为变化（均属修正）：`rejection_reason` 为空串/空白时
     不再原样返回而是回退下一优先级；dict/list 值输出确定性 JSON 而非
     Python repr。
6. **成交数量展示不依赖成交均价**。bridge 判定 `partially_cancelled` 仅依据
   `filled_quantity > 0`（不要求均价存在），且下单响应允许"有成交数量、
   均价暂缺"同时出现；下单链路也只在 `avg_fill_price` 有值时落库
   `filled_price`。因此只要 `filled_quantity > 0`，Bark 消息必须展示实际
   成交数量（部分成交/部分撤单场景下跟单者要据此判断跟多少数量），
   均价缺失只能降级标注，不能把数量整行吞掉：有均价 →
   `成交 10.50 × 40 股`；仅有数量 → `已成交 40 股（成交均价暂缺）`。
7. **推送定位 = 实盘操作提醒，非系统监控**（2026-08-29 产品定位修正，
   取代裁决 2 的"白名单分级推送"语义、裁决 4 的 pending_cancel 文案、
   裁决 5 中"Bark 快照承载拒单详情"部分）：
   - 受众是拿真金白银跟单的人，推送必须回答"买/卖什么、什么价、追进去
     划不划算"，而不是汇报 q-hunter 系统现状；
   - **发送门反转**：仅"实际执行的可跟随委托"推送——白名单
     `_ACTIONABLE_STATUSES`（submitted / filled / partially_filled /
     pending / pending_new / pending_trigger / triggered /
     partially_cancelled）内才发送；拒单、涨跌停拒绝、bridge 异常、
     已撤/已失效、状态未知等"未发生的动作"一律**沉默**（对跟单者
     fail-closed：不诱导执行不存在的动作），系统可见性回落到日志与
     工作台；
   - **正文只留决策信息**：委托价×数量、部分成交数量、现价与当日涨跌幅
     （追高风险参考，腾讯行情与名称查询同源获取，零额外请求）；策略名、
     组合名、系统状态、本笔盈亏、备注、重试序号等内部口径全部移除；
   - 消息标题不再有"失败"形态；level 统一 `active`。
8. **行情现价缓存必须带 TTL（2026-09-16 修正，P1）**。推送线程查腾讯
   实时行情的模块级 `_QUOTE_CACHE` 原为**永久缓存**：进程启动后首次查询
   某只股票即永久复用，跨交易日不刷新，与 `gmtrade_bridge._get_quote_cache`
   （带 `quote_cache_ttl_seconds`）口径不一致。实例（600488 津药药业）：
   在昨收 5.89 的交易日盘中缓存"现价 6.29 · 今日 +6.79%"后，后续所有推送
   持续展示该快照；真实行情已回落（2026-09-16 腾讯快照：现价 6.06、昨收
   6.10、-0.66%）——委托申报价 6.06 与真实现价吻合，而"现价/涨跌幅"这
   一追高风险参考却指向过期数据，直接误导跟单者判断。裁决：
   `_lookup_quote` 命中缓存时校验时间戳，TTL 30 秒
   （`_QUOTE_CACHE_TTL_SECONDS`），过期即回源最新行情并更新缓存；
   查询失败/空数据仍只返回 None 不写缓存。行为影响：同一委托批次内
   并发推送仍命中同一快照（不放大腾讯请求量），跨交易时段/跨会话
   必然拿最新价。

## 消息格式（跟单者视角）

- 标题：`买入 {股票名称} [{6位代码}]` / `卖出 ...`。名称查不到时回退为
  仅代码；代码统一归一化为 6 位（兼容 `SHSE.600519` / `600519.SH` /
  `SH600519`）。
- 正文（按行，缺省行省略）：

  ```
  委托 1520.00 × 100 股          （q-hunter 的下单参考，跟单者按自有资金定仓位）
  成交 10.50 × 40 股             （部分成交且有均价）
  已成交 40 股（成交均价暂缺）    （部分成交但均价缺失；数量不得吞掉）
  现价 1518.20 · 今日 +0.85%     （行情可得时；追高风险参考）
  ```

- 不出现：策略、组合、系统状态、盈亏、备注、重试标记。
- level 统一 `active`；幂等去重的重复提交（existing trade early-return）
  不推送；retry 子单落库后照常推送（重试序号不展示）。

## 触发点（全部在 `paper_trading_orders.py`）

| 路径 | 终态 | 推送 |
|---|---|---|
| 买单主路径（bridge 响应） | 可跟随白名单内状态 | ✅ |
| 买单主路径 | 拒单/异常/撤单/失效/未知 | ❌ 沉默（发送门） |
| 卖单主路径（bridge 响应） | 可跟随白名单内状态 | ✅ |
| 卖单主路径 | 拒单/异常/撤单/失效/未知 | ❌ 沉默（发送门） |
| 买/卖涨跌停拒绝 | price_rejected | ❌ 沉默 |
| 卖单无价（不落库，reconciler 周期重试） | — | ❌ 静默 |
| 幂等去重 existing trade | — | ❌ 静默 |

## 可靠性设计（纯旁路）

- **快照前置**：`OrderNotice`（frozen dataclass 纯值）在 `db.commit()` **前**
  构建——`SessionLocal` 为 `expire_on_commit=True`，提交后读 ORM 属性会回源
  DB；`notify_order_placed` 入口只接触纯值，发送线程不接触 ORM/DB。
- **fire-and-forget**：入口在守护线程中完成行情查询（腾讯行情 provider，
  名称/现价/昨收同源获取，进程内 30 秒 TTL 缓存、过期回源 + 自带失败冷却）与 Bark POST
  （`{server}/push`，JSON `device_key/title/body/level/group`，
  timeout 3s）；线程创建失败（如线程资源耗尽）同样吞掉，绝不向下单
  调用方抛异常。
- **结果可观测**：`_deliver` 返回明确 bool；仅成功记 `order notify sent`，
  HTTP/业务码失败记 `order notify not delivered`，异常记
  `order notify failed (non-fatal)`——三者互斥，运维证据不冲突。

## 配置与启用

`app/core/config.py`（`.env` 注入，device key 不进 git）：

```bash
ORDER_NOTIFY_ENABLED=false                  # 总开关，默认关
ORDER_NOTIFY_BARK_SERVER_URL=https://api.day.app
ORDER_NOTIFY_BARK_DEVICE_KEY=               # iOS Bark App 的 device key
ORDER_NOTIFY_TIMEOUT_SECONDS=3
ORDER_NOTIFY_GROUP=q-hunter                 # Bark App 内分组标签
```

启用：Bark App 复制 key 填入 `.env` → `ORDER_NOTIFY_ENABLED=true` →
`deploy_remote.sh`（自动上传本地 `.env`）→ 手动触发一笔委托验证到达。

## 测试

`tests/test_order_notifier.py`：

- 发送门：可跟随白名单 8 状态参数化（产生推送）、白名单外 10 状态参数化
  （拒单/撤单/失效/未知等，静默且不抛）；
- 消息组装：标题/委托行/部分成交两形态/现价与当日涨跌幅行（含缺失降级）、
  断言策略/组合/状态等内部口径不出现、symbol 归一化、名称回退；
- 行情缓存：同 symbol 仅回源一次，provider 故障/空数据返回 None；
- 发送：`/push` JSON 契约、三态返回值、sent 日志仅在成功时出现；
- 入口：未启用/未配 key no-op、线程创建失败不抛；
- 下单链路集成（stub facade）：accepted 正常推送、partially_cancelled
  无均价正文含成交数量；broker_rejected（数字码）、accepted+unknown_17、
  cancelled、no-price 四类静默；
- 拒单详情唯一口径：`extract_rejection_detail_text` 直测（数字/dict/list/
  空串回退/仅 raw_error_message）+ 持久化后 `list_trades()` DTO 一致性
  （API 侧自洽；Bark 快照已不承载详情）。

## 后续扩展（未列入本期）

- reconcile/sync 阶段的状态流转推送（成交确认、事后撤单）；
- 更多渠道（ntfy / 群机器人 webhook）——当前仅 Bark，无 provider 抽象层，
  新渠道直接并列实现 `_deliver_*` 即可；
- 自建 bark-server（改 `ORDER_NOTIFY_BARK_SERVER_URL` 即可）。
