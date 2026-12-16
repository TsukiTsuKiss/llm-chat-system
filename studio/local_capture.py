"""Capture a user-selected region on the local Wayland desktop."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import re
import subprocess
import threading
import time

from studio.image_input import validate_image_bytes

_LOCK = threading.Lock()
_MARKER = re.compile(r"MRS-CAPTURE-[0-9a-f]{32}\Z")
_GEOMETRY = re.compile(r"-?\d+,-?\d+ [1-9]\d*x[1-9]\d*\Z")


class CaptureError(ValueError):
    """A safe-to-display capture error."""


class CaptureCancelled(CaptureError):
    """The user cancelled selection."""


def _window_command(action: str, *matches: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["wlrctl", "toplevel", action, *matches],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CaptureError(f"ウィンドウ操作に失敗しました: {type(exc).__name__}") from exc


def _wait_for_window(matches: tuple[str, ...], state: str) -> bool:
    for _ in range(30):
        if _window_command("find", *matches, f"state:{state}").returncode == 0:
            return True
        time.sleep(0.1)
    return False


@contextmanager
def capture_local_region(marker: str) -> Iterator[bytes]:
    if not isinstance(marker, str) or not _MARKER.fullmatch(marker):
        raise CaptureError("撮影要求が不正です。")
    if not _LOCK.acquire(blocking=False):
        raise CaptureError("別の撮影が進行中です。")
    try:
        candidates: list[tuple[str, str]] = []
        for _ in range(30):
            windows = _window_command("list")
            if windows.returncode:
                raise CaptureError("ウィンドウ一覧を取得できません。")
            candidates = []
            for line in windows.stdout.splitlines():
                app_id, separator, title = line.partition(": ")
                if separator and app_id and marker in title:
                    candidates.append((app_id, title))
            if candidates:
                break
            time.sleep(0.1)
        if len(candidates) != 1:
            raise CaptureError("ブラウザーを特定できません。前面に出して再試行してください。")
        app_id, title = candidates[0]
        matches = (f"app_id:{app_id}", f"title:{title}")
        if _window_command("find", *matches, "state:active").returncode:
            raise CaptureError("ブラウザーを前面に出して再試行してください。")
        if _window_command("minimize", *matches, "state:active").returncode:
            raise CaptureError("ブラウザーを最小化できませんでした。")
        try:
            if not _wait_for_window(matches, "minimized"):
                raise CaptureError("ブラウザーの最小化を確認できませんでした。")
            try:
                selection = subprocess.run(
                    ["slurp"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    timeout=120, check=False,
                )
                if selection.returncode:
                    if selection.stderr.strip() == "selection cancelled":
                        raise CaptureCancelled("範囲選択をキャンセルしました。")
                    raise CaptureError("範囲選択に失敗しました。")
                geometry = selection.stdout.strip()
                if not _GEOMETRY.fullmatch(geometry):
                    raise CaptureError("選択範囲を取得できませんでした。")
                capture = subprocess.run(
                    ["grim", "-g", geometry, "-"], capture_output=True, timeout=15, check=False,
                )
                if capture.returncode:
                    raise CaptureError("選択範囲の撮影に失敗しました。")
                if validate_image_bytes(capture.stdout, "window-capture.png") != "image/png":
                    raise CaptureError("PNG 画像を取得できませんでした。")
            except FileNotFoundError as exc:
                raise CaptureError(f"必要なコマンドが見つかりません: {exc.filename}") from exc
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise CaptureError(f"範囲選択または撮影に失敗しました: {type(exc).__name__}") from exc
            yield capture.stdout
        finally:
            if _window_command("focus", *matches).returncode or not _wait_for_window(matches, "active"):
                raise CaptureError("ブラウザーを元に戻せませんでした。手動で開き直してください。")
    finally:
        _LOCK.release()
