#!/usr/bin/env python3
"""
Widget-based iRacing live telemetry plotter (Pygame)
- Separates layout (containers) from drawing (widgets)
- `Widget` Protocol with `render(surface, rect)`
- LineChart widget composes smaller widgets (Axes, PolylineSeries, Legend)
- Two charts side-by-side: left fixed 1200px (speed/input), right fills rest (tyre temps °C & wear %)
- Pure Pygame drawing (no Matplotlib)
Requirements: pyirsdk, pygame
"""

from __future__ import annotations

# -------------------- Imports & DPI --------------------
import ctypes
import time
from dataclasses import dataclass
from typing import List, Dict, Any, Tuple, Optional, Protocol, runtime_checkable, Callable

import pygame
from pygame._sdl2 import Window
import irsdk  # pyirsdk

# Try to set DPI awareness on Windows
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # Per-monitor v2
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-monitor
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # System DPI
        except Exception:
            pass

# -------------------- Config --------------------
WIDTH, HEIGHT = 1500, 600
FPS = 60
TICK_HZ = 60  # telemetry sampling rate
MS_TO_MPH = 2.23694

# Layout padding
LEFT_MARGIN = 20
RIGHT_MARGIN = 20
TOP_MARGIN = 20
BOTTOM_MARGIN = 40

# Plot ranges
SPEED_MIN, SPEED_MAX = 30.0, 125.0  # mph
INPUT_MIN, INPUT_MAX = 0.0, 100.0  # % (throttle/brake are 0..1 -> *100)
TEMP_MIN, TEMP_MAX = 40.0, 140.0  # °C (center temps typical range)
WEAR_MIN, WEAR_MAX = 0.0, 100.0  # % tread remaining

MAX_LAPS = 5

# Colors
COL_BG = (18, 18, 22)
COL_PLOT_BG = (28, 28, 34)
COL_GRID = (60, 60, 70)
COL_AXES = (200, 200, 210)
COL_TEXT = (220, 220, 230)
COL_SPEED = (80, 160, 255)
COL_BRAKE = (255, 90, 90)
COL_THROTTLE = (120, 220, 120)
# Temp & wear palette (LF, RF, LR, RR)
COL_LF = (255, 200, 80)
COL_RF = (255, 150, 50)
COL_LR = (140, 200, 255)
COL_RR = (120, 160, 220)
COL_WEAR = (200, 200, 200)

# Set to an IBT path to replay, or None for live
TEST_FILE = None
# e.g. TEST_FILE = r"C:\Users\You\Documents\iRacing\telemetry\example.ibt"

# -------------------- Helpers --------------------


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def rgba(c: Tuple[int, int, int], a: int) -> Tuple[int, int, int, int]:
    return (c[0], c[1], c[2], a)


# -------------------- Widget Protocol --------------------


@runtime_checkable
class Widget(Protocol):
    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        """Draw the widget into `surface` within `rect` in surface coordinates."""
        ...


class Empty(Widget):
    def render(*args): ...


# -------------------- Layout (Containers) --------------------


@dataclass
class Padding:
    top: int = 0
    right: int = 0
    bottom: int = 0
    left: int = 0

    @classmethod
    def uniform(cls, p: int) -> "Padding":
        return cls(p, p, p, p)


def inset(rect: pygame.Rect, pad: Padding) -> pygame.Rect:
    return pygame.Rect(
        rect.x + pad.left,
        rect.y + pad.top,
        max(0, rect.w - (pad.left + pad.right)),
        max(0, rect.h - (pad.top + pad.bottom)),
    )


class VBox(Widget):
    """Vertical layout: stacks children top-to-bottom with spacing and padding."""

    def __init__(
        self,
        children: List[Widget],
        *,
        spacing: int = 0,
        padding: Padding | None = None,
        ratios: Optional[List[float]] = None,
    ):
        self.children = children
        self.spacing = spacing
        self.padding = padding or Padding()
        self.ratios = ratios  # if provided, distributes height by ratios; else equal

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        r = inset(rect, self.padding)
        n = len(self.children)
        if n == 0:
            return
        total_spacing = self.spacing * (n - 1)
        if self.ratios and len(self.ratios) == n:
            total_ratio = sum(self.ratios)
            y = r.y
            for child, ratio in zip(self.children, self.ratios):
                h = int((r.h - total_spacing) * (ratio / total_ratio))
                child_rect = pygame.Rect(r.x, y, r.w, h)
                child.render(surface, child_rect)
                y += h + self.spacing
        else:
            h_each = (r.h - total_spacing) // n
            y = r.y
            for i, child in enumerate(self.children):
                h = h_each if i < n - 1 else r.h - (h_each * (n - 1) + total_spacing)
                child_rect = pygame.Rect(r.x, y, r.w, h)
                child.render(surface, child_rect)
                y += h + self.spacing


