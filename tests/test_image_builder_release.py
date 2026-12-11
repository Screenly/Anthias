"""The host agent's Sentry release matches the containers'."""

from __future__ import annotations

from anthias_common.version import get_anthias_release as runtime_release
from tools.image_builder.utils import get_anthias_release


def test_build_release_matches_the_runtime_release() -> None:
    assert get_anthias_release() == runtime_release()
