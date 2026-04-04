"""LLM 事件评分服务（OpenAI 兼容协议）。

通过 OpenAI SDK 调用 LLM 对 A 股公告进行精细情感评分和风险标记。
兼容 OpenAI / OpenRouter / DeepSeek / 通义千问等 OpenAI 兼容 API。
"""
from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("data.llm_scorer")

_SYSTEM_PROMPT = """\
你是一位资深的 A 股公告分析专家。你的任务是分析上市公司公告标题，输出结构化的情感评分和风险标记。

评分规则：
- score：浮点数，范围 -1.0 到 1.0
  - 强正面（重大利好：大额增持、超预期业绩、重大合同中标）→ 0.6 ~ 1.0
  - 弱正面（常规利好：小额回购、一般合同、分红派息）→ 0.2 ~ 0.5
  - 中性（日常公告：年报披露、股东大会通知、章程修订）→ -0.1 ~ 0.1
  - 弱负面（潜在风险：小额减持、一般诉讼、担保）→ -0.5 ~ -0.2
  - 强负面（重大利空：立案调查、大额亏损、退市警告、处罚）→ -1.0 ~ -0.6

- risk_flag：布尔值，当公告涉及以下情形时为 true：
  - 证监会/交易所立案调查、行政处罚
  - ST/*ST 相关（风险警示、撤销风险警示）
  - 退市/暂停上市/终止上市
  - 重大违规、财务造假
  - 控股股东被司法冻结/强制执行
  其他情况为 false

你必须且只能输出一个 JSON 对象，不要输出任何其他文字：
{"score": <float>, "risk_flag": <bool>, "reasoning": "<一句话理由>"}"""

_USER_TEMPLATE = """\
股票代码：{symbol}
公告标题：{title}
关键词预分类：{event_type}

请分析并输出 JSON。"""

_BATCH_SYSTEM_PROMPT = """\
你是一位资深的 A 股公告分析专家。你的任务是分析多条上市公司公告标题，输出结构化的情感评分和风险标记。

评分规则：
- score：浮点数，范围 -1.0 到 1.0
  - 强正面（重大利好：大额增持、超预期业绩、重大合同中标）→ 0.6 ~ 1.0
  - 弱正面（常规利好：小额回购、一般合同、分红派息）→ 0.2 ~ 0.5
  - 中性（日常公告：年报披露、股东大会通知、章程修订）→ -0.1 ~ 0.1
  - 弱负面（潜在风险：小额减持、一般诉讼、担保）→ -0.5 ~ -0.2
  - 强负面（重大利空：立案调查、大额亏损、退市警告、处罚）→ -1.0 ~ -0.6

- risk_flag：布尔值，当公告涉及以下情形时为 true：
  - 证监会/交易所立案调查、行政处罚
  - ST/*ST 相关（风险警示、撤销风险警示）
  - 退市/暂停上市/终止上市
  - 重大违规、财务造假
  - 控股股东被司法冻结/强制执行
  其他情况为 false

你必须且只能输出一个 JSON 数组，不要输出任何其他文字。
数组中每个对象格式为：{"index": <int>, "score": <float>, "risk_flag": <bool>, "reasoning": "<一句话理由>"}"""

_BATCH_USER_TEMPLATE = """\
请分析以下公告列表并输出 JSON 数组：
{items_json}
"""


