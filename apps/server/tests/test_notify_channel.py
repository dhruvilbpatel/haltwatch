from haltwatch_server.notify.channel import Action, Link, Message


def test_message_round_trips_without_actions() -> None:
    msg = Message(
        title="Resolved",
        lines=("Check-ins resumed",),
        severity="info",
        link=Link("Open in Haltwatch", "https://haltwatch.example/w/1/incidents/2"),
        path="/w/1/incidents/2",
        actions=((Action("acknowledge", "Acknowledge", "a:xyz"),),),
    )
    back = Message.from_json(msg.to_json())
    assert back == Message(
        title="Resolved",
        lines=("Check-ins resumed",),
        severity="info",
        link=Link("Open in Haltwatch", "https://haltwatch.example/w/1/incidents/2"),
        path="/w/1/incidents/2",
    )
    assert "actions" not in msg.to_json()


def test_from_json_tolerates_missing_fields() -> None:
    assert Message.from_json({"title": "Test"}) == Message(title="Test")


def test_block_and_after_round_trip() -> None:
    from haltwatch_server.notify.channel import Message

    msg = Message(title="t", block=("a",), after=("b",))
    back = Message.from_json(msg.to_json())
    assert back.block == ("a",) and back.after == ("b",)
    old = Message.from_json({"title": "t", "lines": ["x"]})
    assert old.block == () and old.after == ()
