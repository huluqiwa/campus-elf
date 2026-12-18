"""M5-DEL-01/02/03 + APV-04 纯函数单元测试。"""

from uuid import uuid4

import pytest

from app.auth.principal import _is_readonly_path_allowed
from app.auth.service import _login_status_allowed
from app.auth.tokens import Realm
from app.personnel.account_admin import AccountAdminError, ensure_transition_allowed
from app.termination.service import (
    TerminationError,
    normalize_termination_reason,
    termination_request_fingerprint,
)


def test_reason_normalization_admin_required_and_trimmed() -> None:
    assert normalize_termination_reason("ADMIN", "  撤权理由  ") == "撤权理由"
    for bad in (None, "", "   ", "x" * 501):
        with pytest.raises(TerminationError) as excinfo:
            normalize_termination_reason("ADMIN", bad)
        assert excinfo.value.code == "ACCOUNT_TERMINATION_REASON_INVALID"
        assert excinfo.value.http_status == 422


def test_reason_normalization_self_optional() -> None:
    assert normalize_termination_reason("SELF", None) is None
    assert normalize_termination_reason("SELF", "   ") is None
    assert normalize_termination_reason("SELF", "  想注销  ") == "想注销"
    with pytest.raises(TerminationError) as excinfo:
        normalize_termination_reason("SELF", "x" * 501)
    assert excinfo.value.code == "ACCOUNT_TERMINATION_REASON_INVALID"


def test_fingerprint_stable_and_scope_sensitive() -> None:
    uid = uuid4()
    a = termination_request_fingerprint(scope="self", subject_user_id=uid, reason="想注销")
    b = termination_request_fingerprint(scope="self", subject_user_id=uid, reason="想注销")
    c = termination_request_fingerprint(scope="admin", subject_user_id=uid, reason="想注销")
    d = termination_request_fingerprint(scope="self", subject_user_id=uid, reason=None)
    assert a == b and len(a) == 64
    assert a != c and a != d


def test_retention_readonly_cannot_be_toggled_by_account_admin() -> None:
    for operation in ("activate", "deactivate"):
        with pytest.raises(AccountAdminError) as excinfo:
            ensure_transition_allowed("retention_readonly", operation=operation)
        assert excinfo.value.code == "ACCOUNT_IN_TERMINATION_RETENTION"
        assert excinfo.value.http_status == 409

@pytest.mark.parametrize(
    ("realm", "status", "expected"),
    [
        ("tenant", "active", True),
        ("tenant", "retention_readonly", True),
        ("tenant", "disabled", False),
        ("platform", "active", True),
        ("platform", "retention_readonly", False),
    ],
)
def test_login_status_allowed_matrix(realm: Realm, status: str, expected: bool) -> None:
    assert _login_status_allowed(realm, status) is expected


def test_readonly_path_allowlist_normalization() -> None:
    assert _is_readonly_path_allowed("/api/v1/auth/logout") is True
    assert _is_readonly_path_allowed("/api/v1/auth/logout/") is True
    assert _is_readonly_path_allowed("/api/v1/campus/leaves") is False
    assert _is_readonly_path_allowed("") is False
