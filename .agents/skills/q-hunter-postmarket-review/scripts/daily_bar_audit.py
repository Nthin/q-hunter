"""日常巡检与盘后 CLI 共用：核对目标会话 15:00 CST 日级决策的实际行情。"""


def assess_daily_bars(day, sid, profile, runtime, rows):
    from collections import Counter
    from math import isclose, isfinite

    started = runtime.get("run_started_at")
    legacy = "run_started_at" not in runtime
    matched = bool(
        day
        and profile.get("trade_date") == runtime.get("trade_date") == day
        and profile.get("session_id") == sid
        and profile.get("finished_at")
        and (legacy or (started and started == profile.get("started_at")))
    )
    counters = (profile.get("counters") or {}) if matched else {}
    requested, evaluated = (
        counters.get(k) for k in ("runtime_candidates", "evaluated_symbols")
    )
    missing = {
        r["symbol"]
        for r in (runtime.get("known_missing_dates_symbols") or [])
        if matched and day in (r.get("missing_trade_dates") or [])
    }
    bar_factors = {
        "gap",
        "turnover_rate",
        "ma_5",
        "ma_10",
        "ma_20",
        "amp_5",
        "ret_20",
        "hhv_20_prev",
        "rsi_14",
        "crowding_score",
    }
    counts, reasons, sources, examples, seen = (
        Counter(),
        Counter(),
        Counter(),
        [],
        set(),
    )
    total = incomplete_history = missing_turnover = 0
    paths_seen = after_sina = after_sina_used = 0

    def number(v):
        try:
            x = float(v)
            return x if not isinstance(v, bool) and isfinite(x) else None
        except (TypeError, ValueError):
            return None

    def equal(a, b):
        x, y = number(a), number(b)
        return (
            x is not None
            and y is not None
            and isclose(x, y, rel_tol=1e-9, abs_tol=1e-12)
        )

    for row in rows:
        total += 1
        symbol, bar = row["symbol"], row.get("bar") or {}
        fields = row.get("factors") or {}
        values = {k.split(":", 1)[0]: v for k, v in fields.items()}
        hunts = {s["strategy_code"]: s for s in (row.get("hunts") or [])}
        auction = hunts.get("opening_auction_continuation") or {}
        auction_evaluated = auction.get("status") in ("triggered", "not_triggered")
        issues = []
        if not symbol or symbol in seen:
            issues.append("日级证券缺失或重复")
        seen.add(symbol)
        same_run = bool(matched and started and bar.get("run_started_at") == started)
        if (
            (same_run or (legacy and not bar))
            and symbol in missing
            and (
                bar_factors.intersection(values)
                or auction_evaluated
                or bar.get("used_date")
            )
        ):
            issues.append("同票预载明确缺目标日，日级决策却使用当日行情")
        status = bar.get("status")
        current = status == "current"
        unavailable = status in (
            "no_bars",
            "target_absent",
            "date_unverified",
            "incomplete_ohlc",
        )
        used, prev = bar.get("used_date"), bar.get("used_prev_date")
        if bar and (bar.get("target_date") != day or used not in (None, day)):
            issues.append("策略输入日期与目标日不同")
        if (
            used is None
            and bar
            and (bar_factors.intersection(values) or auction_evaluated)
        ):
            issues.append("没有当日价柱却生成了日线因子或竞价判断")
        if current and (
            used != day
            or bar.get("source_last_date") != day
            or any((number(bar.get(k)) or 0) <= 0 for k in ("open", "close"))
        ):
            issues.append("当日行情日期或开收盘价不成立")
        if same_run and bar.get("expected_prev_date") != runtime.get(
            "expected_prev_date"
        ):
            issues.append("逐票昨收日期与同批交易日历不一致")
        if (
            current
            and bar.get("turnover_rate") is not None
            and (
                number(bar["turnover_rate"]) is None or number(bar["turnover_rate"]) < 0
            )
        ):
            issues.append("当日换手率原值无效")
        if unavailable and (
            any(
                bar.get(k) is not None
                for k in (
                    "used_date",
                    "used_prev_date",
                    "open",
                    "close",
                    "prev_close",
                    "turnover_rate",
                )
            )
            or (
                status == "target_absent"
                and not (
                    isinstance(bar.get("source_last_date"), str)
                    and "" < bar["source_last_date"] < day
                )
            )
        ):
            issues.append("未交付价柱却留有生效日期或价量")
        if prev and (
            not isinstance(prev, str)
            or prev >= day
            or prev != bar.get("expected_prev_date")
            or (number(bar.get("prev_close")) or 0) <= 0
        ):
            issues.append("昨收没有对应的相邻交易日")
        if bar and not prev and bar.get("prev_close") is not None:
            issues.append("无相邻交易日却有昨收")

        delivery = bar.get("delivery") or {}
        rechecked = same_run and delivery.get("path") == "closing_prefix_after_sina"
        if same_run and delivery.get("path"):
            paths_seen += 1
            after_sina += int(rechecked)
        if current and same_run:
            sources[delivery.get("price_source") or "unknown"] += 1
        if (
            delivery.get("price_source") == "tencent_close"
            or delivery.get("turnover_source") == "tencent_close"
        ):
            from datetime import datetime

            quote = delivery.get("tencent") or {}
            try:
                stamp = datetime.fromisoformat(quote.get("exchange_time"))
                valid = stamp.date().isoformat() == day and stamp.hour >= 15
            except (ValueError, TypeError):
                valid = False
            if not valid or quote.get("status") != "valid_close" or not current:
                issues.append("收盘备源缺当日交易所收盘见证")
            if delivery.get("price_source") == "tencent_close":
                raw_prev = number(quote.get("raw_prev_close"))
                hist_prev = number(bar.get("prev_close"))
                if (
                    not prev
                    or delivery.get("primary_last_date") != prev
                    or not raw_prev
                    or not hist_prev
                    or not all(
                        equal(
                            number(quote.get("raw_" + k)) / raw_prev
                            if number(quote.get("raw_" + k)) is not None
                            else None,
                            number(bar.get(k)) / hist_prev
                            if number(bar.get(k)) is not None
                            else None,
                        )
                        for k in ("open", "close")
                    )
                ):
                    issues.append("收盘备源原价与策略实际使用的跳空或收盘涨跌不一致")
            if delivery.get("turnover_source") == "tencent_close" and not equal(
                bar.get("turnover_rate"), quote.get("raw_turnover_rate")
            ):
                issues.append("收盘备源换手与策略输入不一致")

        checked = bar.get("factor_status")
        if isinstance(checked, dict):
            op, close = number(bar.get("open")), number(bar.get("prev_close"))
            gap = (
                (op - close) / close
                if prev and op is not None and close is not None and close > 0
                else None
            )
            for key, expected in (
                ("gap", gap),
                ("turnover_rate", bar.get("turnover_rate")),
            ):
                if (
                    key not in checked
                    and key not in values
                    and not (key == "gap" and auction)
                ):
                    continue  # 当前组没有调用该因子。
                if expected is None:
                    if checked.get(key) != "missing_data" or key in values:
                        issues.append(key + " 缺原值却未按缺数处理")
                elif checked.get(key) != "ok" or not equal(values.get(key), expected):
                    issues.append(key + " 与实际输入重算不符")
            if auction and (
                (gap is None and auction.get("status") != "missing_data")
                or (
                    gap is not None
                    and (
                        not auction_evaluated
                        or not equal((auction.get("detail") or {}).get("gap"), gap)
                    )
                )
            ):
                issues.append("竞价策略的状态或跳空与实算不符")
        complete = (
            same_run
            and (current or unavailable)
            and isinstance(checked, dict)
            and {
                "source_last_date",
                "used_date",
                "expected_prev_date",
                "used_prev_date",
                "open",
                "close",
                "prev_close",
                "turnover_rate",
            }.issubset(bar)
        )
        if same_run and runtime.get("target_closed") is True:
            issues.append("已证休市却有日级评估")
        if issues:
            counts["violations"] += 1
            reasons.update(set(issues))
            if len(examples) < 5:
                examples.append(
                    {
                        "symbol": symbol,
                        "source_last_date": bar.get("source_last_date"),
                        "used_date": used,
                        "gap": values.get("gap"),
                        "issues": issues,
                    }
                )
        elif not complete:
            counts["unknown"] += 1
        elif current:
            counts["current"] += 1
            if rechecked and delivery.get("price_source") == "tencent_close":
                after_sina_used += 1
            incomplete_history += int(prev is None)
            missing_turnover += int(bar.get("turnover_rate") is None)
        else:
            counts["withheld"] += 1
            reasons[status] += 1

    closed = matched and runtime.get("target_closed") is True
    denominator_ok = (
        matched
        and type(requested) is int
        and type(evaluated) is int
        and evaluated == total
        and (requested == total or closed and total == 0)
    )
    if counts["violations"]:
        verdict = "FAIL"
    elif not denominator_ok or counts["unknown"]:
        verdict = "UNKNOWN"
    elif total == 0:
        verdict = "SKIP"
    elif counts["withheld"] or incomplete_history or missing_turnover:
        verdict = "PARTIAL"
    else:
        verdict = "PASS"
    # 命中是取数阶段的决定，采用须在同一批逐票决策中核实；旧版无计数不是零次。
    expected = counters.get("daily_bars_closing_prefix_after_sina")
    paths_complete = bool(denominator_ok and total and paths_seen == total)
    if not paths_complete or type(expected) is not int or counts["unknown"]:
        recheck_status = "unknown"
    elif expected != after_sina:
        recheck_status = "mismatch"
    elif not after_sina:
        recheck_status = "not_hit"
    elif after_sina_used != after_sina:
        recheck_status = "partial"
    else:
        recheck_status = "verified"
    return {
        "status": verdict,
        "closing_recheck": {
            "status": recheck_status,
            "reported": expected,
            "decision_paths": after_sina if paths_complete else None,
            "verified_tencent_prices": after_sina_used if paths_complete else None,
        },
        "trade_date": day,
        "session_id": sid,
        "matched_run": matched,
        "finished_at": profile.get("finished_at") if matched else None,
        "candidates": requested,
        "evaluated": evaluated,
        "daily_rows": total,
        **{k: counts[k] for k in ("current", "withheld", "unknown", "violations")},
        "zero_current_coverage": bool(
            total and denominator_ok and counts["withheld"] == total
        ),
        "current_price_sources": dict(sources),
        "current_without_prev": incomplete_history,
        "current_without_turnover": missing_turnover,
        "reason_counts": dict(reasons),
        "examples": examples,
    }
