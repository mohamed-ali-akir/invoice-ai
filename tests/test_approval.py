from invoice_ai.domain.approval import approval_complete, approvals_needed, fraud_flags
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
