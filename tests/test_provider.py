import json

import httpx
import pytest

from nexuscli.provider import AIClient, AIError, ProviderConfig


def transport(handler):
    return httpx.MockTransport(handler)


def test_offline_never_calls_transport():
    def unexpected(request):
        pytest.fail("Offline mode made a network request")

    client = AIClient(ProviderConfig(), transport=transport(unexpected))
    with pytest.raises(AIError):
        client.chat([{"role": "user", "content": "hello"}])
    with pytest.raises(AIError):
        client.embed(["document"])


def test_remote_requires_opt_in_and_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    def unexpected(request):
        pytest.fail("Unauthorized request")

    for allow, match in [(False, "--allow-remote"), (True, "OPENAI_API_KEY")]:
        client = AIClient(ProviderConfig("openai", allow_remote=allow),
                          transport=transport(unexpected))
        with pytest.raises(AIError, match=match):
            client.chat([{"role": "user", "content": "private"}])


def test_chat_fixed_endpoint_and_authorization(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "example-not-a-real-secret")

    def handler(request):
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer example-not-a-real-secret"
        assert request.headers["accept-encoding"] == "identity"
        assert json.loads(request.content)["stream"] is False
        return httpx.Response(200, json={"choices": [{"message": {"content": "  Answer [1]  "}}]})

    client = AIClient(ProviderConfig("openai", allow_remote=True), transport=transport(handler))
    assert client.chat([{"role": "user", "content": "question"}]) == "Answer [1]"


def test_embeddings_order_and_batch():
    seen = []

    def handler(request):
        assert str(request.url) == "http://127.0.0.1:11434/v1/embeddings"
        assert "authorization" not in request.headers
        batch = json.loads(request.content)["input"]
        seen.append(len(batch))
        return httpx.Response(200, json={"data": [
            {"index": i, "embedding": [float(x), 1.0]} for i, x in reversed(list(enumerate(batch)))
        ]})

    client = AIClient(ProviderConfig("ollama"), transport=transport(handler))
    assert client.embed([str(i) for i in range(35)]) == [[float(i), 1.0] for i in range(35)]
    assert seen == [32, 3]


@pytest.mark.parametrize("data", [
    {"data": [{"index": 0, "embedding": ["bad"]}]},
    {"data": [{"index": 1, "embedding": [1.0]}]},
    {"data": [{"index": 0, "embedding": []}]},
])
def test_reject_invalid_embedding(data):
    client = AIClient(ProviderConfig("ollama"),
                      transport=transport(lambda _: httpx.Response(200, json=data)))
    with pytest.raises(AIError, match="invalid embeddings"):
        client.embed(["a"])


def test_local_connection_failure_and_invalid_json():
    def unavailable(request):
        raise httpx.ConnectError("private diagnostic", request=request)

    client = AIClient(ProviderConfig("ollama"), transport=transport(unavailable))
    with pytest.raises(AIError, match="Ollama") as err:
        client.chat([{"role": "user", "content": "hello"}])
    assert "private diagnostic" not in str(err.value)
    client = AIClient(ProviderConfig("ollama"),
                      transport=transport(lambda _: httpx.Response(200, content=b"not json")))
    with pytest.raises(AIError, match="invalid JSON"):
        client.chat([{"role": "user", "content": "hello"}])


def test_openrouter_requires_explicit_model(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "example")
    client = AIClient(ProviderConfig("openrouter", allow_remote=True),
                      transport=transport(lambda _: pytest.fail("No model configured")))
    with pytest.raises(AIError, match="chat model"):
        client.chat([{"role": "user", "content": "hello"}])


def test_remote_redacts_known_credentials(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "example-not-a-real-secret")
    token = "ghp_" + "X" * 36
    assignment = 'password = "example-test-password"'
    seen = []

    def handler(request):
        body = json.loads(request.content)
        assert token not in str(body) and "example-test-password" not in str(body)
        assert "[REDACTED CREDENTIAL]" in str(body)
        seen.append(str(request.url))
        if str(request.url).endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 2.0]}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client = AIClient(ProviderConfig("openai", allow_remote=True), transport=transport(handler))
    assert client.embed([token + " " + assignment]) == [[1.0, 2.0]]
    assert client.chat([{"role": "user", "content": token + " " + assignment}]) == "OK"
    assert len(seen) == 2


