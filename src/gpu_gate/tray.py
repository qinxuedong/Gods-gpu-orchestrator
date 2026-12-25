"""Windows 系统托盘控制（依赖可选的 pystray + pillow，缺失时优雅跳过）。"""
from __future__ import annotations

import threading
import webbrowser
from typing import Callable


def _make_icon_image(color: str):
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=color, outline=(255, 255, 255, 230), width=4)
    return img


class TrayController:
    """在独立后台线程运行系统托盘图标，提供打开看板/暂停释放/恢复/卸载/退出入口。"""

    def __init__(
        self,
        *,
        dashboard_url: str,
        on_pause: Callable[[], None],
        on_resume: Callable[[], None],
        on_unload: Callable[[], None],
        on_quit: Callable[[], None],
    ):
        self.dashboard_url = dashboard_url
        self._on_pause = on_pause
        self._on_resume = on_resume
        self._on_unload = on_unload
        self._on_quit = on_quit
        self._icon = None
        self._thread: threading.Thread | None = None
        self._last_color = ""

    def start(self) -> bool:
        try:
            import pystray
            from PIL import Image  # noqa: F401
        except Exception:
            return False

        menu = pystray.Menu(
            pystray.MenuItem("打开 Web 看板", lambda: webbrowser.open(self.dashboard_url), default=True),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("暂停 AI 并释放显存", lambda: self._on_pause()),
            pystray.MenuItem("恢复 AI 调度", lambda: self._on_resume()),
            pystray.MenuItem("立即全量卸载显存", lambda: self._on_unload()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出 gpu-gate", lambda: self._stop_and_quit()),
        )
        self._icon = pystray.Icon(
            "GodsGpuOrchestrator",
            _make_icon_image("#22c55e"),
            "Gods GPU Orchestrator (就绪)",
            menu,
        )
        self._last_color = "#22c55e"
        self._thread = threading.Thread(target=self._icon.run, daemon=True, name="gpu-gate-tray")
        self._thread.start()
        return True

    def update_state(self, *, preempted: bool, manual_paused: bool, busy: bool, title: str) -> None:
        if self._icon is None:
            return
        if manual_paused:
            color = "#eab308"  # 黄：人工暂停
        elif preempted:
            color = "#ef4444"  # 红：P0 抢占挂起
        elif busy:
            color = "#3b82f6"  # 蓝：AI 忙碌
        else:
            color = "#22c55e"  # 绿：空闲就绪
        try:
            self._icon.title = title[:120]
            if color != self._last_color:
                self._icon.icon = _make_icon_image(color)
                self._last_color = color
        except Exception:
            pass

    def _stop_and_quit(self) -> None:
        self.stop()
        self._on_quit()

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
