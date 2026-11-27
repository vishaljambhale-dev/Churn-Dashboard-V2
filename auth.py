"""Simple single-user login logic (interim, until a proper identity provider is added).

Pure Python, no Streamlit imports, so it can be unit-tested.
The user id and password come from the app's secrets, never from source code.
"""
import hmac
import time

MIN_PASSWORD_LENGTH = 12
MAX_FAILURES = 5
LOCKOUT_SECONDS = 300


def credentials_configured(user_id, password) -> bool:
    """Fail closed: refuse to run with a missing id or a weak/short password."""
    return (
        isinstance(user_id, str) and bool(user_id.strip())
        and isinstance(password, str) and len(password) >= MIN_PASSWORD_LENGTH
    )


def verify_credentials(user_in, password_in, user_cfg, password_cfg) -> bool:
    """Constant-time comparison of both fields (no short-circuit, so timing doesn't reveal which was wrong)."""
    user_ok = hmac.compare_digest((user_in or "").encode("utf-8"), (user_cfg or "").encode("utf-8"))
    pass_ok = hmac.compare_digest((password_in or "").encode("utf-8"), (password_cfg or "").encode("utf-8"))
    return user_ok & pass_ok


class LoginThrottle:
    """Process-wide lockout: after MAX_FAILURES wrong attempts, refuse all logins for LOCKOUT_SECONDS.

    Deliberately global (not per browser session): a new session or tab cannot reset it.
    Trade-off: anyone who finds the URL can lock the real user out for a few minutes.
    """

    def __init__(self, max_failures=MAX_FAILURES, lockout_seconds=LOCKOUT_SECONDS, clock=time.monotonic):
        self.max_failures = max_failures
        self.lockout_seconds = lockout_seconds
        self._clock = clock
        self._failures = 0
        self._locked_until = 0.0

    def seconds_locked(self) -> int:
        remaining = self._locked_until - self._clock()
        return int(remaining) + 1 if remaining > 0 else 0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.max_failures:
            self._locked_until = self._clock() + self.lockout_seconds
            self._failures = 0

    def record_success(self) -> None:
        self._failures = 0
        self._locked_until = 0.0
