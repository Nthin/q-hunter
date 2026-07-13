# StockDB 每日自动更新

`start_gm_api_bridge.bat` 启动时会创建或刷新 Windows 计划任务 `QHunter StockDB Daily Update`，每天 05:00 调用同一脚本的 `--stockdb-update` 分支。

自动更新流程：

1. 仅停止 `stockdb.exe`，不停止 gmtrade bridge 或 gm-api agent。
2. 执行 `C:\Users\Xuefe\Downloads\stockdb\数据更新.exe` 并等待完成。
3. 再次启动 `stockdb.exe`，等待 7899 端口可用。
4. 更新失败时仍启动 StockDB；若接口不兼容，按最新上游接口重新适配。

计划任务固定调用 `C:\Users\Xuefe\Downloads\gmtrade_bridge\scripts\start_gm_api_bridge.bat --stockdb-update`，不受 Startup 文件夹路径中的空格影响。注册失败不会阻断 bridge 启动，错误记录在 `gmtrade_bridge\logs\startup.log`。

## 批量接口超时

- bridge：`STOCKDB_BATCH_TOTAL_TIMEOUT_SECONDS` 默认 20 秒，超时立即返回 `timed_out=true` 并取消未完成任务。
- q-hunter：`STOCKDB_BATCH_TIMEOUT` 默认 25 秒，需大于 bridge 总超时。

## 官方 SDK 评估

上游 `pybao/stockdb.pyd` 与 `stock_sdk.py` 只允许在独立 Python 进程验证，禁止加载进交易 bridge。默认生产路径仍为 bridge HTTP 批量接口。
