"""Minimal OpenAI-compatible chat client.

Deliberately dependency-free (``urllib`` only) and fully configurable, because
the gateway reachable from a developer machine is not necessarily the one used
in CI.  The client never reads a credential from anywhere but the environment.

``selftest`` is the first thing to run when the endpoint looks wrong: it prints
the raw status line and body instead of raising, so a misrouted gateway is
visible immediately rather than surfacing later as a JSON parse error.
"""
from __future__ import annotations

import contextlib
import io
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from eval_suite.core import config
from eval_suite.core.config import LLMConfig, JudgeModel


class LLMError(RuntimeError):
    """Raised when a request cannot be completed after every retry."""


#: 传输层事件钩子（每次 HTTP 尝试一条）。
#:
#: 为什么需要它：评委单次调用可以合法地跑几分钟（推理型模型在一份完整评分包上
#: 超过 300s 是常态），而 ``chat`` 内部重试 3 次 × 300s 期间**一行日志都没有**。
#: 终端上只看到"调用开始"然后十几分钟不动，读起来就是卡死。这里把「第几次、
#: 等了多少秒、为什么失败、多久后重试」抛出去，由 CLI 决定怎么打印与落盘。
#: 保持成普通回调而不是在这里 import 日志模块，是为了让本模块继续零依赖、
#: 可以在没有批次日录的地方单独调用。
EVENT_SINK: Callable[[str, dict[str, Any]], None] | None = None


def set_event_sink(sink: Callable[[str, dict[str, Any]], None] | None) -> None:
    """Install (or clear) the transport event sink."""
    global EVENT_SINK
    EVENT_SINK = sink


def _emit(kind: str, **fields: Any) -> None:
    """Fire one event;观测点自身出错绝不能反过来弄挂评测。"""
    sink = EVENT_SINK
    if sink is None:
        return
    try:
        sink(kind, fields)
    except Exception:  # noqa: BLE001 - 日志是旁路，失败即静默
        pass


#: 网关拒绝某个请求字段时的措辞并不统一。2026-11-06 实测 ``claude-opus-5-5`` 回的是
#: ``temperature: This model does not support setting temperature.``——旧白名单只认
#: ``not supported`` / ``deprecated`` 这几个字面，于是漏判，J1 评委被整体判成
#: 「没有可用模型」、整批评测在最后一步中断。改成「字段名 + 拒绝措辞」两个条件都命中。
_REJECT_FIELD_MARKERS = (
    "deprecated",
    "not support",
    "unsupported",
    "no longer support",
    "not allowed",
    "does not allow",
    "cannot be set",
    "must not be set",
    "not accepted",
    "unknown field",
    "unexpected field",
    "unrecognized field",
)


def _field_rejected(text: str) -> bool:
    return any(marker in text for marker in _REJECT_FIELD_MARKERS)


def _fallback_payload_after_400(
    payload: dict[str, Any], body: str
) -> tuple[dict[str, Any] | None, str]:
    """Adapt one OpenAI-style payload for an Anthropic-native gateway route.

    The same model name is occasionally load-balanced to a backend that wants
    the system prompt in the top-level ``system`` field instead of the first
    message.  Retrying once in that shape is cheaper and safer than failing the
    whole judge slot.  We also drop a ``thinking`` field if the route rejects
    it outright; models that need it keep the normal payload.

    新版网关开始对部分模型（实测 ``claude-opus-5-5``）拒绝 ``temperature`` 并直接
    回 400。采样温度不是评分口径的一部分，拒绝它就按"该模型不支持该字段"处理：
    去掉后重试一次，让这一格照常出分，而不是整批 Judge 全挂。
    """
    text = body.lower()
    messages = payload.get("messages") or []
    if "system" not in payload and (
        "top-level 'system'" in text
        or "system message before the first" in text
        or "takes the initial system prompt" in text
    ):
        system = next(
            (m for m in messages if isinstance(m, dict) and m.get("role") == "system"),
            None,
        )
        if system is not None:
            adapted = dict(payload)
            adapted["system"] = str(system.get("content") or "")
            adapted["messages"] = [
                m for m in messages
                if not (isinstance(m, dict) and m.get("role") == "system")
            ]
            return adapted, "system→top-level"
    if "thinking" in payload and "thinking" in text and (
        "not supported" in text or "disabled" in text
    ):
        adapted = dict(payload)
        adapted.pop("thinking", None)
        return adapted, "drop-thinking"
    if "temperature" in payload and "temperature" in text and _field_rejected(text):
        adapted = dict(payload)
        adapted.pop("temperature", None)
        return adapted, "drop-temperature"
    return None, ""


