"""Cross-platform desktop notifications (macOS, Windows, Linux)."""

from __future__ import annotations

import shutil
import subprocess
import sys


def _escape_applescript(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _escape_ps_single(text: str) -> str:
    return text.replace("'", "''")


def notify_desktop(title: str, message: str) -> None:
    """Send a best-effort desktop notification and terminal bell without raising."""
    if sys.stdout is not None:
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except OSError:
            pass

    if sys.platform == "darwin":
        osascript = shutil.which("osascript")
        if not osascript:
            return
        script = (
            f'display notification "{_escape_applescript(message)}" '
            f'with title "{_escape_applescript(title)}"'
        )
        try:
            subprocess.run(
                [osascript, "-e", script],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
        return

    if sys.platform == "win32":
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not powershell:
            return
        t_ps = _escape_ps_single(title)
        m_ps = _escape_ps_single(message)
        ps_script = (
            "if (Get-Module -ListAvailable -Name BurntToast) { "
            f"New-BurntToastNotification -Text '{t_ps}', '{m_ps}' "
            "} else { "
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
            "$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
            "$textNodes = $template.GetElementsByTagName('text'); "
            f"$textNodes.Item(0).AppendChild($template.CreateTextNode('{t_ps}')) > $null; "
            f"$textNodes.Item(1).AppendChild($template.CreateTextNode('{m_ps}')) > $null; "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($template); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Colab Monitor').Show($toast) "
            "}"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-Command", ps_script],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=6,
                creationflags=creationflags,
                check=False,
            )
        except Exception:
            pass
        return

    # Linux / other POSIX desktops
    notify_send = shutil.which("notify-send")
    if notify_send:
        try:
            subprocess.run(
                [notify_send, title, message],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except Exception:
            pass