class LLMEventScorer:
    """基于 OpenAI 兼容协议的 LLM 事件评分器。"""

    def __init__(self) -> None:
        self._client = None

    def _get_client(self):
        if self._client is not None:
            return self._client
        from app.core.config import settings
        if not settings.llm_enabled:
            return None
        from openai import OpenAI
        kwargs: dict[str, Any] = {
            "api_key": settings.llm_api_key,
            "timeout": settings.llm_timeout,
        }
        if settings.llm_base_url:
            kwargs["base_url"] = settings.llm_base_url
        self._client = OpenAI(**kwargs)
        return self._client

    def score(
            self,
            symbol: str,
            title: str,
            event_type: str,
    ) -> dict[str, Any] | None:
        """调用 LLM 对单条公告评分。

        返回 {"score": float, "risk_flag": bool, "reasoning": str, "model": str}
        失败或未启用时返回 None。
        """
        batch_result = self.score_batch([
            {
                "index": 0,
                "symbol": symbol,
                "title": title,
                "event_type": event_type,
            }
        ])
        return batch_result.get(0)

    def score_batch(self, events: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        """调用 LLM 对多条公告批量评分。

        参数 events 每项至少包含：
        - index: 可映射键（建议 int）
        - symbol/title/event_type

        返回：{index: {"score": float, "risk_flag": bool, "reasoning": str, "model": str}}
        失败或未启用时返回空字典。
        """
        if not events:
            return {}

        client = self._get_client()
        if client is None:
            return {}

        from app.core.config import settings

        request_items: list[dict[str, Any]] = []
        for idx, item in enumerate(events):
            request_items.append({
                "index": item.get("index", idx),
                "symbol": item.get("symbol", ""),
                "title": item.get("title", ""),
                "event_type": item.get("event_type", ""),
            })

        user_msg = _BATCH_USER_TEMPLATE.format(
            items_json=json.dumps(request_items, ensure_ascii=False),
        )

        try:
            response = client.chat.completions.create(
                model=settings.llm_model,
                messages=[
                    {"role": "system", "content": _BATCH_SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                temperature=settings.llm_temperature,
                max_completion_tokens=settings.llm_max_tokens,
            )
            raw_text = response.choices[0].message.content or ""
            parsed = self._parse_batch_response(raw_text)
            for item in parsed.values():
                item["model"] = settings.llm_model
                item["raw_response"] = raw_text
            return parsed
        except Exception:
            logger.warning("LLM 批量评分调用失败 | count=%d", len(events), exc_info=True)
            return {}

    @staticmethod
    def _parse_response(raw: str) -> dict[str, Any] | None:
        """从 LLM 响应中提取 JSON。"""
        text = raw.strip()
        # 处理 markdown code block
        if text.startswith("```"):
            lines = text.split("\n")
            json_lines = [l for l in lines if not l.startswith("```")]
            text = "\n".join(json_lines).strip()

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # 尝试从文本中提取 JSON
            import re
            match = re.search(r'\{[^}]+\}', text, re.DOTALL)
            if match:
                try:
                    data = json.loads(match.group())
                except json.JSONDecodeError:
                    logger.warning("LLM 响应 JSON 解析失败: %s", text[:200])
                    return None
            else:
                logger.warning("LLM 响应中无 JSON: %s", text[:200])
                return None

        score = data.get("score")
        if score is None or not isinstance(score, (int, float)):
            return None
        score = max(-1.0, min(1.0, float(score)))

        risk_flag = bool(data.get("risk_flag", False))
        reasoning = str(data.get("reasoning", ""))

        return {
            "score": score,
            "risk_flag": risk_flag,
            "reasoning": reasoning,
        }

    @staticmethod
    def _parse_batch_response(raw: str) -> dict[int, dict[str, Any]]:
        """从 LLM 响应中提取批量 JSON 数组。"""
        text = raw.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            json_lines = [l for l in lines if not l.startswith("```")]
            text = "\n".join(json_lines).strip()

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            import re
            match = re.search(r'\[[\s\S]*\]', text)
            if not match:
                logger.warning("LLM 批量响应中无 JSON 数组: %s", text[:200])
                return {}
            try:
                data = json.loads(match.group())
            except json.JSONDecodeError:
                logger.warning("LLM 批量响应 JSON 解析失败: %s", text[:200])
                return {}

        if isinstance(data, dict):
            data = data.get("results", [])
        if not isinstance(data, list):
            return {}

        result: dict[int, dict[str, Any]] = {}
        for item in data:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            score = item.get("score")
            if not isinstance(index, int) or not isinstance(score, (int, float)):
                continue
            result[index] = {
                "score": max(-1.0, min(1.0, float(score))),
                "risk_flag": bool(item.get("risk_flag", False)),
                "reasoning": str(item.get("reasoning", "")),
            }
        return result
