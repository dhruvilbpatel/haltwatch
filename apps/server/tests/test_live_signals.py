import json
import uuid

from haltwatch_server.live.signals import (
    ALL,
    MAX_IDS,
    RESYNC,
    Signal,
    build_payload,
    format_event,
    merge,
    parse_payload,
)

WS = uuid.UUID("0190a000-0000-7000-8000-000000000001")
A1 = uuid.UUID("0190a000-0000-7000-8000-0000000000a1")
R1 = uuid.UUID("0190a000-0000-7000-8000-0000000000b1")


def ids(n: int) -> list[uuid.UUID]:
    return [uuid.uuid4() for _ in range(n)]


def test_payload_round_trip() -> None:
    payload = build_payload(WS, [A1, A1], [R1])
    assert json.loads(payload) == {"w": str(WS), "a": [str(A1)], "r": [str(R1)]}
    assert parse_payload(payload) == (
        str(WS),
        Signal(agents=frozenset({str(A1)}), runs=frozenset({str(R1)})),
    )


def test_too_many_ids_become_all() -> None:
    payload = build_payload(WS, ids(MAX_IDS + 1), [])
    assert json.loads(payload) == {"w": str(WS), "all": True}
    assert parse_payload(payload) == (str(WS), ALL)


def test_the_largest_payload_fits_in_a_notify() -> None:
    payload = build_payload(WS, ids(MAX_IDS), ids(MAX_IDS))
    assert len(payload.encode()) < 8000  # Postgres rejects NOTIFY payloads of 8000 bytes


def test_garbage_payloads_are_ignored() -> None:
    for payload in [
        "not json",
        "[]",
        "{}",
        '{"w": "nope"}',
        '{"w": 5}',
        json.dumps({"w": str(WS), "a": ["nope"]}),
        json.dumps({"w": str(WS), "a": "x"}),
        json.dumps({"w": str(WS), "r": [1]}),
    ]:
        assert parse_payload(payload) is None, payload


def test_missing_lists_mean_empty() -> None:
    assert parse_payload(json.dumps({"w": str(WS)})) == (str(WS), Signal())


def test_merge_unions_and_escalates() -> None:
    a = Signal(agents=frozenset({"a"}), runs=frozenset({"r1"}))
    b = Signal(agents=frozenset({"b"}), runs=frozenset({"r1", "r2"}))
    assert merge([a, b]) == Signal(agents=frozenset({"a", "b"}), runs=frozenset({"r1", "r2"}))
    assert merge([a, ALL, b]) == ALL
    assert merge([a, ALL, RESYNC]) == RESYNC
    many = [Signal(runs=frozenset({str(i)})) for i in range(MAX_IDS + 1)]
    assert merge(many) == ALL


def test_format_event() -> None:
    assert format_event(RESYNC) == "event: resync\ndata: {}\n\n"
    assert format_event(ALL) == 'event: changes\ndata: {"all":true}\n\n'
    signal = Signal(agents=frozenset({"b", "a"}), runs=frozenset({"r"}))
    assert format_event(signal) == 'event: changes\ndata: {"agents":["a","b"],"runs":["r"]}\n\n'


def test_payload_carries_incidents_and_budgets_only_when_present() -> None:
    ws = "0190a000-0000-7000-8000-000000000001"
    inc = "0190a000-0000-7000-8000-0000000000c1"
    assert '"i"' not in build_payload(ws, [], [])
    assert '"b"' not in build_payload(ws, [], [])
    payload = build_payload(ws, [], [], incident_ids=[inc], budgets=True)
    parsed = parse_payload(payload)
    assert parsed is not None
    _, signal = parsed
    assert signal.incidents == frozenset({inc}) and signal.budgets is True


def test_merge_and_format_include_incidents_and_budgets() -> None:
    inc = "0190a000-0000-7000-8000-0000000000c1"
    merged = merge([Signal(incidents=frozenset({inc})), Signal(budgets=True)])
    assert merged.incidents == frozenset({inc}) and merged.budgets
    text = format_event(merged)
    assert '"incidents":["0190a000-0000-7000-8000-0000000000c1"]' in text
    assert '"budgets":true' in text
    assert '"incidents"' not in format_event(Signal())


def test_approval_ids_round_trip() -> None:
    p1 = uuid.UUID("0190a000-0000-7000-8000-0000000000c1")
    payload = build_payload(WS, [], [], approval_ids=[p1])
    assert json.loads(payload)["p"] == [str(p1)]
    parsed = parse_payload(payload)
    assert parsed is not None and parsed[1].approvals == frozenset({str(p1)})
    assert '"approvals":["' in format_event(parsed[1])


def test_the_largest_payload_with_approvals_fits() -> None:
    payload = build_payload(WS, ids(MAX_IDS), ids(MAX_IDS), ids(MAX_IDS), approval_ids=ids(MAX_IDS))
    assert len(payload.encode()) < 8000
