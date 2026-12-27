"""NeuroEventPublisherMixin 发布逻辑。"""

from unittest.mock import MagicMock, patch

from app.neuro_bus.event_publisher_mixin import NeuroEventPublisherMixin


class _Dummy(NeuroEventPublisherMixin):
    pass


def test_publish_event_returns_event_id_when_bus_ok():
    mock_bus = MagicMock()
    with patch("app.neuro_bus.event_publisher_mixin.get_neuro_bus", return_value=mock_bus):
        eid = _Dummy()._publish_event("test.event", {"k": 1})
    mock_bus.publish.assert_called_once()
    event = mock_bus.publish.call_args.args[0]
    assert eid and eid == event.metadata.event_id
    assert event.metadata.source == "_Dummy"
    assert event.payload == {"k": 1, "source": "_Dummy"}


def test_publish_event_returns_empty_string_on_failure():
    with patch("app.neuro_bus.event_publisher_mixin.get_neuro_bus", side_effect=OSError("no bus")):
        eid = _Dummy()._publish_event("test.event", {})
    assert eid == ""
