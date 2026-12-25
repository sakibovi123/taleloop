import json
import logging
import re

import httpx
from django.conf import settings
from pydantic import ValidationError

from .base import ProviderError

log = logging.getLogger(__name__)

FRIENDLY_ERRORS = {
    401: "The AI writing service isn't set up correctly. Please contact support.",
    402: "The AI writing service is temporarily unavailable. Please try again later.",
    429: "The AI writing service is busy right now. Please try again in a minute.",
}


def _error(status, detail):
    """Users get a plain message; the provider's own explanation only goes to the server log."""
    log.error("LLM request failed (%s): %s", status, str(detail)[:1000])
    if status == 402:
        log.error("The LLM account is out of credit for this request: add credits with the provider, or lower "
                  "LLM_CHAT_MAX_TOKENS / LLM_STORY_MAX_TOKENS.")
    return ProviderError(FRIENDLY_ERRORS.get(status, "The AI writing service had a problem. Please try again."))


def _body_error(error):
    """Errors can also arrive inside a 200 response or mid-stream."""
    return _error(error.get("code") if isinstance(error, dict) else None, error)


class ReplyCutOff(ProviderError):
    retryable = False


def _check_complete(finish_reason, limit):
    if finish_reason == "length":
        log.error("LLM reply was cut off at max_tokens=%s", limit)
        raise ReplyCutOff("The AI's reply was too long and got cut off. Please try again, or ask for something "
                          "shorter.")


def _extract_json(text):
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1)
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if start != -1 else text


