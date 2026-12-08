from deps import new_user_is_approved


def test_payments_on_flag_off_is_pending():
    assert new_user_is_approved(payment_enabled=True, auto_approve=False) is False


def test_payments_on_flag_on_is_approved():
    assert new_user_is_approved(payment_enabled=True, auto_approve=True) is True


def test_payments_off_is_approved_regardless():
    assert new_user_is_approved(payment_enabled=False, auto_approve=False) is True
    assert new_user_is_approved(payment_enabled=False, auto_approve=True) is True


def test_defaults_come_from_environment_flags(monkeypatch):
    import deps
    monkeypatch.setattr(deps, "PAYMENT_ENABLED", True)
    monkeypatch.setattr(deps, "AUTO_APPROVE_NEW_USERS", False)
    assert deps.new_user_is_approved() is False
    monkeypatch.setattr(deps, "AUTO_APPROVE_NEW_USERS", True)
    assert deps.new_user_is_approved() is True
