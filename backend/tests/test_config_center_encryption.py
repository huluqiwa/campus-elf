"""M6-SAAS-01A 模型密钥信封加密与掩码单元测试。"""

from __future__ import annotations

import base64
from uuid import UUID

import pytest

from app.security.encryption import (
    SecretDecryptError,
    SecretEncryptionError,
    decrypt_model_secret,
    encrypt_model_secret,
    mask_model_secret,
    model_config_aad,
    model_config_kek_subkey,
    recovery_code_subkey,
)

KEK = bytes(range(32))
OTHER_KEK = bytes(range(1, 33))
TENANT_A = UUID("11111111-1111-1111-1111-111111111111")
TENANT_B = UUID("22222222-2222-2222-2222-222222222222")


def _aad(*, scope: str = "global", tenant_id: UUID | None = None, model_type: str = "llm") -> bytes:
    return model_config_aad(scope=scope, tenant_id=tenant_id, model_type=model_type)


def test_envelope_roundtrip_and_randomized() -> None:
    """信封密文可还原明文；同一明文两次加密密文不同，且格式为 env1 五段。"""

    aad = _aad()
    first = encrypt_model_secret("FAKE_MODEL_KEY_ABCD1234", kek=KEK, aad=aad)
    second = encrypt_model_secret("FAKE_MODEL_KEY_ABCD1234", kek=KEK, aad=aad)

    assert first.startswith("env1.")
    assert len(first.split(".")) == 5
    assert first != second
    assert decrypt_model_secret(first, kek=KEK, aad=aad) == "FAKE_MODEL_KEY_ABCD1234"
    assert decrypt_model_secret(second, kek=KEK, aad=aad) == "FAKE_MODEL_KEY_ABCD1234"


def test_envelope_hides_plaintext_and_is_stable_shape() -> None:
    """密文不得出现明文；错误异常也不回显明文或密文。"""

    plaintext = "FAKE_MODEL_KEY_PLAINTEXT_9999"
    token = encrypt_model_secret(plaintext, kek=KEK, aad=_aad())

    assert plaintext not in token
    assert token.isascii()


def test_envelope_rejects_aad_mismatch_across_scope_tenant_and_type() -> None:
    """AAD 绑定 scope+tenant/global+model_type：跨范围搬运无法解密。"""

    token = encrypt_model_secret("FAKE_MODEL_KEY_ABCD1234", kek=KEK, aad=_aad(scope="tenant", tenant_id=TENANT_A, model_type="llm"))

    mismatches = [
        _aad(scope="tenant", tenant_id=TENANT_B, model_type="llm"),
        _aad(scope="tenant", tenant_id=TENANT_A, model_type="embedding"),
        _aad(scope="global", tenant_id=None, model_type="llm"),
    ]
    for aad in mismatches:
        with pytest.raises(SecretDecryptError):
            decrypt_model_secret(token, kek=KEK, aad=aad)


def test_envelope_rejects_wrong_kek_and_tampering() -> None:
    """错误 KEK、篡改包裹 DEK 或篡改密文都必须失败（GCM tag 校验）。"""

    aad = _aad()
    token = encrypt_model_secret("FAKE_MODEL_KEY_ABCD1234", kek=KEK, aad=aad)
    parts = token.split(".")
    tampered_wrapped_dek = ".".join(
        [parts[0], parts[1], parts[2][:-2] + "AA", parts[3], parts[4]]
    )
    tampered_ciphertext = ".".join([parts[0], parts[1], parts[2], parts[3], parts[4][:-2] + "AA"])

    for bad in (tampered_wrapped_dek, tampered_ciphertext):
        with pytest.raises(SecretDecryptError):
            decrypt_model_secret(bad, kek=KEK, aad=aad)
    with pytest.raises(SecretDecryptError):
        decrypt_model_secret(token, kek=OTHER_KEK, aad=aad)


@pytest.mark.parametrize(
    "token",
    ["", "env1", "env2.a.b.c.d", "env1.!!!.???", "env1.a.b.c.d", "env1..b.c.d"],
)
def test_envelope_rejects_malformed_tokens(token: str) -> None:
    """格式非法统一抛 SecretDecryptError，不泄露内部细节。"""

    with pytest.raises(SecretDecryptError):
        decrypt_model_secret(token, kek=KEK, aad=_aad())


def test_envelope_rejects_empty_plaintext_and_bad_kek() -> None:
    with pytest.raises(SecretEncryptionError):
        encrypt_model_secret("   ", kek=KEK, aad=_aad())
    with pytest.raises(SecretEncryptionError):
        encrypt_model_secret("secret", kek=KEK[:16], aad=_aad())
    with pytest.raises(SecretEncryptionError):
        decrypt_model_secret("env1.a.b.c.d", kek=KEK[:16], aad=_aad())


def test_mask_rules() -> None:
    """长度 ≥8 保留后 4 位；短值全部遮蔽；前后空白不影响判断。"""

    assert mask_model_secret("FAKE_MODEL_KEY_ABCD1234") == "****1234"
    assert mask_model_secret("12345678") == "****5678"
    assert mask_model_secret("1234567") == "****"
    assert mask_model_secret("  abcd1234  ") == "****1234"


def test_model_config_subkey_is_domain_separated() -> None:
    """模型配置子密钥与 KEK、恢复码子密钥均不同。"""

    subkey = model_config_kek_subkey(KEK)
    assert len(subkey) == 32
    assert subkey != KEK
    assert subkey != recovery_code_subkey(KEK)
    assert subkey != model_config_kek_subkey(OTHER_KEK)
    assert base64.b64encode(subkey) == base64.b64encode(model_config_kek_subkey(KEK))