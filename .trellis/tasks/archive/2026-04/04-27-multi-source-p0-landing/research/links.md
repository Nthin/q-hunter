# Research Links

## 主要文档

- 上游调研结论：`docs/datasource/enhancement/2026-04-27-multi-source-enhancement-research.md`
- **权威落地计划（实施时唯一参照）**：`docs/datasource/enhancement/2026-04-27-p0-implementation-plan.md`

## 受影响 / 需回写的文档

- `docs/datasource/data-source-registry.md`：落地完成后追加新 provider / 字段维度章节。
- `docs/datasource/eastmoney-datasource-api.md`：落地完成后回写 `ulist.np/get` 实测状态与 `UPDATE_DATE` 警告。

## 强制约束

- **qh 验真必须在 `ssh qh` 的 `q_hunter_app` 容器内重新执行**；本地 / ali / 阿里云结果不具有当前参考价值。
- 落地完成后须回写 `data-source-registry.md` 与 `eastmoney-datasource-api.md`。
- 所有新登记字段初版统一 `hard_filter_ready=False`；硬过滤化为独立后续动作。
