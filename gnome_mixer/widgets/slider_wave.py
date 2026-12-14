"""Minimalistic vertical sound wave animation hugging both sides of a vertical slider."""

from __future__ import annotations

import math

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk


class SliderWave(Gtk.DrawingArea):
    """Draws soft symmetrical vertical wave curves hugging left & right of the slider track."""

    def __init__(self) -> None:
        super().__init__()
        self.add_css_class("slider-wave")
        self.set_can_target(False)
        self.set_vexpand(True)
        self.set_hexpand(True)
        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.FILL)
        self.set_draw_func(self._draw)

        self._target_level: float = 0.0
        self._smooth_level: float = 0.0
        self._phase: float = 0.0
        self._fill_fraction: float = 1.0  # Current slider position 0.0..1.0

    def set_level(self, level: float, fill_fraction: float) -> None:
        self._target_level = max(0.0, min(1.0, level))
        self._fill_fraction = max(0.05, min(1.0, fill_fraction))

    def step(self, dt: float) -> bool:
        """Advance smooth envelope and wave phase; returns True while visibly animating."""
        if self._target_level > self._smooth_level:
            # Quick attack so audio bursts feel responsive
            alpha = min(1.0, dt * 16.0)
        else:
            # Calm organic decay all the way to zero
            alpha = min(1.0, dt * 4.8)
        self._smooth_level += (self._target_level - self._smooth_level) * alpha

        if self._smooth_level < 0.0015 and self._target_level < 0.0015:
            if self._smooth_level != 0.0:
                self._smooth_level = 0.0
                self.queue_draw()
            return False

        # Gentle phase speed scales subtly with energy so quiet audio breathes calmly.
        self._phase = (self._phase + dt * (4.8 + 4.0 * self._smooth_level)) % (math.tau * 100.0)
        self.queue_draw()
        return True

    def _draw(self, _area: Gtk.DrawingArea, cr, width: int, height: int) -> None:
        level = self._smooth_level
        if level <= 0.0015 or width <= 24 or height <= 40:
            return

        color = self.get_color()
        cx = width / 2.0
        # Align cleanly with the vertical Gtk.Scale trough inside the strip.
        pad_y = 14.0
        track_top = pad_y
        track_bottom = max(pad_y + 20.0, height - pad_y)
        track_len = track_bottom - track_top

        # Smoothly taper both opacity and reach all the way to 0 so the wave dissolves cleanly.
        fade = min(1.0, (level / 0.16) ** 0.85)
        base_offset = 11.5 + 3.5 * fade
        max_reach = max(8.0, min(25.0, (width / 2.0) - base_offset - 8.0))
        amp_primary = max_reach * (level**0.72)
        amp_echo = amp_primary * 0.56

        # Subtle vertical focus around the slider's filled region while still framing the track.
        fill_y = track_bottom - track_len * self._fill_fraction
        steps = 48

        def _wave_points(
            side: float,
            amplitude: float,
            phase_offset: float,
            freq1: float,
            freq2: float,
            gap: float,
        ) -> list[tuple[float, float]]:
            pts: list[tuple[float, float]] = []
            for i in range(steps + 1):
                t = i / steps  # 0 at top, 1 at bottom
                y = track_top + t * track_len

                # Smooth taper to zero at top and bottom tips of the slider
                envelope = math.sin(math.pi * t) ** 1.55

                # Emphasize the active lower portion of the slider slightly more than above the thumb
                if y < fill_y:
                    above_ratio = (fill_y - y) / max(1.0, track_len)
                    envelope *= max(0.32, 1.0 - above_ratio * 0.75)

                w1 = math.sin(t * math.tau * freq1 - self._phase + phase_offset)
                w2 = math.sin(t * math.tau * freq2 + self._phase * 0.65 + phase_offset * 1.4)
                ripple = 0.52 + 0.34 * w1 + 0.14 * w2
                dx = gap + amplitude * envelope * max(0.0, ripple)
                pts.append((cx + side * dx, y))
            return pts

        def _stroke_wave(pts: list[tuple[float, float]], line_width: float, alpha: float) -> None:
            grad = cairo.LinearGradient(0.0, track_top, 0.0, track_bottom)
            grad.add_color_stop_rgba(0.00, color.red, color.green, color.blue, 0.0)
            grad.add_color_stop_rgba(0.18, color.red, color.green, color.blue, alpha)
            grad.add_color_stop_rgba(0.82, color.red, color.green, color.blue, alpha)
            grad.add_color_stop_rgba(1.00, color.red, color.green, color.blue, 0.0)
            cr.set_source(grad)
            cr.set_line_width(line_width)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.move_to(pts[0][0], pts[0][1])
            for x, y in pts[1:]:
                cr.line_to(x, y)
            cr.stroke()

        primary_alpha = min(0.86, (0.34 + 0.54 * level) * fade)
        echo_alpha = primary_alpha * 0.45

        for side in (-1.0, 1.0):
            # Inner soft harmonic wave
            inner_pts = _wave_points(
                side=side,
                amplitude=amp_echo,
                phase_offset=1.15,
                freq1=2.2,
                freq2=3.7,
                gap=base_offset - 1.5,
            )
            _stroke_wave(inner_pts, 1.25, echo_alpha)

            # Primary outer wave hugging the slider
            outer_pts = _wave_points(
                side=side,
                amplitude=amp_primary,
                phase_offset=0.0,
                freq1=1.8,
                freq2=3.1,
                gap=base_offset,
            )
            _stroke_wave(outer_pts, 1.85, primary_alpha)
