"""Pure-stdlib OpenAI-compatible LLM client (DeepSeek API & local DeepSeek 1214 switchable)
with thread-safe token-bucket rate limiting, retries, and an offline Mock client for 50-way stress tests.
"""
from __future__ import annotations

import json
import os
import random
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass
class LLMResponse:
    content: str
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    latency_ms: float
    model: str
    status: str = "ok"
    error_msg: str = ""
    usage_source: str = "api"
    session_id: str = ""


class RateLimiter:
    """Thread-safe token-bucket rate limiter for 50-way concurrent API calls."""

    def __init__(self, rps: float) -> None:
        self.rps = max(0.1, float(rps))
        self.capacity = max(1.0, self.rps)
        self.tokens = self.capacity
        self.last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self.last
                self.last = now
                self.tokens = min(self.capacity, self.tokens + elapsed * self.rps)
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                wait_sec = (1.0 - self.tokens) / self.rps
            time.sleep(min(wait_sec, 0.25))


class OpenAICompatClient:
    """Zero-dependency HTTP client for DeepSeek API and local OpenAI-compatible DeepSeek 1214."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        timeout_sec: int = 90,
        temperature: float = 0.1,
        max_tokens: int = 3072,
        response_format_json: bool = True,
        rps: float = 25.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 1.5,
        verify_ssl: bool = True,
        bypass_proxy: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_sec = timeout_sec
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.response_format_json = response_format_json
        self.limiter = RateLimiter(rps)
        self.max_retries = max_retries
        self.retry_backoff_sec = retry_backoff_sec
        self.verify_ssl = bool(verify_ssl)
        self.bypass_proxy = bool(bypass_proxy)

    @classmethod
    def from_config(cls, config: dict[str, Any], use_preset: str | None = None) -> "OpenAICompatClient":
        prov = dict(config["provider"])
        if use_preset and use_preset in config:
            prov.update(config[use_preset])
        conc = config.get("concurrency", {})
        key_env = prov.get("api_key_env", "DEEPSEEK_API_KEY")
        api_key = os.environ.get(key_env, "") or prov.get("api_key", "")
        if not api_key:
            raise RuntimeError(
                f"缺少 API Key：请先设置环境变量 {key_env}（或在本地 config.json 中填写 api_key）"
            )
        return cls(
            base_url=prov["base_url"],
            model=prov["model"],
            api_key=api_key,
            timeout_sec=int(prov.get("timeout_sec", 90)),
            temperature=float(prov.get("temperature", 0.1)),
            max_tokens=int(prov.get("max_tokens", 3072)),
            response_format_json=bool(prov.get("response_format_json", True)),
            rps=float(conc.get("requests_per_second", 25.0)),
            max_retries=int(conc.get("max_retries", 3)),
            retry_backoff_sec=float(conc.get("retry_backoff_sec", 1.5)),
            verify_ssl=bool(prov.get("verify_ssl", True)),
            bypass_proxy=bool(prov.get("bypass_proxy", False)),
        )

    def _open(self, req: urllib.request.Request):
        ctx = None if self.verify_ssl else ssl._create_unverified_context()
        if self.bypass_proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ctx),
            )
            return opener.open(req, timeout=self.timeout_sec)
        if ctx is not None:
            return urllib.request.urlopen(req, timeout=self.timeout_sec, context=ctx)
        return urllib.request.urlopen(req, timeout=self.timeout_sec)

    def chat(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if self.response_format_json:
            payload["response_format"] = {"type": "json_object"}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        last_err = ""
        last_status = "error"
        for attempt in range(self.max_retries + 1):
            self.limiter.acquire()
            t0 = time.perf_counter()
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with self._open(req) as resp:
                    raw = resp.read().decode("utf-8")
                latency_ms = (time.perf_counter() - t0) * 1000.0
                data = json.loads(raw)
                content = data["choices"][0]["message"]["content"]
                usage = data.get("usage", {}) or {}
                prompt_toks = int(usage.get("prompt_tokens", 0))
                completion_toks = int(usage.get("completion_tokens", 0))
                # DeepSeek reports prompt_cache_hit_tokens OR prompt_tokens_details.cached_tokens
                cached_toks = int(
                    usage.get("prompt_cache_hit_tokens")
                    or (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
                )
                return LLMResponse(
                    content=content,
                    prompt_tokens=prompt_toks,
                    cached_tokens=cached_toks,
                    completion_tokens=completion_toks,
                    latency_ms=latency_ms,
                    model=data.get("model", self.model),
                    status="ok",
                )
            except urllib.error.HTTPError as e:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                detail = ""
                try:
                    detail = e.read().decode("utf-8", errors="replace")[:300]
                except Exception:
                    pass
                last_err = f"HTTP {e.code}: {detail}"
                last_status = "rate_limited" if e.code == 429 else "error"
                if e.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    sleep_s = self.retry_backoff_sec * (2 ** attempt) + random.uniform(0.05, 0.4)
                    time.sleep(sleep_s)
                    continue
                return LLMResponse("", 0, 0, 0, latency_ms, self.model, last_status, last_err)
            except Exception as e:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                last_err = f"{type(e).__name__}: {e}"
                last_status = "timeout" if "timed out" in last_err.lower() else "error"
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff_sec * (2 ** attempt))
                    continue
                return LLMResponse("", 0, 0, 0, latency_ms, self.model, last_status, last_err)

        return LLMResponse("", 0, 0, 0, 0.0, self.model, last_status, last_err)


class MockLLMClient:
    """Offline deterministic mock client simulating 50-way DeepSeek latency, caching & edge cases."""

    def __init__(self, latency_ms: float = 40.0) -> None:
        self.model = "mock-deepseek-chat"
        self.latency_ms = latency_ms
        self._counter = 0
        self._lock = threading.Lock()

    def chat(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        t0 = time.perf_counter()
        time.sleep(self.latency_ms / 1000.0)
        with self._lock:
            self._counter += 1
            idx = self._counter

        # Extract a real verbatim quote from the prompt so Hook 1 evidence grounding succeeds
        quote = ""
        for line in user_prompt.splitlines():
            s = line.strip()
            if len(s) >= 25 and not s.startswith("===") and not s.startswith("文章标题"):
                quote = s[:120]
                break

        # Cycle realistic outcomes: valid DSL factors + occasional E_UNKNOWN_OP + occasional E_BAD_PARAM
        win = 10 + (idx % 50)
        factors: list[dict[str, Any]] = [
            {
                "name_cn": f"合成测试动量因子_{idx}",
                "name_en": f"Mock Momentum {idx}",
                "category": "技术因子",
                "subcategory": "动量",
                "data_source": "后复权日频行情 (close)",
                "frequency": "月频",
                "coverage": "全A 约5,400只",
                "history_start": "2015-01-01",
                "definition": f"过去 {win} 个交易日的累计收益率动量指标。",
                "calc_logic": f"取收盘价与 {win} 日前收盘价之比减 1。",
                "formula_expr": f"close / delay(close, {win}) - 1",
                "formula_latex": f"MOM_{{{win}}} = \\frac{{P_t}}{{P_{{t-{win}}}}} - 1",
                "logic_notes": "衡量短期至中期价格趋势延续效应。",
                "application": "横截面选股 / 动量风格暴露",
                "cautions": "需使用后复权价格，注意短期反转切换。",
                "axis": "trading_day",
                "definition_page": 1,
                "definition_quote": quote,
                "result_quote": "",
                "reported_metric": "",
                "reported_value": "",
            }
        ]
        # Every 10th doc emits an unregistered operator to exercise Hook 2 Operator Gap pipeline
        if idx % 10 == 0:
            factors.append(
                {
                    "name_cn": f"偏度测试因子_{idx}",
                    "name_en": f"Skewness Factor {idx}",
                    "category": "风险因子",
                    "subcategory": "高阶矩",
                    "data_source": "日频收益率 (returns)",
                    "frequency": "月频",
                    "coverage": "全A",
                    "history_start": "2015-01-01",
                    "definition": "过去 20 日收益率偏度。",
                    "calc_logic": "对过去 20 日收益率计算三阶中心矩偏度。",
                    "formula_expr": "ts_skew(returns, 20)",
                    "formula_latex": "Skew_{20}(r)",
                    "logic_notes": "彩票型股票高偏度往往伴随低预期收益。",
                    "application": "尾部风险规避",
                    "cautions": "需要新增 ts_skew 算子。",
                    "axis": "trading_day",
                    "definition_page": 1,
                    "definition_quote": quote,
                    "result_quote": "",
                    "reported_metric": "",
                    "reported_value": "",
                }
            )

        payload = {
            "article_relevant": True,
            "article_summary": f"Mock extraction summary #{idx}",
            "factors": factors,
            "blocked_candidates": [],
        }
        content = json.dumps(payload, ensure_ascii=False)
        prompt_toks = max(600, len(system_prompt + user_prompt) // 4)
        cached_toks = int(len(system_prompt) // 4)
        comp_toks = max(180, len(content) // 4)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LLMResponse(
            content=content,
            usage_source="mock",
            prompt_tokens=prompt_toks,
            cached_tokens=cached_toks,
            completion_tokens=comp_toks,
            latency_ms=elapsed_ms,
            model=self.model,
            status="ok",
        )


def parse_json_payload(raw_text: str) -> dict[str, Any]:
    """Robustly strip optional markdown fences and parse JSON object."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("LLM response root must be a JSON object")
    return obj
