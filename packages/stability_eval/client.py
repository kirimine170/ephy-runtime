"""One request per call. The runner owns retry and budget policy."""

import time

import httpx


class ApiError(Exception):
    def __init__(self, status, body):
        error = body.get("error", {}) if isinstance(body, dict) else {}
        if not isinstance(error, dict):
            error = {}
        self.status = status
        self.code = error.get("code")
        self.kind = error.get("type")
        self.param = error.get("param")
        super().__init__(str(error.get("message") or f"HTTP {status}"))

    @property
    def rejects_temperature(self):
        return self.status == 400 and (
            self.param == "temperature" or (
                self.code in {"unsupported_parameter", "unsupported_value"}
                and "temperature" in str(self).lower()
            )
        )


class OpenAIChatClient:
    def __init__(self, key):
        self._key = key
        self.http = httpx.Client(
            base_url="https://api.openai.com/v1",
            headers={"Authorization": f"Bearer {key}"},
            timeout=60,
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.http.close()

    def complete(self, messages, model, temperature, max_tokens):
        payload = {"messages": messages, "model": model, "max_completion_tokens": max_tokens}
        if temperature is not None:
            payload["temperature"] = temperature
        start = time.monotonic()
        try:
            response = self.http.post("/chat/completions", json=payload)
        except httpx.TimeoutException:
            raise httpx.TimeoutException("API request timed out") from None
        except httpx.ConnectError:
            raise httpx.ConnectError("API connection failed") from None
        except httpx.RequestError:
            raise httpx.RequestError("API request failed") from None
        latency = round((time.monotonic() - start) * 1000)
        if not response.is_success:
            try:
                body = response.json()
            except ValueError:
                body = {}
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict):
                body = {"error": {name: value.replace(self._key, "[redacted]") if isinstance(value, str) else None
                                  for name, value in error.items() if name in {"code", "type", "param", "message"}}}
            raise ApiError(response.status_code, body)
        body = response.json()
        usage = body["usage"]
        return {
            "text": body["choices"][0]["message"]["content"] or "",
            "usage": {
                "input_tokens": usage["prompt_tokens"],
                "output_tokens": usage["completion_tokens"],
                "cached_tokens": (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                "cache_write_tokens": (usage.get("prompt_tokens_details") or {}).get("cache_write_tokens") or 0,
                "reasoning_tokens": (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0,
            },
            "latency_ms": latency,
            "model_returned": body["model"],
            "request_id": response.headers.get("x-request-id"),
        }


class FakeClient:
    def __init__(self, replies=()):
        self.replies = iter(replies)
        self.calls = []

    def complete(self, messages, model, temperature, max_tokens):
        self.calls.append((list(messages), model, temperature, max_tokens))
        reply = next(self.replies, {
            "text": "そうですね，霧峰さん．",
            "usage": {"input_tokens": 20, "output_tokens": 10, "cached_tokens": 0},
            "latency_ms": 1, "model_returned": model, "request_id": None,
        })
        if isinstance(reply, BaseException):
            raise reply
        return reply
