"""Tests for wavy animated channel-name corner watermark rendering."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.channel_watermark import (
    CORNER_ROTATION_SECONDS,
    font_supports_text,
    resolve_watermark_font,
    watermark_layout,
    write_corner_rotation_playlist,
)
from src.utils import get_video_duration, mux_audio_into_video


class ChannelWatermarkUnitTests(unittest.TestCase):
    def test_resolve_watermark_font_picks_brush_script_for_latin_and_unicode_fallback_for_vi_th(self):
        fonts_dir = Path(os.environ.get("WINDIR") or r"C:\Windows") / "Fonts"
        brush = fonts_dir / "BRUSHSCI.TTF"
        if not brush.is_file():
            self.skipTest("Windows Brush Script MT font not present")

        self.assertTrue(font_supports_text(brush, "The Sleep Portal"))
        self.assertTrue(font_supports_text(brush, "Músicas Católicas"))
        self.assertEqual(Path(resolve_watermark_font("The Sleep Portal")).name.upper(), "BRUSHSCI.TTF")
        self.assertEqual(Path(resolve_watermark_font("Músicas Católicas")).name.upper(), "BRUSHSCI.TTF")

        vi_font = Path(resolve_watermark_font("Nhạc Trữ Tình Việt"))
        self.assertNotEqual(vi_font.name.upper(), "BRUSHSCI.TTF")
        self.assertTrue(font_supports_text(vi_font, "Nhạc Trữ Tình Việt"))

        th_font = Path(resolve_watermark_font("รวมเพลงลูกทุ่ง"))
        self.assertNotEqual(th_font.name.upper(), "BRUSHSCI.TTF")
        self.assertTrue(font_supports_text(th_font, "รวมเพลงลูกทุ่ง"))

    def test_watermark_layout_matches_photoshop_45pt_at_1080p_and_scales_cleanly(self):
        layout_1080 = watermark_layout(1920, 1080)
        self.assertEqual(layout_1080["fontsize"], 45)
        self.assertEqual(layout_1080["strip_w"] % 2, 0)
        self.assertEqual(layout_1080["strip_h"] % 2, 0)
        self.assertLess(layout_1080["strip_w"], 1920 // 2)

        for w, h in ((1280, 720), (3840, 2160), (1080, 1920), (320, 180)):
            layout = watermark_layout(w, h)
            self.assertGreaterEqual(layout["fontsize"], 12)
            self.assertEqual(layout["strip_w"] % 2, 0)
            self.assertEqual(layout["strip_h"] % 2, 0)
            self.assertLessEqual(layout["strip_w"], w)
            self.assertLessEqual(layout["strip_h"], h)

    def test_corner_rotation_playlist_cycles_all_4_corners_every_10_minutes(self):
        self.assertEqual(CORNER_ROTATION_SECONDS, 600.0)
        with tempfile.TemporaryDirectory() as directory:
            clips = {c: Path(directory) / f"corner_{c}.mp4" for c in range(4)}
            playlist = write_corner_rotation_playlist(
                work_dir=directory,
                target_duration=2700.0,
                corner_interval=600.0,
                repeat_clips=clips,
                repeat_duration=60.0,
            )
            files = [
                line.split(" ", 1)[1].strip()
                for line in playlist.read_text(encoding="utf-8").splitlines()
                if line.startswith("file ")
            ]
            self.assertEqual(len(files), 45)
            # 0..10m -> corner 0, 10..20m -> corner 1, 20..30m -> corner 2, 30..40m -> corner 3, 40..45m -> corner 0
            self.assertEqual(set(files[0:10]), {"corner_0.mp4"})
            self.assertEqual(set(files[10:20]), {"corner_1.mp4"})
            self.assertEqual(set(files[20:30]), {"corner_2.mp4"})
            self.assertEqual(set(files[30:40]), {"corner_3.mp4"})
            self.assertEqual(set(files[40:45]), {"corner_0.mp4"})

    def test_overlay_png_takes_precedence_over_channel_name(self):
        with tempfile.TemporaryDirectory() as directory:
            png = Path(directory) / "overlay.png"
            png.write_bytes(b"fake-png")
            with (
                patch("src.utils.run_owned_process") as run,
                patch("src.utils.has_working_h264_qsv", return_value=False),
                patch("src.channel_watermark.render_corner_clips") as render_wm,
            ):
                mux_audio_into_video(
                    "clip.mp4",
                    "music.mp3",
                    "out.mp4",
                    duration=20,
                    overlay_png=str(png),
                    channel_name="The Sleep Portal",
                )
            render_wm.assert_not_called()
            self.assertIn(str(png), run.call_args_list[0].args[0])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires FFmpeg")
class ChannelWatermarkRealFfmpegTests(unittest.TestCase):
    @staticmethod
    def media(*args):
        return subprocess.run(list(args), check=True, capture_output=True)

    @staticmethod
    def _frame_rgb(video: Path, timestamp: float, width: int, height: int) -> bytes:
        return subprocess.run(
            [
                "ffmpeg", "-v", "error", "-ss", f"{timestamp:.3f}",
                "-i", str(video), "-frames:v", "1",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
            ],
            check=True, capture_output=True,
        ).stdout

    @staticmethod
    def _quadrant_max_luma(rgb: bytes, width: int, height: int) -> dict[str, int]:
        half_x = width // 2
        half_y = height // 2
        peaks = {"top_left": 0, "top_right": 0, "bottom_left": 0, "bottom_right": 0}
        stride = width * 3
        for y in range(height):
            row = y * stride
            vert = "top_" if y < half_y else "bottom_"
            for x in range(width):
                idx = row + x * 3
                val = min(rgb[idx], rgb[idx + 1], rgb[idx + 2])
                key = vert + ("left" if x < half_x else "right")
                if val > peaks[key]:
                    peaks[key] = val
        return peaks

    def test_short_clip_rotates_wavy_white_channel_name_across_all_4_corners(self):
        with tempfile.TemporaryDirectory(prefix="tuat-wm-short-") as directory:
            folder = Path(directory)
            video, audio = folder / "clip.mp4", folder / "music.mp3"
            output = folder / "out.mp4"
            width, height = 640, 360
            self.media(
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                f"color=c=0x080c18:s={width}x{height}:r=24:d=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video),
            )
            self.media(
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "sine=frequency=440:duration=8",
                "-c:a", "libmp3lame", str(audio),
            )
            with patch("src.utils.has_working_h264_qsv", return_value=False):
                mux_audio_into_video(
                    str(video), str(audio), str(output),
                    duration=8.0, channel_name="The Sleep Portal",
                    corner_interval=2.0, loop_transition=False,
                )
            self.assertAlmostEqual(get_video_duration(output), 8.0, delta=0.2)

            expected_slots = (
                (0.5, "top_left"),
                (2.5, "top_right"),
                (4.5, "bottom_left"),
                (6.5, "bottom_right"),
            )
            for stamp, active_corner in expected_slots:
                peaks = self._quadrant_max_luma(self._frame_rgb(output, stamp, width, height), width, height)
                self.assertGreater(peaks[active_corner], 180, (stamp, active_corner, peaks))
                for corner, peak in peaks.items():
                    if corner != active_corner:
                        self.assertLess(peak, 40, (stamp, active_corner, peaks))

            frame_a = self._frame_rgb(output, 0.2, width, height)
            frame_b = self._frame_rgb(output, 0.7, width, height)
            self.assertNotEqual(frame_a, frame_b)

    def test_long_clip_and_cross_dissolve_with_wavy_channel_name(self):
        with tempfile.TemporaryDirectory(prefix="tuat-wm-long-") as directory:
            folder = Path(directory)
            # 1) Cross Dissolve (loop_transition=True)
            short_vid, audio6 = folder / "short.mp4", folder / "audio6.mp3"
            out_dissolve = folder / "out_dissolve.mp4"
            width, height = 640, 360
            self.media(
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                f"color=c=0x101828:s={width}x{height}:r=24:d=1.5",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(short_vid),
            )
            self.media(
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "sine=frequency=440:duration=6",
                "-c:a", "libmp3lame", str(audio6),
            )
            with patch("src.utils.has_working_h264_qsv", return_value=False):
                mux_audio_into_video(
                    str(short_vid), str(audio6), str(out_dissolve),
                    duration=6.0, channel_name="The Sleep Portal",
                    corner_interval=3.0, loop_transition=True,
                )
            self.assertAlmostEqual(get_video_duration(out_dissolve), 6.0, delta=0.2)
            p_tl = self._quadrant_max_luma(self._frame_rgb(out_dissolve, 0.5, width, height), width, height)
            p_tr = self._quadrant_max_luma(self._frame_rgb(out_dissolve, 4.5, width, height), width, height)
            self.assertGreater(p_tl["top_left"], 180, p_tl)
            self.assertLess(p_tl["top_right"], 40, p_tl)
            self.assertGreater(p_tr["top_right"], 180, p_tr)
            self.assertLess(p_tr["top_left"], 40, p_tr)

            # 2) Long source clip spanning multiple corner intervals
            long_vid, audio4 = folder / "long.mp4", folder / "audio4.mp3"
            out_long = folder / "out_long.mp4"
            self.media(
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                f"color=c=0x101828:s={width}x{height}:r=24:d=4",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(long_vid),
            )
            self.media(
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "sine=frequency=440:duration=4",
                "-c:a", "libmp3lame", str(audio4),
            )
            with patch("src.utils.has_working_h264_qsv", return_value=False):
                mux_audio_into_video(
                    str(long_vid), str(audio4), str(out_long),
                    duration=4.0, channel_name="The Sleep Portal",
                    corner_interval=2.0, loop_transition=False,
                )
            self.assertAlmostEqual(get_video_duration(out_long), 4.0, delta=0.2)
            d_tl = self._quadrant_max_luma(self._frame_rgb(out_long, 0.5, width, height), width, height)
            d_tr = self._quadrant_max_luma(self._frame_rgb(out_long, 3.0, width, height), width, height)
            self.assertGreater(d_tl["top_left"], 180, d_tl)
            self.assertLess(d_tl["top_right"], 40, d_tl)
            self.assertGreater(d_tr["top_right"], 180, d_tr)
            self.assertLess(d_tr["top_left"], 40, d_tr)


if __name__ == "__main__":
    unittest.main()