def test_unterminated_key_and_oversize_content(monkeypatch):
    from nexuscli.provider import MAX_INPUT_BYTES, redact_remote_text

    malformed = ("-----BEGIN PRIVATE KEY-----\ncontents\n" * 3000)
    assert redact_remote_text(malformed) == "[REDACTED CREDENTIAL]"
    monkeypatch.setenv("OPENAI_API_KEY", "example-not-a-real-secret")
    client = AIClient(ProviderConfig("openai", allow_remote=True),
                      transport=transport(lambda _: pytest.fail("Oversize request")))
    with pytest.raises(AIError, match="512 KiB"):
        client.chat([{"role": "user", "content": "x" * (MAX_INPUT_BYTES + 1)}])


@pytest.mark.parametrize("role", [[], {}, None, 2])
def test_malformed_chat_role_is_rejected_without_transport(role):
    client = AIClient(ProviderConfig("ollama"),
                      transport=transport(lambda _: pytest.fail("Malformed request sent")))
    with pytest.raises(AIError, match="Invalid chat"):
        client.chat([{"role": role, "content": "hello"}])


@pytest.mark.parametrize("body", [
    b'{"choices":[{"message":{"content":"ok"}}],"usage":NaN}',
    b'{"choices":[{"message":{"content":"ok"}}],"usage":{"tokens":1e999}}',
    b'{"choices":[],"choices":[{"message":{"content":"ok"}}]}',
    b'{"choices":[{"message":{"content":"safe","content":"other"}}]}',
])
def test_nonstandard_or_ambiguous_response_json_is_rejected(body):
    client = AIClient(ProviderConfig("ollama"),
                      transport=transport(lambda _: httpx.Response(200, content=body)))
    with pytest.raises(AIError, match="invalid JSON"):
        client.chat([{"role": "user", "content": "test"}])


def test_embed_rejects_bad_later_batch_before_any_request(monkeypatch):
    from nexuscli import provider

    client = AIClient(ProviderConfig("ollama"),
                      transport=transport(lambda _: pytest.fail("Invalid batch sent")))
    with pytest.raises(AIError, match="list of strings"):
        client.embed(["valid"] * 32 + [None])
    with pytest.raises(AIError, match="list of strings"):
        client.embed("a string is not a batch")
    with pytest.raises(AIError, match="512 KiB"):
        client.embed(["valid"] * 32 + ["x" * (provider.MAX_INPUT_BYTES + 1)])
    with pytest.raises(AIError, match="512 KiB"):
        client.embed(["valid"] * 32 + ["\\" * 300_000])
    with pytest.raises(AIError, match="Too many"):
        client.embed(["a"] * (provider.MAX_EMBED_INPUTS + 1))


def test_embed_aggregate_result_budget(monkeypatch):
    from nexuscli import provider

    monkeypatch.setattr(provider, "MAX_EMBED_VALUES", 4)
    seen = []

    def handler(request):
        batch = json.loads(request.content)["input"]
        seen.append(len(batch))
        return httpx.Response(200, json={"data": [
            {"index": i, "embedding": [1.0, 2.0]} for i in range(len(batch))
        ]})

    client = AIClient(ProviderConfig("ollama"), transport=transport(handler))
    assert client.embed(["a", "b"]) == [[1.0, 2.0], [1.0, 2.0]]
    with pytest.raises(AIError, match="total vector size"):
        client.embed(["a", "b", "c"])
    assert seen == [2, 3]


@pytest.mark.parametrize("kwargs", [
    {"provider": []}, {"provider": {}}, {"timeout": "30"},
    {"timeout": True}, {"timeout": float("nan")}, {"timeout": 10**400},
    {"allow_remote": "false"}, {"allow_remote": 1}, {"model": []},
    {"model": ""}, {"embedding_model": "bad model"},
])
def test_invalid_config_values_report_ai_error(kwargs):
    with pytest.raises(AIError):
        ProviderConfig(**kwargs)


def test_local_chat_sends_only_supported_fields():
    def handler(request):
        body = json.loads(request.content)
        assert body["messages"] == [{"role": "user", "content": "question"}]
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client = AIClient(ProviderConfig("ollama"), transport=transport(handler))
    assert client.chat([{"role": "user", "content": "question",
                         "unexpected": object()}]) == "OK"
