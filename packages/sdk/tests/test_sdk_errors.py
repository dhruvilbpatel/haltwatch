import haltwatch
from haltwatch.errors import AgentKilled, BudgetExceeded, ToolDenied, stopped_by


def wrapped(inner: BaseException, *, depth: int, via: str = "cause") -> BaseException:
    error = inner
    for level in range(depth):
        outer = RuntimeError(f"wrapper {level}")
        setattr(outer, f"__{via}__", error)
        error = outer
    return error


def test_a_stop_is_its_own_stop() -> None:
    stop = BudgetExceeded("Stopped by Haltwatch: run budget exhausted")
    assert stopped_by(stop) is stop
    assert haltwatch.stopped_by is stopped_by


def test_found_through_cause_and_context() -> None:
    stop = AgentKilled("Killed by Haltwatch")
    assert stopped_by(wrapped(stop, depth=1)) is stop
    assert stopped_by(wrapped(stop, depth=3, via="context")) is stop


def test_found_ten_levels_down_but_not_eleven() -> None:
    stop = ToolDenied("Denied by Haltwatch")
    assert stopped_by(wrapped(stop, depth=10)) is stop
    assert stopped_by(wrapped(stop, depth=11)) is None


def test_none_and_plain_errors_and_cycles() -> None:
    assert stopped_by(None) is None
    assert stopped_by(ValueError("not ours")) is None
    a, b = RuntimeError("a"), RuntimeError("b")
    a.__context__, b.__context__ = b, a
    assert stopped_by(a) is None
