from datetime import UTC, datetime, timedelta
from decimal import Decimal

from haltwatch.lease import Lease, ModelPrice, RecentModels, cost_usd, parse_lease

GPT = ModelPrice(Decimal("2.5"), Decimal("10"), Decimal("1.25"))


def test_cost_matches_the_server_formula() -> None:
    # 1,000 in (200 cached) and 100 out: 800 x 2.5 + 200 x 1.25 + 100 x 10, per million
    assert cost_usd(GPT, 1000, 100, 200) == Decimal("0.00325")
    assert cost_usd(ModelPrice(Decimal(1), Decimal(1), None), 10, None, 20) == Decimal("0.00001")


def lease(amount: str | None = "0.01", **kwargs: object) -> Lease:
    return Lease(
        "lease-1",
        Decimal(amount) if amount else None,
        ttl=300.0,
        prices={"gpt-4o": GPT},
        asked={"gpt-4o"},
        granted_at=1000.0,
        **kwargs,  # type: ignore[arg-type]
    )


def test_spend_and_balance() -> None:
    held = lease()
    assert held.spend("gpt-4o", 1000, 100, 0) == Decimal("0.0035")
    assert held.balance == Decimal("0.0065") and held.consumed_usd == Decimal("0.0035")
    assert held.spend("mystery", 10_000, 10_000, 0) == 0  # unpriced models cost nothing locally


def test_needs_renewal() -> None:
    held = lease()
    assert not held.needs_renewal(1000.0, "gpt-4o")
    assert held.needs_renewal(1000.0 + 271, "gpt-4o")  # within 30 s of expiry
    assert held.needs_renewal(1000.0 + 241, None)  # older than 4 minutes
    assert held.needs_renewal(1000.0, "claude")  # a model we haven't asked about
    held.spend("gpt-4o", 10_000, 0, 0)  # $0.025 > the $0.01 balance
    assert held.needs_renewal(1000.0, "gpt-4o")
    unlimited = lease(None)
    unlimited.spend("gpt-4o", 10_000_000, 0, 0)
    assert not unlimited.needs_renewal(1000.0, "gpt-4o") and unlimited.balance is None


def test_asked_but_unpriced_models_do_not_renew_again() -> None:
    held = Lease("l", Decimal("1"), ttl=300.0, prices={}, asked={"mystery"}, granted_at=0.0)
    assert not held.needs_renewal(0.0, "mystery")


def test_parse_lease() -> None:
    now_wall = datetime(2026, 10, 10, tzinfo=UTC)
    data = {
        "lease_id": "lease-9",
        "amount_usd": "0.11272432",
        "expires_at": (now_wall + timedelta(minutes=5)).isoformat(),
        "prices": {
            "gpt-4o": {
                "input_per_mtok_usd": "2.5",
                "output_per_mtok_usd": "10",
                "cached_input_per_mtok_usd": None,
            }
        },
    }
    parsed = parse_lease(data, now=50.0, wall_now=now_wall, asked=["gpt-4o"])
    assert parsed.lease_id == "lease-9" and parsed.amount_usd == Decimal("0.11272432")
    assert parsed.expires_at == 350.0
    assert parsed.prices["gpt-4o"].cached_input_per_mtok is None
    unlimited = parse_lease(
        {"lease_id": "x", "amount_usd": None}, now=0.0, wall_now=now_wall, asked=[]
    )
    assert unlimited.unlimited


def test_recent_models_lists_the_twenty_most_recently_used() -> None:
    recent = RecentModels()
    assert recent.latest() == []
    for i in range(25):
        recent.use(f"m{i}")
    recent.use("m3")
    recent.use(None)
    latest = recent.latest()
    assert len(latest) == 20
    assert latest[0] == "m3" and latest[1] == "m24" and latest[-1] == "m6"


def test_parse_lease_tolerates_a_timestamp_without_a_zone() -> None:
    now_wall = datetime(2026, 10, 10, tzinfo=UTC)
    data = {"lease_id": "x", "amount_usd": "1", "expires_at": "2026-10-10T00:01:00"}
    assert parse_lease(data, now=0.0, wall_now=now_wall, asked=[]).expires_at == 300.0


