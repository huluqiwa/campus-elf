"""M5-DEL-01/02/03 + APV-04 纯函数单元测试。"""

from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.auth.principal import (
    _is_readonly_path_allowed,
    _parse_bearer,
    _platform_identity,
    _tenant_identity,
)
from app.auth.service import _login_status_allowed
from app.auth.tokens import Realm
from app.personnel.account_admin import AccountAdminError, ensure_transition_allowed
from app.termination.service import (
    TerminationError,
    adjust_retention_end,
    normalize_extend_days,
    normalize_required_reason,
    normalize_termination_reason,
    termination_request_fingerprint,
    transition_request_fingerprint,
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
    assert _is_readonly_path_allowed("/api/v1/campus/account-termination/appeal") is True
    assert _is_readonly_path_allowed("/api/v1/campus/account-termination/appeal/") is True
    assert _is_readonly_path_allowed("/api/v1/campus/leaves") is False
    assert _is_readonly_path_allowed("") is False


def test_required_reason_and_extend_days_validation() -> None:
    assert normalize_required_reason("  申诉理由  ") == "申诉理由"
    for bad in (None, "", "   ", "x" * 501):
        with pytest.raises(TerminationError) as excinfo:
            normalize_required_reason(bad)
        assert excinfo.value.code == "ACCOUNT_TERMINATION_REASON_INVALID"
        assert excinfo.value.field == "reason"
    for good in (0, 30):
        assert normalize_extend_days(good) == good
    for bad_days in (-1, 31):
        with pytest.raises(TerminationError) as excinfo2:
            normalize_extend_days(bad_days)
        assert excinfo2.value.code == "ACCOUNT_TERMINATION_EXTEND_INVALID"
        assert excinfo2.value.field == "extend_days"


def test_adjust_retention_end_shifts_pause_and_extra_days() -> None:
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    end = now + timedelta(days=5)
    paused_from = now - timedelta(hours=3)
    assert adjust_retention_end(end, paused_from, now) == end + timedelta(hours=3)
    assert adjust_retention_end(end, paused_from, now, extend_days=2) == (
        end + timedelta(hours=3, days=2)
    )
    assert adjust_retention_end(end, None, now) == end
    assert adjust_retention_end(end, now + timedelta(minutes=5), now) == end


def test_transition_fingerprint_stable_and_payload_sensitive() -> None:
    actor = uuid4()
    term = uuid4()
    first = transition_request_fingerprint(
        scope="freeze", actor_id=actor, termination_id=term, reason="核实中"
    )
    second = transition_request_fingerprint(
        scope="freeze", actor_id=actor, termination_id=term, reason="核实中"
    )
    other = transition_request_fingerprint(
        scope="freeze", actor_id=actor, termination_id=term, reason="核实中", extra="0"
    )
    assert first == second and len(first) == 64
    assert first != other


class _EmptyResult:
    def mappings(self) -> "_EmptyResult":
        return self

    def one_or_none(self) -> None:
        return None


class _EmptySession:
    async def execute(self, *args: Any, **kwargs: Any) -> _EmptyResult:
        return _EmptyResult()


def test_parse_bearer_rejects_blank_token() -> None:
    with pytest.raises(HTTPException) as excinfo:
        _parse_bearer("Bearer   ")
    assert excinfo.value.status_code == 401
    with pytest.raises(HTTPException) as excinfo2:
        _parse_bearer(None)
    assert excinfo2.value.status_code == 401


@pytest.mark.asyncio
async def test_identity_missing_rows_unauthorized() -> None:
    for loader in (_tenant_identity, _platform_identity):
        with pytest.raises(HTTPException) as excinfo:
            await loader(cast(Any, _EmptySession()), uuid4())
        assert excinfo.value.status_code == 401
