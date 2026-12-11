import dataclasses

import pytest

from invoice_ai.domain.approval import approval_complete, approvals_needed, fraud_flags
from invoice_ai.domain.decision import decide
from invoice_ai.domain.models import Issue


def issue(code: str) -> Issue:
    return Issue(code=code, field=None, severity="warning", message="m")


def test_fraud_signs_need_two_people() -> None:
    assert approvals_needed(fraud_flags([issue("total_mismatch")])) == 1
    assert approvals_needed(fraud_flags([issue("new_vendor_iban")])) == 2
    assert approvals_needed(fraud_flags([], ["vendor.name"])) == 2
    assert approvals_needed(fraud_flags([], ["total"])) == 1


def test_an_identity_editor_cannot_be_the_only_kind_of_approver() -> None:
    flags = fraud_flags([], ["vendor.iban"])
    assert not approval_complete(flags, {"alice"}, {"alice"})
    assert not approval_complete(flags, {"alice", "carol"}, {"alice", "carol"})
    assert approval_complete(flags, {"alice", "carol"}, {"alice"})
    assert approval_complete(frozenset(), {"alice"}, set())


@pytest.mark.parametrize(
    "code",
    [
        "iban_changed",
        "new_vendor_iban",
        "hidden_text",
        "text_layer_mismatch",
        "duplicate",
        "possible_duplicate",
    ],
)
def test_every_fraud_sign_needs_two_people(code: str) -> None:
    assert fraud_flags([issue(code)]) == {code}
    assert approvals_needed(fraud_flags([issue(code)])) == 2


@pytest.mark.parametrize("field", ["vendor.name", "vendor.vat_id", "vendor.iban"])
def test_every_identity_correction_needs_two_people(field: str) -> None:
    assert fraud_flags([], [field]) == {f"corrigé:{field}"}
    assert approvals_needed(fraud_flags([], [field])) == 2


def test_a_decision_cannot_be_changed_after_the_fact() -> None:
    decision = decide([])
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.status = "needs_review"  # type: ignore[misc]
