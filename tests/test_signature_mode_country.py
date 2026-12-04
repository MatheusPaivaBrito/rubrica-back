from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from core_api.modules.signature_request import database_workflow_service as workflow
from core_api.modules.signature_request.workflow_schema import SignatureMode


@pytest.mark.parametrize(("country", "paid", "expected", "default"), [
    ("BR", True, {"serpro_timestamp", "serproid"}, SignatureMode.SERPRO_TIMESTAMP),
    ("BR", False, {"evidence"}, SignatureMode.EVIDENCE),
    ("JP", True, {"evidence"}, SignatureMode.EVIDENCE),
    ("US", False, {"evidence"}, SignatureMode.EVIDENCE),
    (None, True, {"evidence", "serpro_timestamp", "serproid"}, SignatureMode.EVIDENCE),
])
def test_signature_modes_follow_workspace_country(monkeypatch, country, paid, expected, default):
    tenant = SimpleNamespace(id=uuid4(), country_code=country)
    db = Mock()
    db.get.return_value = tenant
    monkeypatch.setattr(workflow.billing_service, "signature_mode_enabled", lambda db, tenant_id, mode: paid or mode == "evidence")
    service = workflow.DatabaseSignatureWorkflowService

    assert {mode.value for mode in SignatureMode if service._signer_mode_available(db, tenant.id, mode.value)} == expected
    assert service._default_signer_mode(db, tenant) == default
