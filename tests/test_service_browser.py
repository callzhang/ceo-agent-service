from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.service_browser import EGO_APP, EGO_EXECUTABLE, launch_service_browser


def test_background_browser_uses_ego_and_preserves_the_dedicated_profile(tmp_path):
    profile = tmp_path / "profile"
    cookies = profile / "Default" / "Cookies"
    cookies.parent.mkdir(parents=True)
    cookies.write_bytes(b"dedicated session")
    launch = Mock(return_value="context")
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

    assert launch_service_browser(playwright, profile, locale="zh-CN") == "context"

    launch.assert_called_once_with(
        user_data_dir=str(profile),
        executable_path=str(EGO_EXECUTABLE),
        headless=True,
        ignore_default_args=["--use-mock-keychain", "--password-store=basic"],
        locale="zh-CN",
    )
    assert EGO_EXECUTABLE == EGO_APP / "Contents/MacOS/ego lite"
    assert cookies.read_bytes() == b"dedicated session"
    with pytest.raises(ValueError, match="headless"):
        launch_service_browser(playwright, profile, headless=False)
