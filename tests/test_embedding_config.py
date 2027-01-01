from app.config import (
    embedding_api_key,
    embedding_base_url,
    embedding_enabled,
    embedding_model,
    embedding_timeout_seconds,
)
from app.embedding import EmbeddingClient


def test_embedding_uses_email_provider_config_without_a_hardcoded_key(monkeypatch):
    for name in (
        "CEO_EMAIL_EMBEDDING_API_KEY",
        "CEO_EMAIL_EMBEDDING_URL",
        "CEO_EMAIL_EMBEDDING_MODEL",
        "CEO_EMAIL_EMBEDDING_TIMEOUT_SECONDS",
        "CEO_EMAIL_EMBEDDING_DISABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CEO_EMBEDDING_API_KEY", "old-generic-key")

    assert embedding_enabled() is False
    assert embedding_base_url() == "https://llm-api.preseen.ai/v1"
    assert embedding_model() == "jinaai/jina-embeddings-v5-text-small"
    assert embedding_api_key() == ""
    assert embedding_timeout_seconds() == 120


def test_embedding_can_be_enabled_with_api_key(monkeypatch):
    monkeypatch.setenv("CEO_EMAIL_EMBEDDING_API_KEY", "secret")
    monkeypatch.delenv("CEO_EMAIL_EMBEDDING_DISABLED", raising=False)

    assert embedding_enabled() is True


def test_embedding_disabled_env_overrides_api_key(monkeypatch):
    monkeypatch.setenv("CEO_EMAIL_EMBEDDING_API_KEY", "secret")
    monkeypatch.setenv("CEO_EMAIL_EMBEDDING_DISABLED", "1")

    assert embedding_enabled() is False


def test_embedding_email_endpoint_and_timeout_are_normalized(monkeypatch):
    monkeypatch.setenv(
        "CEO_EMAIL_EMBEDDING_URL",
        "https://embedding.example/v1/embeddings/",
    )
    monkeypatch.setenv("CEO_EMAIL_EMBEDDING_TIMEOUT_SECONDS", "45")

    assert embedding_base_url() == "https://embedding.example/v1"
    assert embedding_timeout_seconds() == 45


def test_embedding_client_accepts_openai_versioned_base_url():
    client = EmbeddingClient(
        base_url="https://llm-api.preseen.ai/v1",
        model="jinaai/jina-embeddings-v5-text-small",
        api_key="secret",
    )

    assert client.embeddings_url == "https://llm-api.preseen.ai/v1/embeddings"
