"""Application adapter wiring through the real SDK and a controlled transport."""

import json

import httpx2
import pytest
import test_semantic_responses as response_fixtures
from typesafe_sdk import TypeSafeClient

from expense_approval import semantic_provider as provider
from expense_approval.settings import Settings

KEY = "synthetic-provider-key"
SETTINGS = Settings(openrouter_api_key=KEY)
request_contexts = response_fixtures.request_contexts


@pytest.fixture
def transport_client(monkeypatch):
    clients = []

    def install(handler):
        calls = []

        def handle(request):
            calls.append(request)
            return handler(request)

        def create(**options):
            client = httpx2.Client(transport=httpx2.MockTransport(handle))
            clients.append(client)
            return TypeSafeClient(http_client=client, **options)

        monkeypatch.setattr(provider, "TypeSafeClient", create)
        return calls

    yield install
    # Every adapter context must release the underlying client, including errors.
    assert all(client.is_closed for client in clients)


@pytest.mark.parametrize("kind", ["J1", "J2"])
def test_forwards_request_and_preserves_original_text(
    request_contexts, transport_client, monkeypatch, kind
):
    request = request_contexts[kind]
    body = response_fixtures.response_body(request)
    body["usage"] = {}
    body["provider_metadata"] = {"note": "retained verbatim"}
    text = "\n" + json.dumps(body, indent=2) + "\n"
    calls = transport_client(lambda _: httpx2.Response(200, text=text))
    monkeypatch.setenv("TYPESAFE_API_KEY", "wrong-environment-key")
    monkeypatch.setenv("TYPESAFE_BASE_URL", "https://wrong.invalid")
    monkeypatch.setenv("TYPESAFE_DEFAULT_MODEL", "wrong-model")

    with provider.JevProvider(SETTINGS) as adapter:
        result = adapter.invoke(request)

    assert result.response_json == text
    assert result.failure_code is None
    assert len(calls) == 1
    wire = calls[0]
    assert wire.method == "POST"
    assert str(wire.url) == "https://openrouter.ai/api/v1/systemone"
    assert wire.headers["authorization"] == f"Bearer {KEY}"
    assert "content-encoding" not in wire.headers
    assert set(wire.extensions["timeout"].values()) == {30}
    sent = json.loads(wire.content)
    assert sent == request.to_request_dict()
    assert sent["model"] == "typesafe/jev-1.14-20261014"
    assert list(sent["questions"][request.question_name]["criteria"]) == [
        label for label, _ in request.criteria
    ]


@pytest.mark.parametrize(
    "failure,code",
    [
        ("timeout", "TIMEOUT"),
        ("connection", "CONNECTION_ERROR"),
        ("validation", "INVALID_RESPONSE"),
        ("http", "PROVIDER_ERROR"),
    ],
)
def test_maps_sdk_failures_without_details_or_retries(
    request_contexts, transport_client, failure, code
):
    detail = "arbitrary-provider-detail"

    def respond(request):
        if failure == "timeout":
            raise httpx2.ReadTimeout(detail, request=request)
        if failure == "connection":
            raise httpx2.ConnectError(detail, request=request)
        if failure == "validation":
            return httpx2.Response(200, json={"model": detail, "answers": []})
        return httpx2.Response(503, json={"error": detail})

    calls = transport_client(respond)
    with provider.JevProvider(SETTINGS) as adapter:
        result = adapter.invoke(request_contexts["J1"])

    assert result.response_json is None
    assert result.failure_code == code
    assert detail not in repr(result)
    assert KEY not in repr(result)
    assert len(calls) == 1


def test_sdk_accepted_text_is_not_semantically_validated(
    request_contexts, transport_client
):
    # SDK accepts this model identity and empty answers. The application interpreter
    # will decide their compatibility; the adapter must pass the text unchanged.
    text = '{"model":"different-model","usage":{},"answers":{}}'
    transport_client(lambda _: httpx2.Response(200, text=text))
    with provider.JevProvider(SETTINGS) as adapter:
        result = adapter.invoke(request_contexts["J1"])
    assert result.response_json == text
    assert result.failure_code is None


def test_unexpected_error_propagates(request_contexts, transport_client):
    error = RuntimeError("unexpected transport failure")

    def respond(request):
        raise error

    calls = transport_client(respond)
    with pytest.raises(RuntimeError) as caught:
        with provider.JevProvider(SETTINGS) as adapter:
            adapter.invoke(request_contexts["J1"])
    assert caught.value is error
    assert len(calls) == 1


@pytest.mark.parametrize("key", [None, "   "])
def test_missing_key_does_not_fall_back_to_sdk_environment(monkeypatch, key):
    monkeypatch.setenv("TYPESAFE_API_KEY", KEY)

    def forbidden(*args, **kwargs):
        raise AssertionError(
            "Missing credentials must be checked before SDK construction."
        )

    monkeypatch.setattr(provider, "TypeSafeClient", forbidden)
    settings = Settings(openrouter_api_key=key)
    for check in (provider.require_provider_credentials, provider.JevProvider):
        with pytest.raises(
            provider.ProviderConfigurationError, match="OpenRouter API key is required"
        ):
            check(settings)


@pytest.mark.parametrize("kind", ["J3", "J4"])
def test_diagnostic_wire_contract_and_original_metadata(transport_client, kind):
    from test_diagnostic_responses import body

    from expense_approval.diagnostic_requests import (
        DiagnosticRequest,
        J3Provenance,
        J4Provenance,
        SemanticEvidence,
    )
    from expense_approval.semantic_requests import EvidenceAnchor

    earlier = EvidenceAnchor("claim", "earlier", 1, "NEED_INFO", 2)
    accepted = EvidenceAnchor("claim", "accepted", 2, "NEED_INFO", 3)
    evidence = SemanticEvidence("Running shoes", "WELLNESS", "For running")
    request = (
        DiagnosticRequest(
            J3Provenance("J2_APPLICATION", "outcome", accepted, "outcome", "j2", "j1"),
            evidence,
        )
        if kind == "J3"
        else DiagnosticRequest(
            J4Provenance(
                "admission",
                accepted,
                "context",
                "obligation",
                earlier,
                earlier,
                "question",
                "question-v1",
                "Why?",
            ),
            evidence,
            evidence,
        )
    )
    data = body(request) | {"usage": {}, "id": "metadata-id", "provider": "TypeSafe"}
    text = "\n" + json.dumps(data, indent=2) + "\n"
    calls = transport_client(lambda _: httpx2.Response(200, text=text))
    with provider.JevProvider(SETTINGS) as adapter:
        observed = adapter.invoke(request)
    assert observed.response_json == text and observed.failure_code is None
    assert len(calls) == 1 and json.loads(calls[0].content) == request.to_request_dict()