class HSplitFixed(Widget):
    """Two panes: left has fixed width in px, right takes remaining."""

    def __init__(
        self,
        left: Widget,
        right: Widget,
        *,
        left_width: int,
        spacing: int = 0,
        padding: Padding | None = None,
    ):
        self.left = left
        self.right = right
        self.left_width = left_width
        self.spacing = spacing
        self.padding = padding or Padding()

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        r = inset(rect, self.padding)
        lw = min(self.left_width, max(0, r.w))
        left_rect = pygame.Rect(r.x, r.y, lw, r.h)
        right_rect = pygame.Rect(r.x + lw + self.spacing, r.y, max(0, r.w - lw - self.spacing), r.h)
        self.left.render(surface, left_rect)
        self.right.render(surface, right_rect)


class HSplitFixedLCR(Widget):
    """Three panes: left fixed width, right fixed width, center takes remaining."""

    def __init__(
        self,
        left: Widget,
        center: Widget,
        right: Widget,
        *,
        left_width: int,
        right_width: int,
        spacing: int = 0,
        padding: Padding | None = None,
    ):
        self.left = left
        self.center = center
        self.right = right
        self.left_width = left_width
        self.right_width = right_width
        self.spacing = spacing
        self.padding = padding or Padding()

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        r = inset(rect, self.padding)
        # Clamp fixed widths to available space
        lw = max(0, min(self.left_width, r.w))
        rw = max(0, min(self.right_width, max(0, r.w - lw)))
        gaps = self.spacing * 2
        center_w = max(0, r.w - lw - rw - gaps)

        left_rect = pygame.Rect(r.x, r.y, lw, r.h)
        center_x = r.x + lw + self.spacing
        center_rect = pygame.Rect(center_x, r.y, center_w, r.h)
        right_x = center_x + center_w + self.spacing
        right_rect = pygame.Rect(right_x, r.y, rw, r.h)

        self.left.render(surface, left_rect)
        self.center.render(surface, center_rect)
        self.right.render(surface, right_rect)


# -------------------- Smaller Drawing Widgets --------------------


class Fill(Widget):
    def __init__(self, color: Tuple[int, int, int]):
        self.color = color

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        pygame.draw.rect(surface, self.color, rect)


