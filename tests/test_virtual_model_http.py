import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.platform.errors import UpstreamError
from app.products.anthropic.router import MessagesRequest, messages_endpoint
from app.products.openai.routes_chat import chat_completions_endpoint
from app.products.openai.routes_models import list_models
from app.products.openai.schemas import ChatCompletionRequest


class _RequestState(SimpleNamespace):
    pass


class _Request(SimpleNamespace):
    pass


class _DummyConfig:
    def get_bool(self, _key, default=False):
        return default


class VirtualModelHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_models_endpoint_exposes_virtual_models(self):
        request = _Request(app=SimpleNamespace(state=SimpleNamespace(repository=None)))

        async def fake_available_pools(_request):
            return frozenset({"basic", "super"})

        with patch("app.control.model.aliases.get_config", return_value={
            "FREE": ["grok-4.3-console", "grok-4.20-0309-console"],
            "SUPER": ["grok-4.20-auto", "grok-4.3-beta"],
        }), patch("app.products.openai.router_support._available_pools", new=fake_available_pools):
            response = await list_models(request)

        payload = response.body.decode("utf-8")
        self.assertIn('"FREE"', payload)
        self.assertIn('"SUPER"', payload)
        self.assertIn('"grok-4.3-console"', payload)
        self.assertIn('"grok-4.20-auto"', payload)

    async def test_chat_completion_free_maps_to_real_model(self):
        request = _Request(app=SimpleNamespace(state=SimpleNamespace(repository=None)), state=_RequestState())
        captured = {}

        async def fake_available_pools(_request):
            return frozenset({"basic"})

        async def fake_chat_completions(**kwargs):
            captured.update(kwargs)
            return {"ok": True, "model": kwargs["model"]}

        with patch("app.control.model.aliases.get_config", return_value={
            "FREE": ["grok-4.3-console"],
            "SUPER": ["grok-4.20-auto"],
        }), patch("app.platform.config.snapshot.get_config", return_value=_DummyConfig()), patch(
            "app.products.openai.router_support._available_pools", new=fake_available_pools
        ), patch(
            "app.products.openai.routes_chat.chat_completions",
            new=AsyncMock(side_effect=fake_chat_completions),
        ):
            response = await chat_completions_endpoint(
                ChatCompletionRequest(
                    model="FREE",
                    messages=[{"role": "user", "content": "hi"}],
                ),
                request,
            )

        self.assertEqual(response.body.decode("utf-8").find("grok-4.3-console") >= 0, True)
        self.assertEqual(captured["model"], "grok-4.3-console")
        self.assertEqual(captured["model_fallbacks"], ())
        self.assertEqual(request.state.request_log_routing["resolved_model"], "grok-4.3-console")

    async def test_virtual_model_without_route_returns_upstream_503(self):
        request = _Request(
            app=SimpleNamespace(state=SimpleNamespace(repository=None)),
            state=_RequestState(),
        )

        with patch(
            "app.products.openai.router_support._resolve_model_for_request",
            new=AsyncMock(return_value=None),
        ), patch(
            "app.control.model.aliases.is_virtual_model",
            return_value=True,
        ):
            with self.assertRaises(UpstreamError) as raised:
                await chat_completions_endpoint(
                    ChatCompletionRequest(
                        model="FREE",
                        messages=[{"role": "user", "content": "hi"}],
                    ),
                    request,
                )

        self.assertEqual(raised.exception.status, 503)
        self.assertIn("no compatible route", str(raised.exception))

    async def test_streaming_upstream_429_returns_http_429_before_sse(self):
        request = _Request(app=SimpleNamespace(state=SimpleNamespace(repository=None)), state=_RequestState())

        async def fake_available_pools(_request):
            return frozenset({"basic"})

        async def failing_stream():
            raise UpstreamError("Console API returned 429", status=429)
            yield "data: unreachable\n\n"

        async def fake_chat_completions(**_kwargs):
            return failing_stream()

        with patch("app.control.model.aliases.get_config", return_value={
            "FREE": ["grok-4.3-console"],
        }), patch("app.platform.config.snapshot.get_config", return_value=_DummyConfig()), patch(
            "app.products.openai.router_support._available_pools", new=fake_available_pools
        ), patch(
            "app.products.openai.routes_chat.chat_completions",
            new=AsyncMock(side_effect=fake_chat_completions),
        ):
            response = await chat_completions_endpoint(
                ChatCompletionRequest(
                    model="FREE",
                    messages=[{"role": "user", "content": "hi"}],
                    stream=True,
                ),
                request,
            )

        self.assertEqual(response.status_code, 429)
        self.assertIn("Console API returned 429", response.body.decode("utf-8"))

    async def test_anthropic_messages_free_maps_to_real_model(self):
        request = _Request(app=SimpleNamespace(state=SimpleNamespace(repository=None)), state=_RequestState())
        captured = {}

        async def fake_available_pools(_request):
            return frozenset({"basic"})

        async def fake_messages_create(**kwargs):
            captured.update(kwargs)
            return {"ok": True, "model": kwargs["model"]}

        with patch("app.control.model.aliases.get_config", return_value={
            "FREE": ["grok-4.3-console"],
            "SUPER": ["grok-4.20-auto"],
        }), patch("app.platform.config.snapshot.get_config", return_value=_DummyConfig()), patch(
            "app.products.anthropic.router._available_pools", new=fake_available_pools
        ), patch(
            "app.products.anthropic.messages.create",
            new=AsyncMock(side_effect=fake_messages_create),
        ):
            response = await messages_endpoint(
                MessagesRequest(
                    model="FREE",
                    messages=[{"role": "user", "content": "hi"}],
                ),
                request,
            )

        self.assertIn("grok-4.3-console", response.body.decode("utf-8"))
        self.assertEqual(captured["model"], "grok-4.3-console")
        self.assertEqual(request.state.request_log_routing["resolved_model"], "grok-4.3-console")


if __name__ == "__main__":
    unittest.main()
