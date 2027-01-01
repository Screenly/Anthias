"""HDMI-CEC Python binding and its Redis-facing contract."""

from unittest import mock

import pytest

from anthias_server.lib import cec

native = pytest.importorskip('anthias_native.cec')


def test_enumeration_exposes_adapter_metadata() -> None:
    with mock.patch.object(
        native,
        'adapters',
        return_value=[('/dev/cec1', 'vc4', 'vc4-hdmi-1', 4, 0x2100, 0, 34)],
    ):
        (adapter,) = cec.CecAdapter.enumerate()
        assert adapter.node == '/dev/cec1'
        assert adapter.drm_card == 0
        assert adapter.drm_connector_id == 34
        assert adapter.has_link
        assert adapter.physical_address_str == '2.1.0.0'
        assert cec.available()


def test_no_link_adapter_still_counts_as_available() -> None:
    with mock.patch.object(
        native,
        'adapters',
        return_value=[
            ('/dev/cec0', 'vc4', 'vc4-hdmi-0', 4, 0xFFFF, None, None)
        ],
    ):
        (adapter,) = cec.CecAdapter.enumerate()
        assert not adapter.has_link
        assert adapter.physical_address_str == 'f.f.f.f'
        assert cec.available()


def test_available_is_false_without_adapters() -> None:
    with mock.patch.object(native, 'adapters', return_value=[]):
        assert not cec.available()


@pytest.mark.parametrize('status', list(cec.PowerStatus))
def test_power_status_keeps_the_viewer_vocabulary(
    status: cec.PowerStatus,
) -> None:
    with mock.patch.object(native, 'power_status', return_value=status.value):
        assert cec.power_status() is status


@pytest.mark.parametrize('on', [False, True])
def test_set_power_forwards_the_native_counts(on: bool) -> None:
    with mock.patch.object(
        native, 'set_power', return_value=(1, 2)
    ) as command:
        assert cec.set_power(on) == (1, 2)
    command.assert_called_once_with(on)


def test_busy_bus_raises_for_retry() -> None:
    with (
        mock.patch.object(native, 'set_power', return_value=None),
        pytest.raises(cec.CecBusyError),
    ):
        cec.set_power(True)


def test_client_budget_matches_native_backend() -> None:
    assert cec.MAX_OPERATION_S == native.MAX_OPERATION_S
