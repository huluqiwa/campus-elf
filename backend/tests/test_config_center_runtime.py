"""M6-SAAS-01A 配置目录、校验与运行时 Settings 叠层单元测试。"""

from __future__ import annotations

import base64
from uuid import UUID

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.config_center.catalog import MODEL_TYPE_DEFINITIONS
from app.config_center.errors import (
    ConfigValidationError,
    ReservedModelTypeError,
    UnknownModelTypeError,
)
from app.config_center.model_configs import (
    ensure_writable_model_type,
    normalize_api_key,
    normalize_base_url,
    normalize_model_name,
)
from app.config_center.runtime import (
    ModelConfigMeta,
    ResolvedModelConfig,
    apply_model_overlay,
    disabled_model_metas,
    disabled_settings,
    meta_fingerprint,
)

KEK_B64 = base64.b64encode(bytes(range(32))).decode()


def _base_settings() -> Settings:
    return Settings(
        _env_file=None,
        encryption_kek=KEK_B64,
        llm_api_key=SecretStr("env-llm-key"),
        llm_base_url="https://env-llm.test/v1",
        llm_model="env-model",
        tei_embed_url="http://env-embed.test",
        tei_rerank_url="http://env-rerank.test",
    )


def test_catalog_contains_three_writable_models_and_reserved_vlm() -> None:
    assert set(MODEL_TYPE_DEFINITIONS) == {"llm", "embedding", "rerank"}
    assert MODEL_TYPE_DEFINITIONS["llm"].provider == "openai_compat"
    assert MODEL_TYPE_DEFINITIONS["llm"].api_key_required is True
    assert MODEL_TYPE_DEFINITIONS["embedding"].provider == "tei"
    assert MODEL_TYPE_DEFINITIONS["embedding"].api_key_required is False
    assert MODEL_TYPE_DEFINITIONS["rerank"].api_key_required is False


def test_ensure_writable_model_type_rejects_reserved_and_unknown() -> None:
    ensure_writable_model_type("llm")
    with pytest.raises(ReservedModelTypeError) as reserved:
        ensure_writable_model_type("vlm")
    assert reserved.value.http_status == 422
    assert reserved.value.code == "MODEL_TYPE_RESERVED"
    with pytest.raises(UnknownModelTypeError):
        ensure_writable_model_type("tts")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" https://api.test/v1/ ", "https://api.test/v1"),
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
    ],
)
def test_normalize_base_url_accepts_http_and_trims(raw: str, expected: str) -> None:
    assert normalize_base_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "ftp://api.test/v1",
        "https://user:pass@api.test/v1",
        "https://api.test/v1?x=1",
        "https://api.test/v1#frag",
        "https://api.test/v1 bad",
        "http://:8080",
        "https://api.test:bad/v1",
    ],
)
def test_normalize_base_url_rejects_unsafe_values(raw: str) -> None:
    with pytest.raises(ConfigValidationError):
        normalize_base_url(raw)


def test_normalize_model_name_and_api_key() -> None:
    assert normalize_model_name(" deepseek-chat ") == "deepseek-chat"
    assert normalize_api_key(" FAKE_TEST_KEY_1234 ") == "FAKE_TEST_KEY_1234"
    with pytest.raises(ConfigValidationError):
        normalize_model_name("  ")
    with pytest.raises(ConfigValidationError):
        normalize_api_key("sk test")
    with pytest.raises(ConfigValidationError):
        normalize_api_key("  ")


def test_meta_fingerprint_changes_on_version_or_status() -> None:
    base = {t: ModelConfigMeta(model_type=t, status="unconfigured") for t in MODEL_TYPE_DEFINITIONS}
    active = dict(base)
    active["llm"] = ModelConfigMeta(
        model_type="llm",
        status="active",
        config_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        version=1,
        provider="openai_compat",
        base_url="https://api.test/v1",
        model_name="model-a",
        api_key_mask="****1234",
    )
    changed_version = dict(active)
    changed_version["llm"] = ModelConfigMeta(
        model_type="llm",
        status="active",
        config_id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        version=2,
        provider="openai_compat",
        base_url="https://api.test/v1",
        model_name="model-a",
        api_key_mask="****1234",
    )
    changed_mask = dict(active)
    changed_mask["llm"] = ModelConfigMeta(
        model_type="llm",
        status="active",
        config_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        version=1,
        provider="openai_compat",
        base_url="https://api.test/v1",
        model_name="model-a",
        api_key_mask="****5678",
    )
    revoked = dict(active)
    revoked["llm"] = ModelConfigMeta(model_type="llm", status="revoked")

    assert len({meta_fingerprint(base), meta_fingerprint(active), meta_fingerprint(changed_version), meta_fingerprint(changed_mask), meta_fingerprint(revoked)}) == 5


def test_apply_model_overlay_env_items_leave_settings_unchanged() -> None:
    settings = _base_settings()
    resolved = {
        "llm": ResolvedModelConfig(
            model_type="llm",
            source="env",
            provider="openai_compat",
            base_url=settings.llm_base_url or "",
            model_name=settings.llm_model or "",
            api_key=settings.llm_api_key,
        )
    }
    result = apply_model_overlay(settings, resolved)
    assert result is settings


def test_apply_model_overlay_db_values_override_without_mutating_base() -> None:
    settings = _base_settings()
    resolved = {
        "llm": ResolvedModelConfig(
            model_type="llm",
            source="db",
            provider="openai_compat",
            base_url="https://api.test/v1",
            model_name="db-model",
            api_key=SecretStr("FAKE_DB_KEY_1234"),
            version=2,
        ),
        "embedding": ResolvedModelConfig(
            model_type="embedding",
            source="db",
            provider="tei",
            base_url="http://embed.test",
            model_name="bge-m3",
            api_key=SecretStr("tei-embed-key"),
        ),
    }
    result = apply_model_overlay(settings, resolved)

    assert result is not settings
    assert result.llm_api_key is not None
    assert result.llm_api_key.get_secret_value() == "FAKE_DB_KEY_1234"
    assert result.llm_base_url == "https://api.test/v1"
    assert result.llm_model == "db-model"
    assert result.tei_embed_url == "http://embed.test"
    assert result.tei_embed_api_key is not None
    assert result.tei_embed_api_key.get_secret_value() == "tei-embed-key"
    assert result.tei_rerank_url == "http://env-rerank.test"
    # 原 Settings 不被污染
    assert settings.llm_api_key is not None
    assert settings.llm_api_key.get_secret_value() == "env-llm-key"
    assert settings.llm_model == "env-model"


def test_disabled_settings_clear_all_model_channels_and_metas_fail_closed() -> None:
    settings = _base_settings()
    disabled = disabled_settings(settings)

    assert disabled.llm_api_key is None
    assert disabled.llm_base_url is None
    assert disabled.llm_model is None
    assert disabled.tei_embed_url == ""
    assert disabled.tei_embed_api_key is None
    assert disabled.tei_rerank_url == ""
    assert disabled.tei_rerank_api_key is None
    metas = disabled_model_metas()
    assert {meta.status for meta in metas.values()} == {"revoked"}
    assert "llm" in meta_fingerprint(metas)


def test_resolved_config_repr_does_not_leak_secret() -> None:
    item = ResolvedModelConfig(
        model_type="llm",
        source="db",
        provider="openai_compat",
        base_url="https://api.test/v1",
        model_name="model",
        api_key=SecretStr("FAKE_SUPER_SECRET_KEY_9999"),
    )
    assert "FAKE_SUPER_SECRET_KEY_9999" not in repr(item)
    assert "FAKE_SUPER_SECRET_KEY_9999" not in str(item)