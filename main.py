#!/usr/bin/env python3
"""
iRacing live telemetry plotter (Pygame version)
- Speed (mph) on left Y-axis
- Throttle/Brake (%) on right Y-axis
- Fades older laps
- Efficient: no Matplotlib, all Pygame drawing
Requirements: pyirsdk, pygame
"""

from __future__ import annotations

# Try to set DPI
import ctypes

try:
    # Best: per-monitor v2 awareness (Win10+)
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        # Fallback: per-monitor awareness (Win8.1+)
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # 2 = PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        # Legacy fallback
        ctypes.windll.user32.SetProcessDPIAware()

import time
from collections import deque
from typing import List, Dict, Any, Tuple, Optional


import pygame
from pygame._sdl2 import Window
import irsdk  # pyirsdk

# -------------------- Config --------------------

WIDTH, HEIGHT = 1200, 600
FPS = 60
TICK_HZ = 60  # how often we sample telemetry
KMH_TO_MPH = 0.621371
MS_TO_MPH = 2.23694

LEFT_MARGIN = 30
RIGHT_MARGIN = 30
TOP_MARGIN = 40
BOTTOM_MARGIN = 60

# Plot ranges
SPEED_MIN, SPEED_MAX = 30.0, 125.0  # mph
INPUT_MIN, INPUT_MAX = 0.0, 100.0  # % (throttle/brake are 0..1 -> *100)

MAX_LAPS = 5

# Colors (RGBA allowed on SRCALPHA surfaces)
COL_BG = (18, 18, 22)
COL_GRID = (60, 60, 70)
COL_AXES = (200, 200, 210)
COL_TEXT = (220, 220, 230)
COL_SPEED = (80, 160, 255)
COL_BRAKE = (255, 90, 90)
COL_THROTTLE = (120, 220, 120)

# Set to an IBT path to replay, or None for live
TEST_FILE = None
# e.g. TEST_FILE = r"C:\Users\You\Documents\iRacing\telemetry\example.ibt"

# -------------------- Helpers --------------------


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def scale_x(lap_pct: float, plot_w: int) -> int:
    # lap_pct is 0..1
    return int(lap_pct * plot_w)


def scale_speed_y(mph: float, plot_h: int) -> int:
    # y goes down on screen; invert so higher mph plots higher up
    t = (mph - SPEED_MIN) / (SPEED_MAX - SPEED_MIN)
    t = clamp(t, 0.0, 1.0)
    return int((1.0 - t) * plot_h)


def scale_input_y(pct: float, plot_h: int) -> int:
    t = (pct - INPUT_MIN) / (INPUT_MAX - INPUT_MIN)
    t = clamp(t, 0.0, 1.0)
    return int((1.0 - t) * plot_h)


def rgba(c: Tuple[int, int, int], a: int) -> Tuple[int, int, int, int]:
    return (c[0], c[1], c[2], a)


# -------------------- App --------------------


