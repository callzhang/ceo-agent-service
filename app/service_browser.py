"""Launch Ego Lite with a dedicated service profile."""

from pathlib import Path
import subprocess


EGO_APP = Path("/Applications/ego lite.app")
EGO_EXECUTABLE = EGO_APP / "Contents/MacOS/ego lite"


def launch_service_browser(
    playwright: object, profile_dir: Path, *, headless: bool = True, **kwargs: object
) -> object:
    if headless is not True:
        raise ValueError("service browsers must be headless")
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        executable_path=str(EGO_EXECUTABLE),
        headless=True,
        ignore_default_args=["--use-mock-keychain", "--password-store=basic"],
        **kwargs,
    )


def open_service_browser_login(profile_dir: Path, url: str) -> None:
    profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    subprocess.run(
        [
            "/usr/bin/open", "-n", "-a", str(EGO_APP), "--args",
            f"--user-data-dir={profile_dir}", "--no-first-run",
            "--no-default-browser-check", url,
        ],
        check=True,
    )
