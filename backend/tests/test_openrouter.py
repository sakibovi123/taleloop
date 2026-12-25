import json
from unittest import mock

import httpx
from django.test import SimpleTestCase, override_settings
from pydantic import BaseModel

from apps.studio.schemas import ScenePlanItem
from providers.base import ProviderError
from providers.openrouter import OpenRouterLlm


class Out(BaseModel):
    title: str


def reply(content="", finish="stop", tool_calls=None):
    return httpx.Response(200, json={"choices": [{
        "finish_reason": finish, "message": {"content": content, "tool_calls": tool_calls}}]})


def sse(*chunks):
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    stream = mock.MagicMock()
    stream.__enter__.return_value = httpx.Response(200, text=body)
    stream.__exit__.return_value = False
    return stream


def delta(text, finish=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}


@override_settings(OPENROUTER_API_KEY="test", LLM_BASE_URL="https://openrouter.ai/api/v1",
                   LLM_CHAT_MAX_TOKENS=111, LLM_STORY_MAX_TOKENS=222, LLM_SCENES_MAX_TOKENS=333)
class OpenRouterTests(SimpleTestCase):
    def setUp(self):
        self.llm = OpenRouterLlm()
        self.msgs = [{"role": "user", "content": "hi"}]

    def structured(self, kind="story", on_text=None):
        return self.llm.structured(kind, "sys", self.msgs, Out, on_text=on_text)

    @mock.patch("providers.openrouter.httpx.post")
    def test_every_request_has_a_token_limit(self, post):
        post.return_value = reply('{"title": "A"}')
        for kind, limit in (("story", 222), ("chat", 111)):
            self.structured(kind)
            self.assertEqual(post.call_args.kwargs["json"]["max_tokens"], limit)
        self.llm.agent("sys", self.msgs, [])
        self.assertEqual(post.call_args.kwargs["json"]["max_tokens"], 111)

    @mock.patch("providers.openrouter.httpx.post")
    def test_402_is_friendly_and_logged(self, post):
        raw = {"error": {"code": 402, "message": "Add credits at https://openrouter.ai/settings/credits"}}
        for status in (402, 200):
            post.return_value = httpx.Response(status, json=raw)
            for call in (self.structured, lambda: self.llm.agent("sys", self.msgs, [])):
                with self.assertLogs("providers.openrouter", "ERROR") as logs, \
                        self.assertRaisesMessage(ProviderError, "temporarily unavailable") as e:
                    call()
                self.assertNotIn("openrouter", str(e.exception).lower())
                self.assertIn("settings/credits", " ".join(logs.output))

    @mock.patch("providers.openrouter.httpx.post")
    def test_cut_off_reply_is_retried_once_with_less_thinking(self, post):
        post.side_effect = [reply('{"title": "A', finish="length"), reply('{"title": "A"}')]
        with self.assertLogs("providers.openrouter", "ERROR"):
            self.assertEqual(self.structured()[0].title, "A")
        self.assertNotIn("reasoning", post.call_args_list[0].kwargs["json"])
        self.assertEqual(post.call_args.kwargs["json"]["reasoning"], {"effort": "low"})

    @mock.patch("providers.openrouter.httpx.post")
    def test_scene_plans_use_low_effort_and_are_not_repeated(self, post):
        post.return_value = reply('{"title": "A', finish="length")
        with self.assertLogs("providers.openrouter", "ERROR"), \
                self.assertRaisesMessage(ProviderError, "cut off") as e:
            self.structured("scenes")
        self.assertFalse(e.exception.retryable)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.kwargs["json"]["reasoning"], {"effort": "low"})
        self.assertEqual(post.call_args.kwargs["json"]["max_tokens"], 333)

    @override_settings(LLM_BASE_URL="http://localhost:11434/v1")
    @mock.patch("providers.openrouter.httpx.post")
    def test_other_servers_never_get_the_reasoning_parameter(self, post):
        post.return_value = reply('{"title": "A"}')
        self.structured("scenes")
        self.assertNotIn("reasoning", post.call_args.kwargs["json"])

    def test_scene_duration_estimates_are_clamped(self):
        item = {"lines": [1], "shot": "", "camera": "", "characters": [], "imagePrompt": "", "motionPrompt": ""}
        for given, kept in ((11, 10), (1, 2), (6.5, 6.5)):
            self.assertEqual(ScenePlanItem(durationSeconds=given, **item).durationSeconds, kept)

    @mock.patch("providers.openrouter.httpx.post")
    def test_cut_off_tool_calls_never_run(self, post):
        post.return_value = reply(finish="length", tool_calls=[
            {"id": "1", "function": {"name": "render_episodes", "arguments": '{"mode": "al'}}])
        with self.assertLogs("providers.openrouter", "ERROR"), self.assertRaisesMessage(ProviderError, "cut off"):
            self.llm.agent("sys", self.msgs, [])

    @mock.patch("providers.openrouter.httpx.stream")
    def test_streaming(self, stream):
        seen = []
        stream.return_value = sse(delta('{"title": '), delta('"A"}', "stop"))
        out, _ = self.structured(on_text=seen.append)
        self.assertEqual(out.title, "A")
        self.assertEqual(stream.call_args.kwargs["json"]["max_tokens"], 222)
        stream.return_value = sse(delta('{"title": "A', "length"))
        with self.assertLogs("providers.openrouter", "ERROR"), self.assertRaisesMessage(ProviderError, "cut off"):
            self.structured(on_text=seen.append)
        stream.return_value = sse({"error": {"code": 402, "message": "no credit"}})
        with self.assertLogs("providers.openrouter", "ERROR"), \
                self.assertRaisesMessage(ProviderError, "temporarily unavailable"):
            self.structured(on_text=seen.append)