class TelemetryApp:
    def __init__(self) -> None:
        pygame.init()
        pygame.display.set_caption("iRacing Telemetry (Pygame)")
        self.screen = pygame.display.set_mode((WIDTH, HEIGHT), flags=0)
        hwnd = pygame.display.get_wm_info()["window"]
        # Get DPI for this window (96 is 100%)
        GetDpiForWindow = ctypes.windll.user32.GetDpiForWindow
        GetDpiForWindow.restype = ctypes.c_uint
        dpi = GetDpiForWindow(hwnd)
        scale = dpi / 96.0
        print(f"DPI={dpi}, scale={scale:.3f}")

        self.win = Window.from_display_module()
        self.win.opacity = 0.7
        self.clock = pygame.time.Clock()
        self.font = pygame.font.SysFont("consolas", 16)
        self.font_small = pygame.font.SysFont("consolas", 14)

        self.ir = irsdk.IRSDK()
        self.connected = False

        # Lap buffers: most recent at index (self.head)
        self.initialize_laps()

        # Precompute per-lap alpha (older laps fade out)
        # Oldest gets ~64 alpha, newest ~255
        self.lap_alphas = [
            int(lerp(64, 255, (i + 1) / self.max_laps)) for i in range(self.max_laps)
        ]

        self.last_sample_t = 0.0
        self.sample_period = 1.0 / TICK_HZ

        self.plot_w = WIDTH - LEFT_MARGIN - RIGHT_MARGIN
        self.plot_h = HEIGHT - TOP_MARGIN - BOTTOM_MARGIN

    def initialize_laps(self):
        self.max_laps = MAX_LAPS
        self.laps: List[Dict[str, Any]] = [
            {"current_lap": None, "brake": [], "throttle": [], "speed": [], "lap_pct": []}
            for _ in range(self.max_laps)
        ]
        self.head: int = 0

    def delete_last_lap(self):
        self.laps[self.head] = {
            "current_lap": None,
            "brake": [],
            "throttle": [],
            "speed": [],
            "lap_pct": [],
        }

    # ----- iRacing connection -----

    def connect_if_needed(self) -> None:
        if self.connected:
            if not (self.ir.is_initialized and self.ir.is_connected):
                self.ir.shutdown()
                self.connected = False
            return
        # Try startup/attach
        if self.ir.startup(test_file=TEST_FILE) and self.ir.is_initialized and self.ir.is_connected:
            self.connected = True

    # ----- Data update -----

    def snapshot(self) -> bool:
        """Freeze latest buffer and read one sample. Returns True if a point was added."""
        if not self.connected:
            return False
        try:
            self.ir.freeze_var_buffer_latest()
        except Exception:
            return False

        # Pull channels
        lap = self.ir["Lap"]
        lap_pct = self.ir["LapDistPct"]
        speed_mph = float(self.ir["Speed"]) * MS_TO_MPH if self.ir["Speed"] is not None else None
        throttle = self.ir["Throttle"]
        brake = self.ir["Brake"]

        if any(v is None for v in (lap, lap_pct, speed_mph, throttle, brake)):
            return False

        # New lap? advance head slot and reset
        head_lap = self.laps[self.head]["current_lap"]
        if head_lap != lap:
            self.head = (self.head + 1) % self.max_laps
            self.laps[self.head] = {
                "current_lap": lap,
                "brake": [],
                "throttle": [],
                "speed": [],
                "lap_pct": [],
            }

        # Append sample to current head
        cur = self.laps[self.head]
        cur["lap_pct"].append(float(lap_pct))
        cur["speed"].append(float(speed_mph))
        cur["throttle"].append(float(throttle) * 100.0)  # 0..1 -> %
        cur["brake"].append(float(brake) * 100.0)  # 0..1 -> %

        return True

    # ----- Rendering -----

    def draw_axes(self, surf: pygame.Surface) -> None:
        # Border + grids, labels
        plot_rect = pygame.Rect(LEFT_MARGIN, TOP_MARGIN, self.plot_w, self.plot_h)

        # Background plot area
        pygame.draw.rect(surf, (28, 28, 34), plot_rect)

        # Grid: vertical at 0,25,50,75,100% lap
        for t in [0.0, 0.25, 0.5, 0.75, 1.0]:
            x = LEFT_MARGIN + int(t * self.plot_w)
            pygame.draw.line(surf, COL_GRID, (x, TOP_MARGIN), (x, TOP_MARGIN + self.plot_h), 1)
            label = f"{int(t * 100)}%"
            txt = self.font_small.render(label, True, COL_TEXT)
            surf.blit(txt, (x - txt.get_width() // 2, TOP_MARGIN + self.plot_h + 6))

        # Horizontal grid for speed (left axis) at nice steps
        for mph in [40, 60, 80, 100, 120]:
            if mph < SPEED_MIN or mph > SPEED_MAX:
                continue
            y = TOP_MARGIN + scale_speed_y(mph, self.plot_h)
            pygame.draw.line(surf, COL_GRID, (LEFT_MARGIN, y), (LEFT_MARGIN + self.plot_w, y), 1)
            label = f"{mph}"
            txt = self.font_small.render(label, True, COL_TEXT)
            surf.blit(txt, (LEFT_MARGIN - 10 - txt.get_width(), y - txt.get_height() // 2))

        # Right axis ticks (inputs)
        for pct in [0, 25, 50, 75, 100]:
            y = TOP_MARGIN + scale_input_y(pct, self.plot_h)
            label = f"{pct}"
            txt = self.font_small.render(label, True, COL_TEXT)
            surf.blit(txt, (LEFT_MARGIN + self.plot_w + 10, y - txt.get_height() // 2))

        # Axes labels
        speed_label = self.font.render("Speed (mph)", True, COL_AXES)
        inputs_label = self.font.render("Inputs (%)", True, COL_AXES)
        lap_label = self.font.render("Lap %", True, COL_AXES)

        surf.blit(speed_label, (LEFT_MARGIN, TOP_MARGIN - 24))
        surf.blit(
            inputs_label, (LEFT_MARGIN + self.plot_w - inputs_label.get_width(), TOP_MARGIN - 24)
        )
        surf.blit(
            lap_label,
            (
                LEFT_MARGIN + (self.plot_w - lap_label.get_width()) // 2,
                TOP_MARGIN + self.plot_h + 30,
            ),
        )

        # Outline
        pygame.draw.rect(surf, COL_AXES, plot_rect, 1)

    def make_polyline(
        self, xs: List[float], ys: List[float], *, yscale: str
    ) -> List[Tuple[int, int]]:
        pts: List[Tuple[int, int]] = []
        for x, y in zip(xs, ys):
            px = LEFT_MARGIN + scale_x(x, self.plot_w)
            if yscale == "speed":
                py = TOP_MARGIN + scale_speed_y(y, self.plot_h)
            else:
                py = TOP_MARGIN + scale_input_y(y, self.plot_h)
            pts.append((px, py))
        return pts

    def draw_laps(self, surf: pygame.Surface) -> None:
        # Draw old -> new so newest is on top
        # Index order: head-(MAX_LAPS-1) ... head-1, head
        for i in range(self.max_laps):
            idx = (self.head - (self.max_laps - 1 - i)) % self.max_laps
            lap = self.laps[idx]
            if not lap["lap_pct"]:
                continue

            # Fade older laps
            alpha = self.lap_alphas[i]
            speed_col = rgba(COL_SPEED, alpha)
            brake_col = rgba(COL_BRAKE, alpha)
            thr_col = rgba(COL_THROTTLE, alpha)

            # Build polylines
            pts_speed = self.make_polyline(lap["lap_pct"], lap["speed"], yscale="speed")
            pts_brake = self.make_polyline(lap["lap_pct"], lap["brake"], yscale="input")
            pts_thr = self.make_polyline(lap["lap_pct"], lap["throttle"], yscale="input")

            # Draw on a transparent layer for antialias + alpha
            layer = pygame.Surface((WIDTH, HEIGHT), pygame.SRCALPHA)
            if len(pts_speed) >= 2:
                pygame.draw.aalines(layer, speed_col, False, pts_speed, 1)
            if len(pts_brake) >= 2:
                pygame.draw.aalines(layer, brake_col, False, pts_brake, 1)
            if len(pts_thr) >= 2:
                pygame.draw.aalines(layer, thr_col, False, pts_thr, 1)
            self.screen.blit(layer, (0, 0))

        # Legend (for colors)
        legend_y = TOP_MARGIN - 28
        if legend_y < 8:
            legend_y = 8
        self.draw_legend(self.screen, legend_y)

    def draw_legend(self, surf: pygame.Surface, y: int) -> None:
        items = [
            ("Speed", COL_SPEED),
            ("Brake", COL_BRAKE),
            ("Throttle", COL_THROTTLE),
        ]
        x = LEFT_MARGIN
        for name, col in items:
            pygame.draw.line(surf, col, (x, y), (x + 24, y), 4)
            txt = self.font_small.render(name, True, COL_TEXT)
            surf.blit(txt, (x + 30, y - txt.get_height() // 2))
            x += 120

    # ----- Main loop -----

    def run(self) -> None:
        print("Load into a session, then press ALT+L in iRacing to start telemetry logging.")
        running = True
        start_t = time.monotonic()
        while running:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                    running = False
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_j:
                    self.win.opacity -= 0.1
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_k:
                    self.win.opacity += 0.1
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_BACKSPACE:
                    self.delete_last_lap()

            self.connect_if_needed()

            now = time.monotonic()
            if self.connected and (now - self.last_sample_t) >= self.sample_period:
                if not self.snapshot():
                    # brief delay if buffer not ready
                    time.sleep(0.01)
                self.last_sample_t = now

            # ----- Render -----
            self.screen.fill(COL_BG)
            self.draw_axes(self.screen)
            self.draw_laps(self.screen)

            # Footer text
            status = "CONNECTED" if self.connected else "CONNECTING..."
            msg = f"{status}  |  TICK {TICK_HZ} Hz  |  ESC to quit"
            txt = self.font.render(msg, True, COL_TEXT)
            self.screen.blit(txt, (LEFT_MARGIN, HEIGHT - BOTTOM_MARGIN + 30))

            pygame.display.flip()
            self.clock.tick(FPS)

        # Cleanup
        if self.connected:
            self.ir.shutdown()
        pygame.quit()


# -------------------- Entry --------------------

if __name__ == "__main__":
    TelemetryApp().run()
