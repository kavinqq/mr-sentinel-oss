"""Test helper: hold the clock still, so fixtures with fixed dates do not age out of
the 90-day scoring window (2026-12: 25 tests began failing with no code change)."""
from contextlib import ExitStack, contextmanager
from datetime import datetime
from unittest import mock


@contextmanager
def frozen(at: datetime, *modules):
    """`datetime.now()` returns `at` in each of `modules` that did `from datetime import datetime`."""
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz else at.astimezone().replace(tzinfo=None)

    with ExitStack() as patches:
        for module in modules:
            patches.enter_context(mock.patch.object(module, "datetime", Frozen))
        yield