class OpenRouterLlm:
    """Works with OpenRouter or any OpenAI-compatible endpoint (e.g. Ollama via LLM_BASE_URL)."""

    name = "openrouter"

    def structured(self, kind, system, messages, schema, hint=None, on_text=None):
        """kind: "story" (creative writing), "scenes" (mechanical script splitting) or "chat"."""
        story = kind in ("story", "scenes")
        # Thinking counts toward max_tokens. Splitting a script needs little of it, and at the model's default
        # effort it can use up the whole limit before the scene plan is finished.
        effort = "low" if kind == "scenes" else None
        try:
            return self._structured(story, system, messages, schema, on_text, effort)
        except ReplyCutOff:
            if effort:
                raise
            log.warning("retrying the cut-off reply once with less thinking")
            return self._structured(story, system, messages, schema, on_text, "low")

    def _structured(self, story, system, messages, schema, on_text, effort):
        model = settings.LLM_STORY_MODEL if story else settings.LLM_CHAT_MODEL
        limit = settings.LLM_SCENES_MAX_TOKENS if effort == "low" and story else (
            settings.LLM_STORY_MAX_TOKENS if story else settings.LLM_CHAT_MAX_TOKENS)
        convo = [{"role": "system", "content": system}, *messages]
        total_cost = 0.0
        for attempt in range(2):
            if on_text:
                content, cost = self._stream(model, convo, schema, on_text, limit, effort)
                total_cost += cost
            else:
                data = self._call(model, convo, schema, limit, effort)
                total_cost += float((data.get("usage") or {}).get("cost") or 0)
                _check_complete(data["choices"][0].get("finish_reason"), limit)
                content = data["choices"][0]["message"].get("content") or ""
            try:
                return schema.model_validate(json.loads(_extract_json(content))), total_cost
            except (json.JSONDecodeError, ValidationError) as e:
                log.warning("LLM output failed validation (attempt %s): %s", attempt + 1, e)
                convo = [*convo, {"role": "assistant", "content": content},
                         {"role": "user", "content": f"That JSON was invalid: {e}. Reply with corrected JSON only."}]
        raise ProviderError("The model did not return valid structured output.")

    def agent(self, system, messages, tools, state=None):
        """One tool-calling turn. Returns ({"content", "tool_calls", "raw"}, cost)."""
        try:
            return self._agent(system, messages, tools)
        except ReplyCutOff:
            log.warning("retrying the cut-off reply once with less thinking")
            return self._agent(system, messages, tools, "low")

    def _agent(self, system, messages, tools, effort=None):
        if not settings.OPENROUTER_API_KEY and "openrouter.ai" in settings.LLM_BASE_URL:
            raise ProviderError("OPENROUTER_API_KEY is not set.")
        body = {"model": settings.LLM_AGENT_MODEL, "messages": [{"role": "system", "content": system}, *messages],
                "tools": tools, "max_tokens": settings.LLM_CHAT_MAX_TOKENS, "usage": {"include": True},
                **self._reasoning(effort)}
        try:
            r = httpx.post(f"{settings.LLM_BASE_URL}/chat/completions", json=body, headers=self._headers(),
                           timeout=180)
        except httpx.HTTPError as e:
            raise _error(None, e) from e
        if r.status_code >= 400:
            raise _error(r.status_code, r.text)
        data = r.json()
        if data.get("error"):
            raise _body_error(data["error"])
        # A cut-off reply can hold half-written tool arguments, so never run its tool calls.
        _check_complete(data["choices"][0].get("finish_reason"), settings.LLM_CHAT_MAX_TOKENS)
        msg = data["choices"][0]["message"]
        calls = []
        for c in msg.get("tool_calls") or []:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append({"id": c["id"], "name": c["function"]["name"], "arguments": args})
        raw = {"role": "assistant", "content": msg.get("content") or "", "tool_calls": msg.get("tool_calls") or None}
        if not raw["tool_calls"]:
            raw.pop("tool_calls")
        cost = float((data.get("usage") or {}).get("cost") or 0)
        return {"content": msg.get("content") or "", "tool_calls": calls, "raw": raw}, cost

    def _body(self, model, messages, schema, limit, effort=None):
        if not settings.OPENROUTER_API_KEY and "openrouter.ai" in settings.LLM_BASE_URL:
            raise ProviderError("OPENROUTER_API_KEY is not set.")
        return {
            "model": model,
            "messages": messages,
            "max_tokens": limit,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema.__name__, "schema": schema.model_json_schema()},
            },
            "usage": {"include": True},
            **self._reasoning(effort),
        }

    @staticmethod
    def _reasoning(effort):
        # An OpenRouter parameter; other OpenAI-compatible servers may reject it.
        return {"reasoning": {"effort": effort}} if effort and "openrouter.ai" in settings.LLM_BASE_URL else {}

    def _headers(self):
        return {
            "Authorization": f"Bearer {settings.OPENROUTER_API_KEY}",
            "HTTP-Referer": settings.PUBLIC_APP_URL,
            "X-Title": "Postlume",
        }

    def _stream(self, model, messages, schema, on_text, limit, effort=None):
        body = {**self._body(model, messages, schema, limit, effort), "stream": True}
        content, cost, finish = "", 0.0, None
        try:
            with httpx.stream("POST", f"{settings.LLM_BASE_URL}/chat/completions", json=body,
                              headers=self._headers(), timeout=httpx.Timeout(180, read=90)) as r:
                if r.status_code >= 400:
                    r.read()
                    raise _error(r.status_code, r.text)
                for line in r.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("error"):
                        raise _body_error(chunk["error"])
                    cost += float((chunk.get("usage") or {}).get("cost") or 0)
                    for choice in chunk.get("choices") or []:
                        finish = choice.get("finish_reason") or finish
                        delta = (choice.get("delta") or {}).get("content") or ""
                        if delta:
                            content += delta
                            on_text(content)
        except httpx.HTTPError as e:
            raise _error(None, e) from e
        _check_complete(finish, limit)
        return content, cost

    def _call(self, model, messages, schema, limit, effort=None):
        body = self._body(model, messages, schema, limit, effort)
        try:
            r = httpx.post(f"{settings.LLM_BASE_URL}/chat/completions", json=body, headers=self._headers(), timeout=180)
        except httpx.HTTPError as e:
            raise _error(None, e) from e
        if r.status_code >= 400:
            raise _error(r.status_code, r.text)
        data = r.json()
        if data.get("error"):
            raise _body_error(data["error"])
        return data
