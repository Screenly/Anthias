"""The Device model drawing on System Info."""

from pathlib import Path
from unittest import mock

import pytest

import anthias_server.app
from anthias_common.device_helper import get_device_illustration

STATIC = Path(anthias_server.app.__file__).parent / 'static'


@pytest.mark.parametrize(
    ('model', 'arch', 'name'),
    [
        ('Raspberry Pi 2 Model B Rev 1.1', 'armv7l', 'pi2'),
        ('Raspberry Pi 3 Model B Plus Rev 1.3', 'aarch64', 'pi3'),
        ('Raspberry Pi 4 Model B Rev 1.5', 'aarch64', 'pi4'),
        ('Raspberry Pi 400 Rev 1.0', 'aarch64', 'pi4'),
        ('Raspberry Pi 5 Model B Rev 1.0', 'aarch64', 'pi5'),
        ('Raspberry Pi Compute Module 3 Plus Rev 1.0', 'aarch64', 'cm3'),
        ('Raspberry Pi Compute Module 4 Rev 1.1', 'aarch64', 'cm4'),
        ('Raspberry Pi Compute Module 5 Rev 1.0', 'aarch64', 'cm5'),
        ('Radxa ROCK 5B', 'aarch64', 'arm'),
        ('Dell OptiPlex 3060', 'x86_64', 'x86'),
        ('', 'riscv64', 'unknown'),
    ],
)
def test_illustration_matches_model(model: str, arch: str, name: str) -> None:
    with mock.patch('platform.machine', return_value=arch):
        path = get_device_illustration(model)
    assert path == f'img/devices/{name}.svg'
    assert (STATIC / path).is_file()
