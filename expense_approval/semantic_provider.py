"""One synchronous JEV invocation; no admission, interpretation or retries."""

from dataclasses import dataclass
from types import TracebackType
from typing import Literal, Self

from typesafe_sdk import (
    RetryPolicy,
    TypeSafeAPIConnectionError,
    TypeSafeAPIError,
    TypeSafeAPIResponseValidationError,
    TypeSafeAPITimeoutError,
    TypeSafeClient,
)

from expense_approval.diagnostic_requests import DiagnosticRequest
from expense_approval.semantic_requests import _MODEL_VERSION, ConstructedRequest
from expense_approval.settings import Settings


@dataclass(frozen=True, slots=True, repr=False)
class ProviderResult:
    """Original successful HTTP text or a safe, existing capture failure code."""

    response_json: str | None = None
    failure_code: (
        Literal["TIMEOUT", "CONNECTION_ERROR", "INVALID_RESPONSE", "PROVIDER_ERROR"]
        | None
    ) = None

    def __post_init__(self):
        if (self.response_json is None) == (self.failure_code is None):
            raise ValueError("Exactly one response or failure code is required.")


class ProviderConfigurationError(ValueError):
    """Required local provider configuration is absent; no attempt was made."""


def require_provider_credentials(settings: Settings) -> None:
    """Pure check shared by provider preparation and conditional admission commit."""
    secret = settings.openrouter_api_key
    if secret is None or not secret.get_secret_value().strip():
        raise ProviderConfigurationError("An OpenRouter API key is required.")


class JevProvider:
    """Own an SDK client in a with block; construction validates configuration.

    Invocation accepts constructed request material, never dispatch authority.
    Callers must establish fresh admission and keep database transactions closed
    across this call. Successful SDK decoding does not imply semantic acceptance.
    """

    def __init__(self, settings: Settings):
        require_provider_credentials(settings)
        secret = settings.openrouter_api_key
        self._client = TypeSafeClient(
            api_key=secret.get_secret_value(),
            model=_MODEL_VERSION,
            base_url="https://openrouter.ai/api",
            timeout=30,
            retry=RetryPolicy(max_retries=0),
            compression=False,
        )

    def __enter__(self) -> Self:
        self._client.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._client.__exit__(exc_type, exc_value, traceback)

    def invoke(self, request: ConstructedRequest | DiagnosticRequest) -> ProviderResult:
        """Return raw text for application interpretation or a controlled failure.

        SDK-rejected responses use the failure channel. Do not reconstruct them
        from exception bodies or serialize the SDK's normalized answer objects.
        Unexpected errors propagate; provider error details are not returned.
        """
        try:
            response = self._client.system_one(**request.to_request_dict())
        except TypeSafeAPITimeoutError:
            return ProviderResult(failure_code="TIMEOUT")
        except TypeSafeAPIConnectionError:
            return ProviderResult(failure_code="CONNECTION_ERROR")
        except TypeSafeAPIResponseValidationError:
            return ProviderResult(failure_code="INVALID_RESPONSE")
        except TypeSafeAPIError:
            return ProviderResult(failure_code="PROVIDER_ERROR")
        return ProviderResult(response_json=response.raw_http_response.text)
