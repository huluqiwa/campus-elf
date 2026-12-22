"""TD-564 平台复核纯逻辑单测：请求指纹与状态/事件常量。"""

from typing import Any
from uuid import uuid4

from app.db.models.termination import (
    ACTIVE_TERMINATION_STATUSES,
    EVENT_TYPES,
    TERMINATION_PENDING_SAAS_REVIEW,
    TERMINATION_STATUSES,
)
from app.termination.saas_review import saas_review_fingerprint


def test_saas_review_status_and_event_constants_wired() -> None:
    assert TERMINATION_PENDING_SAAS_REVIEW == "PENDING_SAAS_REVIEW"
    assert TERMINATION_PENDING_SAAS_REVIEW in TERMINATION_STATUSES
    assert TERMINATION_PENDING_SAAS_REVIEW in ACTIVE_TERMINATION_STATUSES
    assert "saas_approved" in EVENT_TYPES
    assert "saas_rejected" in EVENT_TYPES


def test_saas_review_fingerprint_stable_and_sensitive_to_each_field() -> None:
    tenant_id = uuid4()
    termination_id = uuid4()
    platform_user_id = uuid4()
    kwargs: dict[str, Any] = {
        "tenant_id": tenant_id,
        "termination_id": termination_id,
        "platform_user_id": platform_user_id,
        "decision": "approve",
        "reason": "核实离职材料",
    }
    fingerprint = saas_review_fingerprint(**kwargs)
    assert len(fingerprint) == 64
    assert fingerprint == saas_review_fingerprint(**kwargs)

    assert fingerprint != saas_review_fingerprint(**{**kwargs, "tenant_id": uuid4()})
    assert fingerprint != saas_review_fingerprint(**{**kwargs, "termination_id": uuid4()})
    assert fingerprint != saas_review_fingerprint(**{**kwargs, "platform_user_id": uuid4()})
    assert fingerprint != saas_review_fingerprint(**{**kwargs, "decision": "reject"})
    assert fingerprint != saas_review_fingerprint(**{**kwargs, "reason": "核实离职材料 "})
