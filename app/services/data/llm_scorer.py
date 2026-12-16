"""LLM 事件评分服务（OpenAI 兼容协议）。

通过 OpenAI SDK 调用 LLM 对 A 股公告进行精细情感评分和风险标记。
兼容 OpenAI / OpenRouter / DeepSeek / 通义千问等 OpenAI 兼容 API。
"""

from __future__ import annotations

import json
import logging
import re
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
数组中每个对象格式为：{"index": <int>, "score": <float>, "risk_flag": <bool>, "reasoning": "<不超过20字的一句话理由>"}"""

_BATCH_USER_TEMPLATE = """\
请分析以下公告列表并输出 JSON 数组：
{items_json}
严格只输出 JSON 数组，不要补充说明。
"""

_JSON_BLOCK_PATTERN = re.compile(r"```(?:json)?\s*([\s\S]*?)```")


def _preview_text(text: str, limit: int = 200) -> str:
    return text[:limit].replace("\n", "\\n")


def _extract_balanced_json_segments(text: str, opener: str, closer: str) -> list[str]:
    segments: list[str] = []
    depth = 0
    start: int | None = None
    in_string = False
    escape = False

    for idx, char in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue

        if char == '"':
            in_string = True
            continue

        if char == opener:
            if depth == 0:
                start = idx
            depth += 1
            continue

        if char == closer and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                segments.append(text[start : idx + 1])
                start = None

    return segments


def _parse_risk_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "y"}:
            return True
        if normalized in {"false", "0", "no", "n", ""}:
            return False
    return False


class AuthenticationRejectedBatch(dict[int, dict[str, Any]]):
    """HTTP 401，仍满足评分失败返回空映射的契约；不在共享 scorer 上存上次错误。"""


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
        batch_result = self.score_batch(
            [
                {
                    "index": 0,
                    "symbol": symbol,
                    "title": title,
                    "event_type": event_type,
                }
            ]
        )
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

        # gpt-5 系列 / gpt-chat-latest 上游只接受默认 temperature=1，传其它值会被 400 拒绝
        # （OpenAI 兼容协议模型兼容层：仅对明确不支持自定义 temperature 的模型跳过）
        model_lower = (settings.llm_model or "").lower()
        model_supports_temperature = not (
            model_lower.startswith("gpt-5") or model_lower.endswith("gpt-chat-latest")
        )

        request_items: list[dict[str, Any]] = []
        for idx, item in enumerate(events):
            request_items.append(
                {
                    "index": item.get("index", idx),
                    "symbol": item.get("symbol", ""),
                    "title": item.get("title", ""),
                    "event_type": item.get("event_type", ""),
                }
            )

        user_msg = _BATCH_USER_TEMPLATE.format(
            items_json=json.dumps(request_items, ensure_ascii=False),
        )
        max_completion_tokens = min(
            max(settings.llm_max_tokens, 256 + 72 * len(request_items)), 4096
        )

        try:
            kwargs: dict[str, Any] = {
                "model": settings.llm_model,
                "messages": [
                    {"role": "system", "content": _BATCH_SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                "max_completion_tokens": max_completion_tokens,
            }
            if model_supports_temperature:
                kwargs["temperature"] = settings.llm_temperature
            response = client.chat.completions.create(**kwargs)
            raw_text = response.choices[0].message.content or ""
            parsed = self._parse_batch_response(raw_text)
            for item in parsed.values():
                item["model"] = settings.llm_model
                item["raw_response"] = raw_text
            return parsed
        except Exception as exc:
            if getattr(exc, "status_code", None) == 401:
                # SDK 的异常正文可能包含密钥片段，不记录响应、请求头或堆栈。
                logger.warning(
                    "LLM 批量评分认证失败 | http_status=401 count=%d", len(events)
                )
                return AuthenticationRejectedBatch()
            logger.warning(
                "LLM 批量评分调用失败 | model=%s count=%d max_completion_tokens=%d",
                settings.llm_model,
                len(events),
                max_completion_tokens,
                exc_info=True,
            )
            return {}

    @staticmethod
    def _strip_code_block(raw: str) -> str:
        text = raw.strip()
        if not text.startswith("```"):
            return text

        blocks = [
            block.strip()
            for block in _JSON_BLOCK_PATTERN.findall(text)
            if block.strip()
        ]
        if blocks:
            return blocks[0]

        lines = text.split("\n")
        json_lines = [line for line in lines if not line.startswith("```")]
        return "\n".join(json_lines).strip()

    @staticmethod
    def _json_candidates(raw: str) -> list[str]:
        candidates: list[str] = []

        def _append(candidate: str) -> None:
            candidate = candidate.strip()
            if candidate and candidate not in candidates:
                candidates.append(candidate)

        text = raw.strip()
        _append(text)

        stripped = LLMEventScorer._strip_code_block(text)
        _append(stripped)

        for candidate in _extract_balanced_json_segments(stripped, "[", "]"):
            _append(candidate)
        for candidate in _extract_balanced_json_segments(stripped, "{", "}"):
            _append(candidate)

        return candidates

    @staticmethod
    def _load_json_candidate(raw: str) -> Any | None:
        for candidate in LLMEventScorer._json_candidates(raw):
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
        return None

    @staticmethod
    def _normalize_batch_payload(data: Any) -> list[Any] | None:
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if isinstance(data.get("results"), list):
                return data["results"]
            if isinstance(data.get("data"), list):
                return data["data"]
            if isinstance(data.get("items"), list):
                return data["items"]
            if {"index", "score"}.issubset(data.keys()):
                return [data]
        return None

    @staticmethod
    def _parse_response(raw: str) -> dict[str, Any] | None:
        """从 LLM 响应中提取 JSON。"""
        data = LLMEventScorer._load_json_candidate(raw)
        if data is None:
            logger.warning(
                "LLM 响应中无 JSON | raw_len=%d preview=%s",
                len(raw),
                _preview_text(raw),
            )
            return None
        if not isinstance(data, dict):
            logger.warning(
                "LLM 响应 JSON 类型错误 | type=%s preview=%s",
                type(data).__name__,
                _preview_text(raw),
            )
            return None

        score = data.get("score")
        if score is None or not isinstance(score, (int, float)):
            return None
        score = max(-1.0, min(1.0, float(score)))

        risk_flag = _parse_risk_flag(data.get("risk_flag", False))
        reasoning = str(data.get("reasoning", ""))

        return {
            "score": score,
            "risk_flag": risk_flag,
            "reasoning": reasoning,
        }

    @staticmethod
    def _parse_batch_response(raw: str) -> dict[int, dict[str, Any]]:
        """从 LLM 响应中提取批量 JSON 数组。"""
        data = LLMEventScorer._load_json_candidate(raw)
        if data is None:
            logger.warning(
                "LLM 批量响应中无可解析 JSON | raw_len=%d preview=%s",
                len(raw),
                _preview_text(raw),
            )
            return {}

        normalized = LLMEventScorer._normalize_batch_payload(data)
        if normalized is None:
            logger.warning(
                "LLM 批量响应 JSON 类型不符合预期 | type=%s raw_len=%d preview=%s",
                type(data).__name__,
                len(raw),
                _preview_text(raw),
            )
            return {}

        result: dict[int, dict[str, Any]] = {}
        for item in normalized:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            score = item.get("score")
            if not isinstance(index, int) or not isinstance(score, (int, float)):
                continue
            result[index] = {
                "score": max(-1.0, min(1.0, float(score))),
                "risk_flag": _parse_risk_flag(item.get("risk_flag", False)),
                "reasoning": str(item.get("reasoning", "")),
            }

        if not result:
            logger.warning(
                "LLM 批量响应缺少有效评分项 | item_count=%d raw_len=%d preview=%s",
                len(normalized),
                len(raw),
                _preview_text(raw),
            )
        return result
