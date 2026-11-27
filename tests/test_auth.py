import pytest

from auth import LoginThrottle, credentials_configured, verify_credentials


def test_credentials_must_be_configured_and_strong():
    assert credentials_configured("desk", "a-long-password-1")
    assert not credentials_configured(None, "a-long-password-1")
    assert not credentials_configured("  ", "a-long-password-1")
    assert not credentials_configured("desk", "short")
    assert not credentials_configured("desk", None)
    assert not credentials_configured("desk", 123456789012)


def test_verify_requires_both_fields_exact():
    assert verify_credentials("desk", "pw-correct-123", "desk", "pw-correct-123")
    assert not verify_credentials("desk", "wrong", "desk", "pw-correct-123")
    assert not verify_credentials("other", "pw-correct-123", "desk", "pw-correct-123")
    assert not verify_credentials("DESK", "pw-correct-123", "desk", "pw-correct-123")   # case-sensitive
    assert not verify_credentials("", "", "desk", "pw-correct-123")
    assert not verify_credentials(None, None, "desk", "pw-correct-123")


def test_verify_handles_non_ascii_without_crashing():
    assert verify_credentials("d\u00e9sk", "p\u00e4ss-word-123", "d\u00e9sk", "p\u00e4ss-word-123")
    assert not verify_credentials("desk", "p\u00e4ss-word-123", "desk", "pass-word-123")


class FakeClock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def test_lockout_after_max_failures_then_expires():
    clock = FakeClock()
    th = LoginThrottle(max_failures=3, lockout_seconds=60, clock=clock)
    for _ in range(2):
        th.record_failure()
    assert th.seconds_locked() == 0
    th.record_failure()
    assert 0 < th.seconds_locked() <= 61
    clock.t += 30
    assert th.seconds_locked() > 0
    clock.t += 31
    assert th.seconds_locked() == 0


def test_success_resets_failure_count():
    th = LoginThrottle(max_failures=3, lockout_seconds=60, clock=FakeClock())
    th.record_failure(); th.record_failure()
    th.record_success()
    th.record_failure(); th.record_failure()
    assert th.seconds_locked() == 0