def test_a_dated_response_model_is_priced_like_the_server_does() -> None:
    held = lease("1")
    # unpriced reported name: the requested model's price
    assert held.spend("gpt-4o-2024-08-06", 1000, 100, 0, requested="gpt-4o") == Decimal("0.0035")
    # no requested model: the reported name without its date suffix (both server forms)
    assert held.spend("gpt-4o-2024-08-06", 1000, 100, 0) == Decimal("0.0035")
    assert held.spend("gpt-4o@20240806", 1000, 100, 0) == Decimal("0.0035")
    assert held.spend("other-2024-08-06", 1000, 100, 0, requested="mystery") == Decimal(0)
    assert held.consumed_usd == Decimal("0.0105")


def test_a_spent_model_missing_from_the_prices_renews_the_lease() -> None:
    held = lease("1")
    assert not held.needs_renewal(1001.0, "gpt-4o")
    held.spend("gpt-4o-2024-08-06", 1000, 100, 0, requested="gpt-4o")
    assert held.needs_renewal(1001.0, "gpt-4o")  # renew, naming it


def test_a_spent_model_that_was_asked_or_priced_does_not_renew() -> None:
    held = Lease(
        "lease-1",
        Decimal("1"),
        ttl=300.0,
        prices={"gpt-4o": GPT},
        asked={"gpt-4o", "gpt-4o-2024-08-06"},
        granted_at=1000.0,
    )
    held.spend("gpt-4o-2024-08-06", 1000, 100, 0, requested="gpt-4o")
    held.spend("gpt-4o", 1000, 100, 0)
    assert not held.needs_renewal(1001.0, "gpt-4o")


def test_cost_usd_matches_the_server_with_cache_writes() -> None:
    price = ModelPrice(Decimal("1"), Decimal("5"), Decimal("0.1"), Decimal("1.25"))
    # 500 plain * 1 + 300 cached * 0.1 + 200 written * 1.25 + 100 output * 5, per million
    expected = (Decimal(500) + Decimal(300) * Decimal("0.1") + 250 + 500) / 1_000_000
    assert cost_usd(price, 1000, 100, 300, 200) == expected
    # cached and written together can't exceed the input
    assert cost_usd(price, 100, 0, 80, 80) == cost_usd(price, 100, 0, 80, 20)
    # no write rate: writes cost the input rate (the server's fallback)
    no_rate = ModelPrice(Decimal("2"), Decimal("0"), Decimal("0.5"))
    assert cost_usd(no_rate, 1000, 0, 300, 200) == Decimal("0.00155")
    assert cost_usd(no_rate, 1000, 0, 300) == cost_usd(no_rate, 1000, 0, 300, None)


def test_spend_charges_cache_writes() -> None:
    held = Lease(
        "l",
        Decimal("1"),
        ttl=300.0,
        prices={"m": ModelPrice(Decimal("1"), Decimal("5"), Decimal("0.1"), Decimal("1.25"))},
        asked={"m"},
        granted_at=0.0,
    )
    assert held.spend("m", 1000, 100, 300, cache_write=200) == Decimal("0.00128")
    assert held.consumed_usd == Decimal("0.00128")


def test_parse_lease_reads_the_cache_write_rate_and_remaining_budget() -> None:
    now_wall = datetime(2026, 10, 10, tzinfo=UTC)
    data = {
        "lease_id": "x",
        "amount_usd": "0.1",
        "remaining_usd": "0.75",
        "prices": {
            "claude-haiku-5-5": {
                "input_per_mtok_usd": "0.1",
                "output_per_mtok_usd": "0.5",
                "cached_input_per_mtok_usd": "0.01",
                "cache_write_input_per_mtok_usd": "0.125",
            },
            "gpt-4o": {
                "input_per_mtok_usd": "2.5",
                "output_per_mtok_usd": "10",
                "cache_write_input_per_mtok_usd": None,
            },
        },
    }
    parsed = parse_lease(data, now=0.0, wall_now=now_wall, asked=[])
    assert parsed.remaining_usd == Decimal("0.75")
    assert parsed.prices["claude-haiku-5-5"].cache_write_input_per_mtok == Decimal("0.125")
    assert parsed.prices["gpt-4o"].cache_write_input_per_mtok is None
    older = parse_lease({"lease_id": "x", "amount_usd": "1"}, now=0.0, wall_now=now_wall, asked=[])
    assert older.remaining_usd is None  # an older server sends no remaining budget