@dataclass
class ModelProbe:
    model: str
    ok: bool
    detail: str = ""
    status: int | None = None


@dataclass
class JudgeBinding:
    """Which concrete model is answering for a judge, and how it was chosen."""

    judge_id: str
    family: str
    candidates: list[str]
    resolved: str = ""
    resolution: str = ""          # probe | assumed_primary | fallback_exhausted
    probes: list[ModelProbe] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "judge_id": self.judge_id,
            "family": self.family,
            "candidates": self.candidates,
            "resolved": self.resolved,
            "resolution": self.resolution,
            "probes": [{"model": p.model, "ok": p.ok, "detail": p.detail, "status": p.status}
                       for p in self.probes],
        }


class LLMClient:
    def __init__(self, config: LLMConfig | None = None) -> None:
        self.config = config or LLMConfig()
        self._resolved: dict[str, str] = {}
        #: 这个网关支不支持 SSE。``None`` = 还不知道；一旦某次请求被明确拒绝
        #: （4xx 且说明是 stream/sse），就记成 ``False``，后续调用**不再重试流式**。
        #: 为什么要记：评委调用点现在**强制**走流式（见 ``chat(stream=...)``），
        #: 若网关其实不支持，每次调用都要先挨一个 400 再回退——一批 180 次调用就是
        #: 180 次白跑的往返，而"每批都这么慢"是看不出原因的。
        self._stream_supported: bool | None = None
        #: 已经证实「这个模型不认 ``temperature``」的模型名。理由同
        #: ``_stream_supported``：不记住的话，每次评委调用都要先白挨一个 400
        #: 再重试一次——一批 180 次调用就是 180 个白跑的往返，而日志里只会
        #: 显示成"网关很慢"。2026-11-06 实测 ``claude-opus-5-5`` 就是这种。
        self._no_temperature: set[str] = set()

    # -- transport ---------------------------------------------------------

    def _require_gateway(self) -> None:
        """发起网络请求前确认已配置 Judge 网关。"""
        if not self.config.base_url.strip():
            raise LLMError(
                "未配置 Judge 网关。请设置 HARNESS_EVAL_BASE_URL，"
                "或在 harness_config.toml 的 [llm] base_url 中填写网关基础地址。"
                "配置后先运行 python -m eval_suite selftest；"
                "只想验证链路可加 --mock-judge。"
            )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        headers.update(self.config.extra_headers)
        return headers

    def _post(self, url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - surface transport errors verbatim
            raise LLMError(f"POST {url} failed: {type(exc).__name__}: {exc}") from exc

    def _post_stream(
        self, url: str, payload: dict[str, Any], idle_timeout: float, deadline: float,
        *, on_first_chunk: Callable[[float], None] | None = None,
    ) -> tuple[int, str, float | None]:
        """POST with SSE streaming; return ``(status, body, first_chunk_elapsed)``.

        A successful stream is rebuilt into the same JSON shape as a normal
        chat-completions reply, so ``chat`` keeps a single parsing path.  A
        stream that ends without ``[DONE]`` or ``finish_reason`` is treated as
        an interruption and raised -- that is the point of streaming here.
        """
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        started = time.perf_counter()
        first_chunk: float | None = None
        content_parts: list[str] = []
        usage: dict[str, Any] = {}
        finish_reason: str | None = None
        saw_done = False
        try:
            with urllib.request.urlopen(request, timeout=idle_timeout) as response:
                ctype = str(response.headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in ctype:
                    return (
                        response.status,
                        response.read().decode("utf-8", "replace"),
                        None,
                    )
                for raw in response:
                    if time.perf_counter() - started > deadline:
                        raise LLMError(
                            f"流式响应超过总时限 {deadline:.0f}s"
                            f"（已收到 {sum(len(p) for p in content_parts)} 字符）"
                        )
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or line.startswith(":") or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        saw_done = True
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if event.get("error"):
                        raise LLMError(
                            "流式错误: "
                            + json.dumps(event["error"], ensure_ascii=False)[:300]
                        )
                    if first_chunk is None:
                        first_chunk = time.perf_counter() - started
                        if on_first_chunk is not None:
                            on_first_chunk(first_chunk)
                    if isinstance(event.get("usage"), dict):
                        usage = event["usage"]
                    for choice in event.get("choices") or []:
                        if not isinstance(choice, dict):
                            continue
                        reason = choice.get("finish_reason")
                        if reason:
                            finish_reason = str(reason)
                        delta = choice.get("delta") or {}
                        piece = delta.get("content") if isinstance(delta, dict) else None
                        if piece:
                            content_parts.append(str(piece))
                if not saw_done and finish_reason is None:
                    raise LLMError(
                        "流式响应中断：连接提前结束，未收到 [DONE] 或 finish_reason"
                    )
                body = json.dumps(
                    {
                        "choices": [{
                            "index": 0,
                            "message": {
                                "content": "".join(content_parts),
                                "role": "assistant",
                            },
                            "finish_reason": finish_reason or "stop",
                        }],
                        "usage": usage,
                    },
                    ensure_ascii=False,
                )
                return response.status, body, first_chunk
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace"), None
        except LLMError:
            raise
        except TimeoutError as exc:
            raise LLMError(
                f"POST {url} stream idle timeout {idle_timeout:.0f}s: {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise LLMError(
                f"POST {url} stream failed: {type(exc).__name__}: {exc}"
            ) from exc

    def _get(self, url: str, timeout: float) -> tuple[int, str]:
        request = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            raise LLMError(f"GET {url} failed: {type(exc).__name__}: {exc}") from exc

    # -- chat --------------------------------------------------------------

    def chat(
        self,
        messages: Sequence[dict[str, str]],
        model: str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        timeout: float | None = None,
        tolerate_truncation: bool = False,
        stream: bool | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Return ``(content, raw_usage)``.  Raises :class:`LLMError` on failure.

        ``stream=False`` 走一次性读；``stream=True`` 走 SSE（``stream=None`` 取
        ``config.stream``，默认 True）。**评委调用点一律传 True**：单次评分包合法地
        跑几分钟，流式才能把"网关卡住"变成 ``stream_idle_timeout`` 秒级的失败重试，
        而不是干等整个 ``timeout``；同时也避免中间代理把长时间静默的连接掐掉。
        网关明确不支持流式时，本人自动回退成非流式（且只试一次，见
        ``_stream_supported``），不会让整批评分卡死。
        """
        self._require_gateway()
        payload: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
        }
        if model not in self._no_temperature:
            payload["temperature"] = (
                self.config.temperature if temperature is None else temperature
            )
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        # 按模型下发的额外字段（见 ``config.MODEL_EXTRA_BODY``）。现在只有
        # ``qwen3.8-max`` 的 ``thinking: disabled``：同一份评分包开思考 300s
        # 不返回，关掉 27.5s 返回。``model``/``messages`` 不允许被覆盖，否则
        # 一个配置错误就能把请求发到别的模型上，而且产物上看不出来。
        extra = config.extra_body_for(model)
        for key, value in extra.items():
            if key not in ("model", "messages"):
                payload[key] = value

        requested_stream = self.config.stream if stream is None else bool(stream)
        # 已经证实这个网关不支持流式时不再尝试：省掉每次调用一个白跑的 4xx 往返。
        use_stream = requested_stream and self._stream_supported is not False
        if use_stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}

        timeout = timeout or self.config.timeout_for(model)
        idle_timeout = (
            min(timeout, self.config.stream_idle_timeout) if use_stream else timeout
        )
        stream_deadline = (
            max(
                timeout * self.config.stream_deadline_multiplier,
                self.config.stream_min_deadline,
            )
            if use_stream else timeout
        )
        last_error = ""
        # ``while`` 而不是 ``for``：流式→非流式的"换传法"要能重来一次**且不花掉
        # 重试预算**（见下面的 ``attempt -= 1``）。用 ``for`` 时那次换法会吃掉一次
        # 重试，``max_retries=1`` 的调用就直接失败——而这与"模型没答出来"是两回事。
        attempt = 0
        while attempt < self.config.max_retries:
            attempt += 1
            started = time.perf_counter()
            _emit("attempt_start", model=model, attempt=attempt,
                  max_attempts=self.config.max_retries, timeout=idle_timeout,
                  total_timeout=(stream_deadline if use_stream else None))
            try:
                if use_stream:
                    status, body, _first_chunk = self._post_stream(
                        self.config.chat_url, payload, idle_timeout, stream_deadline,
                        on_first_chunk=lambda sec: _emit(
                            "attempt_first_chunk", model=model, attempt=attempt,
                            elapsed=round(sec, 1)),
                    )
                    if _first_chunk is not None:
                        # 真的收到了 SSE 事件流：这个网关支持流式，记下来。
                        self._stream_supported = True
                else:
                    status, body = self._post(self.config.chat_url, payload, timeout)
            except LLMError as exc:
                last_error = str(exc)
                wait = min(2 ** attempt, 8)
                _emit("attempt_fail", model=model, attempt=attempt,
                      elapsed=round(time.perf_counter() - started, 1),
                      error=last_error[:300], retry_after=wait)
                time.sleep(wait)
                continue

            if status == 200:
                try:
                    data = json.loads(body)
                except json.JSONDecodeError as exc:
                    wait = min(2 ** attempt, 8)
                    last_error = (
                        f"非 JSON 响应（body_len={len(body)}）: {exc}: {body[:200]}"
                    )
                    _emit("attempt_fail", model=model, attempt=attempt,
                          elapsed=round(time.perf_counter() - started, 1),
                          error=last_error[:300], retry_after=wait)
                    time.sleep(wait)
                    continue
                try:
                    choice = data["choices"][0]
                    content = choice["message"]["content"]
                except (KeyError, IndexError, TypeError) as exc:
                    wait = min(2 ** attempt, 8)
                    last_error = f"响应结构异常: {exc}: {body[:200]}"
                    _emit("attempt_fail", model=model, attempt=attempt,
                          elapsed=round(time.perf_counter() - started, 1),
                          error=last_error[:300], retry_after=wait)
                    time.sleep(wait)
                    continue
                if content is None:
                    wait = min(2 ** attempt, 8)
                    last_error = f"响应内容为空: {body[:200]}"
                    _emit("attempt_fail", model=model, attempt=attempt,
                          elapsed=round(time.perf_counter() - started, 1),
                          error=last_error[:300], retry_after=wait)
                    time.sleep(wait)
                    continue
                if choice.get("finish_reason") == "length" and not tolerate_truncation:
                    # Truncated by ``max_tokens``.  For a reasoning model this
                    # usually means the whole budget went to ``reasoning_content``
                    # and ``content`` is empty or half a JSON object; retrying at
                    # the same budget would fail the same way forever, and the
                    # failure surfaces downstream as an unparsable reply rather
                    # than as the budget problem it is.  Raise instead.
                    # ``tolerate_truncation`` is for the liveness probe, which
                    # deliberately asks for only a few tokens -- there, hitting
                    # the cap proves the model answered, not that it failed.
                    usage = data.get("usage") or {}
                    _emit("attempt_fail", model=model, attempt=attempt,
                          elapsed=round(time.perf_counter() - started, 1),
                          error="输出被 max_tokens 截断（finish_reason=length）",
                          retry_after=None)
                    raise LLMError(
                        f"model={model} 输出被 max_tokens 截断（finish_reason=length，"
                        f"completion_tokens={usage.get('completion_tokens')}，"
                        f"reasoning_tokens={(usage.get('completion_tokens_details') or {}).get('reasoning_tokens')}）；"
                        f"调大 config.JUDGE_MAX_TOKENS 后重试"
                    )
                usage = data.get("usage") or {}
                _emit("attempt_ok", model=model, attempt=attempt,
                      elapsed=round(time.perf_counter() - started, 1),
                      total_tokens=usage.get("total_tokens"),
                      prompt_tokens=usage.get("prompt_tokens"),
                      completion_tokens=usage.get("completion_tokens"))
                return content, usage

            # 4xx other than 429 will not succeed on retry.
            last_error = f"HTTP {status}: {body[:300]}"
            if use_stream and status in (400, 415, 422) and (
                "stream" in body.lower() or "sse" in body.lower()
            ):
                use_stream = False
                # 记在客户端上：本批后续调用直接走非流式，不再逐个白挨一次 4xx。
                self._stream_supported = False
                payload.pop("stream", None)
                payload.pop("stream_options", None)
                last_error = f"HTTP {status}: 流式不被支持，回退非流式"
                print(f"  ⚠ 网关不支持流式（HTTP {status}）：本次起回退非流式读，"
                      f"评委调用会退化为整请求超时上限。",
                      flush=True)
                _emit("attempt_fail", model=model, attempt=attempt,
                      elapsed=round(time.perf_counter() - started, 1),
                      error=last_error, retry_after=0)
                # 换传法不是"再试一次"：退回这一次的预算，立刻用非流式重跑。
                attempt -= 1
                continue
            if status == 400:
                adapted, why = _fallback_payload_after_400(payload, body)
                if adapted is not None:
                    payload = adapted
                    if why == "drop-temperature":
                        self._no_temperature.add(model)
                    last_error = f"HTTP 400: 已切换请求形态（{why}）后重试"
                    _emit("attempt_fail", model=model, attempt=attempt,
                          elapsed=round(time.perf_counter() - started, 1),
                          error=last_error, retry_after=0.5)
                    time.sleep(0.5)
                    continue
            retryable = not (status < 500 and status != 429)
            _emit("attempt_fail", model=model, attempt=attempt,
                  elapsed=round(time.perf_counter() - started, 1),
                  error=last_error[:300],
                  retry_after=(min(2 ** attempt, 8) if retryable else None))
            if not retryable:
                break
            time.sleep(min(2 ** attempt, 8))

        raise LLMError(f"model={model} failed after retries: {last_error}")

    # -- model resolution --------------------------------------------------

    def list_models(self) -> tuple[bool, list[str], str]:
        try:
            self._require_gateway()
            status, body = self._get(self.config.models_url, self.config.timeout)
        except LLMError as exc:
            return False, [], str(exc)
        if status != 200:
            return False, [], f"HTTP {status}: {body[:300]}"
        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            return False, [], f"非 JSON 响应: {exc}: {body[:200]}"
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return False, [], f"响应缺少 data 数组: {body[:200]}"
        return True, [str(i.get("id")) for i in items if isinstance(i, dict)], ""

    def probe_model(self, model: str) -> ModelProbe:
        """Cheap liveness check for one model id."""
        try:
            self.chat(
                [{"role": "user", "content": "ping"}],
                model,
                max_tokens=4,
                timeout=min(self.config.timeout, 60.0),
                tolerate_truncation=True,
            )
            return ModelProbe(model=model, ok=True, detail="ok", status=200)
        except LLMError as exc:
            message = str(exc)
            status = None
            if "HTTP " in message:
                try:
                    status = int(message.split("HTTP ", 1)[1].split(":", 1)[0])
                except (IndexError, ValueError):
                    status = None
            return ModelProbe(model=model, ok=False, detail=message[:200], status=status)

    def resolve_judges(
        self, judges: Sequence[JudgeModel], *, probe: bool = True
    ) -> list[JudgeBinding]:
        """Pick the concrete model for each judge, primary first.

        Resolution is cached for the process so a long run probes each
        candidate at most once.
        """
        bindings: list[JudgeBinding] = []
        for judge in judges:
            binding = JudgeBinding(
                judge_id=judge.judge_id, family=judge.family, candidates=list(judge.candidates)
            )
            for candidate in judge.candidates:
                if candidate in self._resolved:
                    binding.resolved = self._resolved[candidate]
                    binding.resolution = "cached"
                    break
                if not probe:
                    binding.resolved = candidate
                    binding.resolution = "assumed_primary"
                    break
                result = self.probe_model(candidate)
                binding.probes.append(result)
                if result.ok:
                    binding.resolved = candidate
                    binding.resolution = "probe"
                    self._resolved[candidate] = candidate
                    break
            if not binding.resolved:
                binding.resolved = judge.primary
                binding.resolution = "fallback_exhausted"
            bindings.append(binding)
        return bindings

    # -- diagnostics -------------------------------------------------------

    def selftest(self) -> dict[str, Any]:
        """Print the raw gateway responses and return a machine-readable summary."""
        report: dict[str, Any] = {
            "base_url": self.config.base_url,
            "chat_url": self.config.chat_url,
            "models_url": self.config.models_url,
            "api_key_present": bool(self.config.api_key),
            "extra_headers": sorted(self.config.extra_headers),
        }

        print(f"base_url   : {self.config.base_url}")
        print(f"api_key    : {'<set>' if self.config.api_key else '<not set>'}")
        print(f"extra_hdrs : {report['extra_headers']}")

        print(f"\n[1/3] GET {self.config.models_url}")
        ok, models, detail = self.list_models()
        report["models_ok"] = ok
        report["models"] = models
        report["models_detail"] = detail
        if ok:
            print(f"      HTTP 200, {len(models)} models")
            for name in models[:40]:
                print(f"        - {name}")
        else:
            print(f"      FAILED: {detail}")

        print("\n[2/3] probing judge models")
        bindings = self.resolve_judges(config.JUDGE_MODELS, probe=True)
        report["judges"] = [b.to_json() for b in bindings]
        for binding in bindings:
            print(f"      {binding.judge_id} ({binding.family}) -> {binding.resolved} "
                  f"[{binding.resolution}]")
            for probe in binding.probes:
                flag = "ok" if probe.ok else "fail"
                print(f"        {probe.model:<22} {flag:<5} {probe.detail}")

        print("\n[3/3] JSON round-trip on the resolved judges")
        report["json_roundtrip"] = {}
        for binding in bindings:
            try:
                content, _ = self.chat(
                    [
                        {"role": "system", "content": "只输出 JSON，不要任何其他文字。"},
                        {"role": "user", "content": '返回 {"ok": true, "n": 1}'},
                    ],
                    binding.resolved,
                    json_mode=True,
                    # Reasoning models spend ``reasoning_tokens`` out of this same
                    # budget; a tight cap would leave no room for ``content`` and
                    # read as "cannot emit JSON" when the model is fine.
                    max_tokens=4096,
                )
                report["json_roundtrip"][binding.resolved] = {
                    "ok": True, "raw": content[:200], "parsed": _extract_json(content) is not None,
                }
                print(f"      {binding.resolved}: {content[:160]!r}")
            except LLMError as exc:
                report["json_roundtrip"][binding.resolved] = {"ok": False, "error": str(exc)[:300]}
                print(f"      {binding.resolved}: FAILED {str(exc)[:200]}")

        # ``/models`` is optional: this gateway does not implement it (404), so
        # a missing catalogue is not treated as a failure.  What matters is that
        # every judge resolved to a model that actually answered.
        report["healthy"] = all(b.resolution in {"probe", "cached"} for b in bindings)
        print(f"\nhealthy = {report['healthy']}")
        return report


def _extract_json(text: str) -> Any | None:
    """Pull the first JSON object or array out of a possibly-fenced reply."""
    if not text:
        return None
    candidate = text.strip()
    fence = candidate.find("```")
    if fence != -1:
        rest = candidate[fence + 3:]
        if rest.lower().startswith("json"):
            rest = rest[4:]
        end = rest.find("```")
        candidate = rest[:end] if end != -1 else rest
        candidate = candidate.strip()

    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    for opener, closer in (("{", "}"), ("[", "]")):
        start = candidate.find(opener)
        end = candidate.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(candidate[start:end + 1])
            except json.JSONDecodeError:
                continue
    return None


def parse_json_reply(text: str) -> Any | None:
    return _extract_json(text)


def _ok_body(content: str = "{}") -> str:
    return json.dumps(
        {
            "choices": [{
                "index": 0,
                "message": {"content": content, "role": "assistant"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        },
        ensure_ascii=False,
    )


def selftest() -> list[str]:
    """离线自检：评分调用必须走流式，且回退只发生一次。

    不联网——把 ``_post_stream`` / ``_post`` 换成假实现。校验的四件事，每一条都
    对应一个已经踩过的坑：

      1. 评委调用**默认**命中流式（``config.stream`` 为真时）；
      2. 调用点**强制** ``stream=True`` 时，``config.stream=False`` 也仍然走流式
         （否则有人把配置一关，评分就静默退化成整请求超时）；
      3. 网关明确拒绝流式时自动回退，并**记住**——后续调用不再逐个白挨一次 4xx；
      4. 网关把 ``temperature`` 判为 deprecated 时，只删这个字段重试一次；
      5. 事件流装配：正文取 ``delta.content``、忽略 ``reasoning_content``、只认
         最后一个 ``usage``；缺 ``[DONE]`` / ``finish_reason`` 视为中断。
    """
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    def make_config(*, stream: bool) -> LLMConfig:
        cfg = LLMConfig(base_url="http://offline.invalid/v1")
        cfg.stream = stream
        cfg.max_retries = 1
        return cfg

    def fake_stream(seen: list[str], *, content: str = "{}"):
        def _call(url, payload, idle_timeout, deadline, *, on_first_chunk=None):
            seen.append("stream")
            if on_first_chunk is not None:
                on_first_chunk(0.25)
            return 200, _ok_body(content), 0.25
        return _call

    def explode(url, payload, timeout):
        raise AssertionError("这一格不该走非流式")

    messages = [{"role": "user", "content": "ping"}]

    # ① 默认走流式
    seen: list[str] = []
    client = LLMClient(make_config(stream=True))
    client._post_stream = fake_stream(seen)
    client._post = explode
    client.chat(messages, "m")
    expect(seen == ["stream"], "config.stream 为真时评委调用没有走流式")
    expect(client._stream_supported is True, "成功收到 SSE 后没有记住「网关支持流式」")

    # ② 调用点强制流式：配置关掉也照走
    seen = []
    client = LLMClient(make_config(stream=False))
    client._post_stream = fake_stream(seen)
    client._post = explode
    client.chat(messages, "m", stream=True)
    expect(seen == ["stream"], "stream=True 没有压过 config.stream=False（评分会静默变慢）")

    # ③ 网关拒绝流式 → 回退并记住，后续调用不再重试流式
    calls: list[str] = []

    def reject_stream(url, payload, idle_timeout, deadline, *, on_first_chunk=None):
        calls.append("stream")
        return 400, "stream is not supported on this route", None

    def plain_post(url, payload, timeout):
        calls.append("post")
        return 200, _ok_body()

    client = LLMClient(make_config(stream=True))
    client._post_stream = reject_stream
    client._post = plain_post
    # 这一段会打印一次"网关不支持流式"的告警（真实场景要看见它）；自检里它只是
    # 被模拟出来的噪声，别让读日志的人以为网关真坏了。
    quiet = io.StringIO()
    with contextlib.redirect_stdout(quiet):
        content, _usage = client.chat(messages, "m", stream=True)
    expect(content == "{}", "回退非流式后没有拿到内容")
    expect(client._stream_supported is False, "网关拒绝流式后没有记住")
    expect(calls == ["stream", "post"], f"回退不是一次流式试验 + 一次非流式：{calls}")
    calls.clear()
    client.chat(messages, "m", stream=True)
    expect(calls == ["post"], f"已知不支持流式仍在每次调用重试流式：{calls}")

    # ④ 网关把 temperature 判为 deprecated → 只删这个字段，重试恰好一次
    payloads: list[dict[str, Any]] = []

    def reject_temperature(url, payload, idle_timeout, deadline, *, on_first_chunk=None):
        payloads.append(dict(payload))
        if "temperature" in payload:
            return 400, '{"error":{"message":"temperature is deprecated for this model"}}', None
        return 200, _ok_body(), 0.25

    client = LLMClient(make_config(stream=True))
    client.config.max_retries = 2
    client._post_stream = reject_temperature
    client._post = explode
    content, _usage = client.chat(messages, "m")
    expect(content == "{}", "去掉 temperature 重试后没有拿到内容")
    expect(len(payloads) == 2, f"temperature 回退没有恰好重试一次：{len(payloads)} 次")
    expect("temperature" not in payloads[-1], "重试请求里仍然带着 temperature")
    expect(payloads[-1].get("model") == "m" and payloads[-1].get("messages") == messages,
           "去掉 temperature 时把请求的其他字段一起弄丢了")

    # ④b 同一件事的另一种措辞。2026-11-06 实测 ``claude-opus-5-5`` 回的是
    #     "does not support setting temperature."，旧白名单只认 ``not supported``
    #     就漏判了，整批 Judge 被判成"没有可用模型"。顺带确认这个模型被**记住**：
    #     第二次调用不再先白挨一个 400。
    payloads = []

    def reject_temperature_wording(url, payload, idle_timeout, deadline, *,
                                   on_first_chunk=None):
        payloads.append(dict(payload))
        if "temperature" in payload:
            return (400,
                    '{"status":400,"message":"temperature: This model does not '
                    'support setting temperature."}', None)
        return 200, _ok_body(), 0.25

    client = LLMClient(make_config(stream=True))
    client.config.max_retries = 2
    client._post_stream = reject_temperature_wording
    client._post = explode
    content, _usage = client.chat(messages, "claude-opus-5-5")
    expect(content == "{}", "does not support setting temperature 这句没有被识别成可适配的 400")
    expect(len(payloads) == 2,
           f"does not support 措辞没有恰好重试一次：{len(payloads)} 次")
    client.chat(messages, "claude-opus-5-5")
    expect(len(payloads) == 3,
           f"没有记住该模型不认 temperature，第二次调用又白挨了一次 400：{len(payloads)} 次")
    expect("temperature" not in payloads[-1],
           "记住之后第二次调用仍然带着 temperature")
    expect(payloads[-1].get("messages") == messages,
           "记住之后把请求的其他字段一起弄丢了")

    # 无关的 400 不能被误当成可适配：不重试、直接报错
    client = LLMClient(make_config(stream=True))
    client.config.max_retries = 2
    client._post_stream = lambda *a, **k: (400, '{"error":"bad model"}', None)
    client._post = explode
    try:
        client.chat(messages, "m")
        problems.append("不含 temperature 的 400 没有被当成不可重试错误")
    except LLMError:
        pass

    # ⑤ 事件流装配（真实解析路径，只有传输层被换掉）
    class _FakeResponse:
        status = 200
        headers = {"Content-Type": "text/event-stream"}

        def __init__(self, lines: list[str]) -> None:
            self._lines = [line.encode("utf-8") for line in lines]

        def __iter__(self):
            return iter(self._lines)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def sse(*events: dict[str, Any]) -> list[str]:
        return ["data: " + json.dumps(e, ensure_ascii=False) for e in events]

    def delta(**fields: Any) -> dict[str, Any]:
        return {"choices": [{"index": 0, "delta": fields}]}

    real_urlopen = urllib.request.urlopen
    stream_client = LLMClient(make_config(stream=True))
    try:
        urllib.request.urlopen = lambda *a, **k: _FakeResponse(  # type: ignore[assignment]
            sse(
                delta(role="assistant", content="{"),
                delta(role="assistant", reasoning_content="这段思考不能进正文"),
                delta(content='"ok": true}'),
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {"usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}},
            ) + ["data: [DONE]"]
        )
        status, body, first_chunk = stream_client._post_stream(
            "http://offline.invalid/v1/chat/completions", {}, 5.0, 30.0
        )
        payload = json.loads(body)
        expect(status == 200, "假 SSE 流的装帧状态不是 200")
        expect(first_chunk is not None, "首包时刻没有记录")
        expect(payload["choices"][0]["message"]["content"] == '{"ok": true}',
               "事件流正文装配错误（reasoning_content 混进来了？）")
        expect(payload["usage"].get("total_tokens") == 14, "最后一个 usage 没有被采用")
        expect(payload["choices"][0]["finish_reason"] == "stop", "finish_reason 没有透传")

        # 缺 [DONE] 且没有 finish_reason → 视为中断，必须抛错而不是当成完整回复
        urllib.request.urlopen = lambda *a, **k: _FakeResponse(  # type: ignore[assignment]
            sse(delta(role="assistant", content="半句话"))
        )
        try:
            stream_client._post_stream(
                "http://offline.invalid/v1/chat/completions", {}, 5.0, 30.0
            )
            problems.append("流被掐断（既无 [DONE] 也无 finish_reason）却没有报错")
        except LLMError:
            pass
    finally:
        urllib.request.urlopen = real_urlopen  # type: ignore[assignment]

    return problems
