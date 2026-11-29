"""Model providers: OpenAI-compatible endpoints and AWS Bedrock."""

from __future__ import annotations

from typing import Any, Iterable

from langchain_core.language_models.chat_models import BaseChatModel

from .config import Settings


def _mantle_base_url(region: str) -> str:
    return f"https://bedrock-mantle.{region}.api.aws/v1"


def bedrock_model(settings: Settings, model_id: str | None = None) -> BaseChatModel:
    """AWS Bedrock via Converse, or Bedrock Mantle's OpenAI-compatible API."""
    from langchain_openai import ChatOpenAI

    model = model_id or settings.bedrock_model
    region = settings.bedrock_region or settings.aws_region
    use_mantle = (
        settings.bedrock_transport.lower() == "mantle"
        or (not settings.aws_access_key_id and bool(settings.bedrock_bearer_token))
    )
    if use_mantle:
        return ChatOpenAI(
            model=model,
            api_key=settings.bedrock_bearer_token or "bedrock",
            base_url=settings.bedrock_endpoint_url or _mantle_base_url(region),
            temperature=0,
            streaming=True,
            max_retries=3,
            timeout=300,
        )

    from langchain_aws import ChatBedrockConverse

    credentials: dict[str, str] = {}
    if settings.aws_access_key_id:
        credentials["aws_access_key_id"] = settings.aws_access_key_id
    if settings.aws_secret_access_key:
        credentials["aws_secret_access_key"] = settings.aws_secret_access_key
    if settings.aws_session_token:
        credentials["aws_session_token"] = settings.aws_session_token
    kwargs: dict[str, Any] = {
        "model_id": model,
        "region_name": region,
        "temperature": 0,
        "max_tokens": 32_000,
        "streaming": True,
    }
    if credentials:
        kwargs["credentials_profile_name"] = None
        kwargs["client"] = None
        kwargs["aws_access_key_id"] = credentials.get("aws_access_key_id")
        kwargs["aws_secret_access_key"] = credentials.get("aws_secret_access_key")
        kwargs["aws_session_token"] = credentials.get("aws_session_token")
    if settings.bedrock_endpoint_url:
        kwargs["endpoint_url"] = settings.bedrock_endpoint_url
    return ChatBedrockConverse(**kwargs)


def openai_model(settings: Settings, model_id: str | None = None) -> BaseChatModel:
    """Any OpenAI endpoint: api.openai.com, the WireUp free-model relay, vLLM, Ollama."""
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=model_id or settings.openai_model,
        api_key=settings.openai_api_key or "unused",
        base_url=settings.openai_base_url or None,
        temperature=0,
        streaming=True,
        max_retries=3,
        timeout=300,
    )


def build_model(
    settings: Settings, provider: str | None = None, model_id: str | None = None
) -> BaseChatModel:
    choice = (provider or settings.provider).lower()
    if choice == "openai":
        return openai_model(settings, model_id)
    if choice == "bedrock":
        return bedrock_model(settings, model_id)
    if choice == "auto":
        candidates: list[BaseChatModel] = []
        if settings.openai_configured():
            candidates.append(openai_model(settings, model_id))
        if settings.bedrock_configured():
            candidates.append(bedrock_model(settings, model_id))
        if not candidates:
            raise RuntimeError(
                "No model configured. Set OPENAI_API_KEY / RELAY_TOKEN or AWS credentials."
            )
        primary = candidates[0]
        return primary.with_fallbacks(candidates[1:]) if len(candidates) > 1 else primary
    raise ValueError(f"Unknown provider {choice!r}; use openai, bedrock, or auto")


def provider_status(settings: Settings) -> dict[str, Any]:
    return {
        "selection": settings.provider,
        "openai_configured": settings.openai_configured(),
        "openai_model": settings.openai_model,
        "openai_base_url": settings.openai_base_url or None,
        "bedrock_configured": settings.bedrock_configured(),
        "bedrock_model": settings.bedrock_model,
        "bedrock_transport": settings.bedrock_transport,
        "region": settings.bedrock_region or settings.aws_region,
        "models": [item["id"] for item in settings.model_catalog()],
    }


def bind_tools(model: BaseChatModel, tools: Iterable[Any]) -> BaseChatModel:
    """Bind tools to a model, including a with_fallbacks wrapper."""
    bound = model.bind_tools(list(tools))
    fallbacks = getattr(model, "fallbacks", None)
    if fallbacks:
        # with_fallbacks keeps the original runnable; bind on each model in turn.
        bound = model.bind_tools(list(tools))
    return bound