class Text(Widget):
    def __init__(
        self, text: str, font: pygame.font.Font, color: Tuple[int, int, int], align: str = "topleft"
    ):
        self.text = text
        self.font = font
        self.color = color
        self.align = align

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        txt = self.font.render(self.text, True, self.color)
        pos = {
            "topleft": (rect.x, rect.y),
            "topright": (rect.right - txt.get_width(), rect.y),
            "bottomleft": (rect.x, rect.bottom - txt.get_height()),
            "bottomright": (rect.right - txt.get_width(), rect.bottom - txt.get_height()),
            "midtop": (rect.centerx - txt.get_width() // 2, rect.y),
            "midbottom": (rect.centerx - txt.get_width() // 2, rect.bottom - txt.get_height()),
            "center": (rect.centerx - txt.get_width() // 2, rect.centery - txt.get_height() // 2),
        }.get(self.align, (rect.x, rect.y))
        surface.blit(txt, pos)


class Legend(Widget):
    def __init__(self, items: List[Tuple[str, Tuple[int, int, int]]], font_small: pygame.font.Font):
        self.items = items
        self.font_small = font_small

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        x = rect.x
        y = rect.centery
        for name, col in self.items:
            pygame.draw.line(surface, col, (x, y), (x + 24, y), 4)
            txt = self.font_small.render(name, True, COL_TEXT)
            surface.blit(txt, (x + 30, y - txt.get_height() // 2))
            x += 120


# -------------------- Chart Sub-widgets --------------------

ScaleFn = Callable[[float, int], int]


def scale_x_lap_pct(lap_pct: float, plot_w: int) -> int:
    return int(clamp(lap_pct, 0.0, 1.0) * plot_w)


def make_y_scale(min_v: float, max_v: float) -> ScaleFn:
    def _scale(v: float, plot_h: int) -> int:
        t = 0.0 if max_v == min_v else (v - min_v) / (max_v - min_v)
        t = clamp(t, 0.0, 1.0)
        return int((1.0 - t) * plot_h)

    return _scale


class Axes(Widget):
    """Generic axes with configurable labels and ticks (no data)."""

    def __init__(
        self,
        *,
        font: pygame.font.Font,
        font_small: pygame.font.Font,
        x_ticks: List[Tuple[float, str]],
        left_ticks: List[Tuple[float, str]],
        right_ticks: List[Tuple[float, str]],
        left_label: str,
        right_label: str,
        x_label: str,
    ):
        self.font = font
        self.font_small = font_small
        self.x_ticks = x_ticks
        self.left_ticks = left_ticks
        self.right_ticks = right_ticks
        self.left_label = left_label
        self.right_label = right_label
        self.x_label = x_label

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        pygame.draw.rect(surface, COL_PLOT_BG, rect)

        # Vertical grid (x)
        for t, label in self.x_ticks:
            x = rect.x + int(clamp(t, 0.0, 1.0) * rect.w)
            pygame.draw.line(surface, COL_GRID, (x, rect.y), (x, rect.bottom), 1)
            txt = self.font_small.render(label, True, COL_TEXT)
            surface.blit(txt, (x - txt.get_width() // 2, rect.bottom + 6))

        # Left ticks
        for _, pair in enumerate(self.left_ticks):
            v, label = pair
            # Convert label position using normalized mapping by reusing make_y_scale dynamically
            # Here we assume labels are at actual values within the plotted [min,max] range; the artist will supply values that map correctly.
            # We'll compute y using provided tick values against min/max inferred from labels (not ideal), so we expect caller to supply precomputed pixel y via a helper.
            # To keep it simple, we draw horizontal lines only, labels placed at the same y provided by scaling outside.
            # Caller supplies (value, label) but we need y; we instead expect value as normalized 0..1 from top (this keeps Axes generic without knowing ranges).
            pass  # placeholder; replaced in specialized axes below


class AxesDualY(Axes):
    """Axes specialized for two Y scales by passing explicit pixel locations via mapping functions."""

    def __init__(
        self,
        *,
        font: pygame.font.Font,
        font_small: pygame.font.Font,
        x_ticks: List[Tuple[float, str]],
        left_values: List[float],
        right_values: List[float],
        left_label: str,
        right_label: str,
        x_label: str,
        left_scale: ScaleFn,
        right_scale: ScaleFn,
    ):
        super().__init__(
            font=font,
            font_small=font_small,
            x_ticks=x_ticks,
            left_ticks=[],
            right_ticks=[],
            left_label=left_label,
            right_label=right_label,
            x_label=x_label,
        )
        self.left_values = left_values
        self.right_values = right_values
        self.left_scale = left_scale
        self.right_scale = right_scale

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        pygame.draw.rect(surface, COL_PLOT_BG, rect)

        # x grid
        for t, label in self.x_ticks:
            x = rect.x + int(clamp(t, 0.0, 1.0) * rect.w)
            pygame.draw.line(surface, COL_GRID, (x, rect.y), (x, rect.bottom), 1)
            txt = self.font_small.render(label, True, COL_TEXT)
            surface.blit(txt, (x - txt.get_width() // 2, rect.bottom + 6))

        # left grid/labels
        for v in self.left_values:
            y = rect.y + self.left_scale(v, rect.h)
            pygame.draw.line(surface, COL_GRID, (rect.x, y), (rect.right, y), 1)
            lab = self.font_small.render(f"{int(v)}", True, COL_TEXT)
            surface.blit(lab, (rect.x - 10 - lab.get_width(), y - lab.get_height() // 2))

        # right grid/labels
        for v in self.right_values:
            y = rect.y + self.right_scale(v, rect.h)
            lab = self.font_small.render(f"{int(v)}", True, COL_TEXT)
            surface.blit(lab, (rect.right + 10, y - lab.get_height() // 2))

        # labels
        left_label = self.font.render(self.left_label, True, COL_AXES)
        right_label = self.font.render(self.right_label, True, COL_AXES)
        x_label = self.font.render(self.x_label, True, COL_AXES)
        surface.blit(left_label, (rect.x, rect.y - 24))
        surface.blit(right_label, (rect.right - right_label.get_width(), rect.y - 24))
        surface.blit(x_label, (rect.centerx - x_label.get_width() // 2, rect.bottom + 30))

        pygame.draw.rect(surface, COL_AXES, rect, 1)


class PolylineSeries(Widget):
    """Draw a single polyline series with alpha (antialiased)."""

    def __init__(
        self,
        xs: List[float],
        ys: List[float],
        color: Tuple[int, int, int, int],
        x_scale: ScaleFn,
        y_scale: ScaleFn,
    ):
        self.xs = xs
        self.ys = ys
        self.color = color  # may include alpha
        self.x_scale = x_scale
        self.y_scale = y_scale

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        if len(self.xs) < 2 or len(self.ys) < 2:
            return
        pts: List[Tuple[int, int]] = []
        for x, y in zip(self.xs, self.ys):
            px = rect.x + self.x_scale(x, rect.w)
            py = rect.y + self.y_scale(y, rect.h)
            pts.append((px, py))
        layer = pygame.Surface(surface.get_size(), pygame.SRCALPHA)
        pygame.draw.aalines(layer, self.color, False, pts, 1)
        surface.blit(layer, (0, 0))


class LineChart(Widget):
    """Composed widget: Axes + multiple PolylineSeries + Legend, with configurable scales."""

    def __init__(
        self,
        *,
        font: pygame.font.Font,
        font_small: pygame.font.Font,
        left_label: str,
        right_label: str,
        x_label: str,
        left_scale: ScaleFn,
        right_scale: ScaleFn,
        left_ticks: List[float],
        right_ticks: List[float],
    ):
        self.font = font
        self.font_small = font_small
        self.series: List[PolylineSeries] = []
        self.legend_items: List[Tuple[str, Tuple[int, int, int]]] = []
        self.left_scale = left_scale
        self.right_scale = right_scale
        self.axes = AxesDualY(
            font=font,
            font_small=font_small,
            x_ticks=[(t, f"{int(t * 100)}%") for t in [0.0, 0.25, 0.5, 0.75, 1.0]],
            left_values=left_ticks,
            right_values=right_ticks,
            left_label=left_label,
            right_label=right_label,
            x_label=x_label,
            left_scale=left_scale,
            right_scale=right_scale,
        )
        # Insets for plot area inside rect
        self.plot_padding = Padding(top=0, right=50, bottom=40, left=50)

    def set_series(self, series: List[PolylineSeries]) -> None:
        self.series = series

    def set_legend(self, items: List[Tuple[str, Tuple[int, int, int]]]) -> None:
        self.legend_items = items

    def render(self, surface: pygame.Surface, rect: pygame.Rect) -> None:
        pygame.draw.rect(surface, COL_BG, rect)
        plot_rect = inset(rect, self.plot_padding)
        self.axes.render(surface, plot_rect)
        for s in self.series:
            s.render(surface, plot_rect)
        legend_rect = pygame.Rect(plot_rect.x, max(8, plot_rect.y - 28), 800, 20)
        Legend(self.legend_items, self.font_small).render(surface, legend_rect)


# -------------------- Telemetry model --------------------


def new_batch() -> Dict[str, Any]:
    return {
        "current_lap": None,
        "brake": [],
        "throttle": [],
        "speed": [],
        "lap_pct": [],
        # temps center °C
        "LFtempCM": [],
        "RFtempCM": [],
        "LRtempCM": [],
        "RRtempCM": [],
        # wear middle -> %
        "LFwearM": [],
        "RFwearM": [],
        "LRwearM": [],
        "RRwearM": [],
    }


class TelemetryModel:
    def __init__(self, max_laps: int, sample_hz: float):
        self.ir = irsdk.IRSDK()
        self.connected = False
        self.max_laps = max_laps
        self.sample_period = 1.0 / sample_hz
        self.last_sample_t = 0.0
        self.laps: List[Dict[str, Any]] = [new_batch() for _ in range(max_laps)]
        self.head: int = 0
        self.lap_alphas = [
            int(lerp(64, 255, (i + 1) / self.max_laps)) for i in range(self.max_laps)
        ]

    # Connection mgmt
    def connect_if_needed(self) -> None:
        if self.connected:
            if not (self.ir.is_initialized and self.ir.is_connected):
                self.ir.shutdown()
                self.connected = False
            return
        if self.ir.startup(test_file=TEST_FILE) and self.ir.is_initialized and self.ir.is_connected:
            self.connected = True

    def _get(self, key: str) -> Optional[float]:
        try:
            return self.ir[key]
        except Exception:
            return None

    def snapshot(self) -> bool:
        if not self.connected:
            return False
        try:
            self.ir.freeze_var_buffer_latest()
        except Exception:
            return False

        # Basics
        lap = self._get("Lap")
        lap_pct = self._get("LapDistPct")
        speed_mps = self._get("Speed")
        throttle = self._get("Throttle")
        brake = self._get("Brake")

        if any(v is None for v in (lap, lap_pct, speed_mps, throttle, brake)):
            return False

        speed_mph = float(speed_mps) * MS_TO_MPH

        # Detect new lap
        head_lap = self.laps[self.head]["current_lap"]
        if head_lap != lap:
            self.head = (self.head + 1) % self.max_laps
            self.laps[self.head] = new_batch()
            self.laps[self.head]["current_lap"] = lap

        cur = self.laps[self.head]
        cur["lap_pct"].append(float(lap_pct))
        cur["speed"].append(float(speed_mph))
        cur["throttle"].append(float(throttle) * 100.0)
        cur["brake"].append(float(brake) * 100.0)

        # Tyre temps (center) °C
        for key in ("LFtempCM", "RFtempCM", "LRtempCM", "RRtempCM"):
            v = self._get(key)
            if v is None:
                # some cars expose only tempC, try generic center as fallback variants
                # we'll just skip if missing
                continue
            cur[key].append(float(v))

        # Tyre wear middle (0..1 -> %)
        for key in ("LFwearM", "RFwearM", "LRwearM", "RRwearM"):
            v = self._get(key)
            if v is None:
                continue
            cur[key].append(float(v) * 100.0)

        return True

    def delete_last_lap(self) -> None:
        self.laps[self.head] = new_batch()


# -------------------- App (composes widgets) --------------------


class TelemetryApp:
    def __init__(self) -> None:
        pygame.init()
        pygame.display.set_caption("iRacing Telemetry (Pygame, Widgets)")
        self.screen = pygame.display.set_mode((WIDTH, HEIGHT), flags=0)
        hwnd = pygame.display.get_wm_info().get("window")
        if hwnd:
            GetDpiForWindow = ctypes.windll.user32.GetDpiForWindow
            GetDpiForWindow.restype = ctypes.c_uint
            dpi = GetDpiForWindow(hwnd)
            scale = dpi / 96.0
            print(f"DPI={dpi}, scale={scale:.3f}")

        self.win = Window.from_display_module()
        self.win.opacity = 0.9
        self.clock = pygame.time.Clock()
        self.font = pygame.font.SysFont("consolas", 16)
        self.font_small = pygame.font.SysFont("consolas", 14)

        # Data model
        self.model = TelemetryModel(MAX_LAPS, TICK_HZ)

        # Left chart (speed/inputs)
        self.chart_left = LineChart(
            font=self.font,
            font_small=self.font_small,
            left_label="Speed (mph)",
            right_label="Inputs (%)",
            x_label="Lap %",
            left_scale=make_y_scale(SPEED_MIN, SPEED_MAX),
            right_scale=make_y_scale(INPUT_MIN, INPUT_MAX),
            left_ticks=[40, 60, 80, 100, 120],
            right_ticks=[0, 25, 50, 75, 100],
        )

        # Right chart (temps/wear)
        self.chart_right = LineChart(
            font=self.font,
            font_small=self.font_small,
            left_label="Tyre Temp (°C)",
            right_label="Wear (%)",
            x_label="Lap %",
            left_scale=make_y_scale(TEMP_MIN, TEMP_MAX),
            right_scale=make_y_scale(WEAR_MIN, WEAR_MAX),
            left_ticks=[50, 75, 100, 125, 140],
            right_ticks=[0, 25, 50, 75, 100],
        )

        # Root layout: fixed 1200px left, right fills remaining
        # self.root: Widget = VBox(
        #     [
        #         HSplitFixedLCR(
        #             left=self.chart_left,
        #             center=Empty(),
        #             right=self.chart_right,
        #             left_width=1200,
        #             right_width=1200,
        #             spacing=20,
        #             padding=Padding(
        #                 top=TOP_MARGIN, right=RIGHT_MARGIN, bottom=BOTTOM_MARGIN, left=LEFT_MARGIN
        #             ),
        #         ),
        #     ],
        # )
        self.root = self.chart_left

    # Convert model -> series for left chart
    def _build_series_left(self) -> List[PolylineSeries]:
        series: List[PolylineSeries] = []
        order = [
            (self.model.head - (self.model.max_laps - 1 - i)) % self.model.max_laps
            for i in range(self.model.max_laps)
        ]
        for i, idx in enumerate(order):
            lap = self.model.laps[idx]
            if not lap["lap_pct"]:
                continue
            alpha = self.model.lap_alphas[i]
            series.append(
                PolylineSeries(
                    lap["lap_pct"],
                    lap["speed"],
                    rgba(COL_SPEED, alpha),
                    scale_x_lap_pct,
                    make_y_scale(SPEED_MIN, SPEED_MAX),
                )
            )
            series.append(
                PolylineSeries(
                    lap["lap_pct"],
                    lap["brake"],
                    rgba(COL_BRAKE, alpha),
                    scale_x_lap_pct,
                    make_y_scale(INPUT_MIN, INPUT_MAX),
                )
            )
            series.append(
                PolylineSeries(
                    lap["lap_pct"],
                    lap["throttle"],
                    rgba(COL_THROTTLE, alpha),
                    scale_x_lap_pct,
                    make_y_scale(INPUT_MIN, INPUT_MAX),
                )
            )
        return series

    # Convert model -> series for right chart
    def _build_series_right(self) -> List[PolylineSeries]:
        series: List[PolylineSeries] = []
        order = [
            (self.model.head - (self.model.max_laps - 1 - i)) % self.model.max_laps
            for i in range(self.model.max_laps)
        ]
        for i, idx in enumerate(order):
            lap = self.model.laps[idx]
            if not lap["lap_pct"]:
                continue
            alpha = self.model.lap_alphas[i]
            # temps
            for key, col in (
                ("LFtempCM", COL_LF),
                ("RFtempCM", COL_RF),
                ("LRtempCM", COL_LR),
                ("RRtempCM", COL_RR),
            ):
                if lap[key]:
                    series.append(
                        PolylineSeries(
                            lap["lap_pct"],
                            lap[key],
                            rgba(col, alpha),
                            scale_x_lap_pct,
                            make_y_scale(TEMP_MIN, TEMP_MAX),
                        )
                    )
            # wear (draw with neutral color shades per corner)
            for key, col in (
                ("LFwearM", COL_LF),
                ("RFwearM", COL_RF),
                ("LRwearM", COL_LR),
                ("RRwearM", COL_RR),
            ):
                if lap[key]:
                    series.append(
                        PolylineSeries(
                            lap["lap_pct"],
                            lap[key],
                            rgba(col, alpha),
                            scale_x_lap_pct,
                            make_y_scale(WEAR_MIN, WEAR_MAX),
                        )
                    )
        return series

    def run(self) -> None:
        print("Load into a session, then press ALT+L in iRacing to start telemetry logging.")
        running = True
        while running:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE:
                    running = False
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_j:
                    self.win.opacity = max(0.1, self.win.opacity - 0.1)
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_k:
                    self.win.opacity = min(1.0, self.win.opacity + 0.1)
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_BACKSPACE:
                    self.model.delete_last_lap()

            # Connect and sample
            self.model.connect_if_needed()
            now = time.monotonic()
            if (
                self.model.connected
                and (now - self.model.last_sample_t) >= self.model.sample_period
            ):
                if not self.model.snapshot():
                    time.sleep(0.01)
                self.model.last_sample_t = now

            # --- Render ---
            self.screen.fill(COL_BG)

            # Update charts from model
            self.chart_left.set_series(self._build_series_left())
            self.chart_left.set_legend(
                [("Speed", COL_SPEED), ("Brake", COL_BRAKE), ("Throttle", COL_THROTTLE)]
            )

            self.chart_right.set_series(self._build_series_right())
            self.chart_right.set_legend(
                [
                    ("LF Temp/Wear", COL_LF),
                    ("RF Temp/Wear", COL_RF),
                    ("LR Temp/Wear", COL_LR),
                    ("RR Temp/Wear", COL_RR),
                ]
            )

            self.root.render(self.screen, pygame.Rect(0, 0, WIDTH, HEIGHT))

            pygame.display.flip()
            self.clock.tick(FPS)

        if self.model.connected:
            self.model.ir.shutdown()
        pygame.quit()


if __name__ == "__main__":
    TelemetryApp().run()
