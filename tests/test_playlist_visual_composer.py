from __future__ import annotations

import json
import random
import subprocess
import tempfile
import unittest
from pathlib import Path

from src.playlist_visual_composer import (
    CONCRETE_TEXT_ANIMATIONS,
    CONCRETE_TEXT_LAYOUTS,
    EFFECT_MEDIA_EXTENSIONS,
    active_effect_folders,
    build_playlist_ass_script,
    build_text_placement_plan,
    compose_master_playlist_video,
    format_song_list_lines,
    list_folder_media,
    normalize_effect_folders,
    pick_least_used_file,
    probe_overlay_stream,
    split_graphemes,
)


class PlaylistVisualComposerTests(unittest.TestCase):
    def test_split_graphemes_preserves_vietnamese_and_thai_clusters(self):
        vn = split_graphemes("Cứ Đi Rồi Sẽ Đến")
        self.assertEqual("".join(vn), "Cứ Đi Rồi Sẽ Đến")
        self.assertEqual(len(vn), 16)

        thai = split_graphemes("ร้านเหล้า")
        # Tone marks stay attached to their consonant/vowel cluster rather than drifting alone.
        self.assertEqual("".join(thai), "ร้านเหล้า")
        self.assertTrue(all("\u0e49" in cluster or len(cluster) == 1 for cluster in thai))
        self.assertLess(len(thai), len("ร้านเหล้า"))

    def test_format_song_list_lines_numbers_unnumbered_and_preserves_numbered(self):
        raw = "\n  01. Cứ đi rồi sẽ đến \n Ngày còn đôi mươi\n\n03) Tìm em  \n"
        self.assertEqual(
            format_song_list_lines(raw, auto_number=True),
            ["01. Cứ đi rồi sẽ đến", "02. Ngày còn đôi mươi", "03) Tìm em"],
        )
        self.assertEqual(
            format_song_list_lines(raw, auto_number=False),
            ["01. Cứ đi rồi sẽ đến", "Ngày còn đôi mươi", "03) Tìm em"],
        )

    def test_normalize_and_active_effect_folders_plus_least_used_distribution(self):
        self.assertEqual(normalize_effect_folders(["D:/a", "", None]), ["D:/a", "", "", ""])
        self.assertEqual(active_effect_folders(["D:/a", " ", "D:/b"]), ["D:/a", "D:/b"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            candidates = []
            for name in ("e1.mov", "e2.mov", "e3.png"):
                p = root / name
                p.write_bytes(b"DATA")
                candidates.append(p)
            self.assertEqual(
                [p.name for p in list_folder_media(str(root), EFFECT_MEDIA_EXTENSIONS)],
                ["e1.mov", "e2.mov", "e3.png"],
            )
            used: list[str] = []
            picked = []
            rng = random.Random(42)
            for _ in range(3):
                choice = pick_least_used_file(candidates, used, rng)
                used.append(str(choice))
                picked.append(choice.name)
            self.assertEqual(sorted(picked), ["e1.mov", "e2.mov", "e3.png"])

    def test_all_layouts_stay_inside_camera_safe_frame_bounds(self):
        songs = [f"{i:02d}. Bài hát thử nghiệm số {i} rất hay" for i in range(1, 17)]
        for layout_mode in CONCRETE_TEXT_LAYOUTS:
            with self.subTest(layout=layout_mode):
                plan = build_text_placement_plan(
                    title="Cứ Đi Rồi Sẽ Đến — Remix Hay Nhất",
                    subtitle="PLAYLIST",
                    song_lines=songs,
                    layout_mode=layout_mode,
                    animation_mode="wipe_lr_tb",
                    rng=random.Random(7),
                )
                self.assertEqual(plan.layout_mode, layout_mode)
                self.assertGreaterEqual(plan.title_size, 40)
                self.assertGreaterEqual(plan.song_size, 18)
                self.assertGreaterEqual(plan.title_y, 70)
                self.assertLessEqual(plan.title_y, 380)
                self.assertTrue(plan.song_columns)
                for _cidx, _an, anchor_x, y_top, row_step, _mw, col_rows in plan.song_columns:
                    self.assertGreaterEqual(anchor_x, 115)
                    self.assertLessEqual(anchor_x, 1805)
                    self.assertGreaterEqual(y_top, 260)
                    last_y = y_top + (len(col_rows) - 1) * row_step
                    self.assertLessEqual(last_y, 885)

    def test_build_ass_script_supports_all_10_animations_and_escapes_braces(self):
        songs = ["01. Tình ca {mới}", "02. Đêm mưa\\nắng"]
        tag_expectations = {
            "fade_in_out": r"\fad(",
            "wave": r"\move(",
            "bounce": r"\move(",
            "zoom_pulse": r"\fscx",
            "char_spin_lr": r"\frz360",
            "wipe_lr_tb": r"\clip(",
            "curtain_tb_lr": r"\clip(",
            "flip_3d_lr": r"\fry0",
            "focus_glide": r"\blur14",
            "neon_sway": r"\frz-2",
        }
        for anim_mode, expected_tag in tag_expectations.items():
            with self.subTest(animation=anim_mode):
                plan = build_text_placement_plan(
                    title="Chữ {Đặc} Biệt",
                    subtitle="HOT",
                    song_lines=songs,
                    layout_mode="split_center_top",
                    animation_mode=anim_mode,
                    rng=random.Random(3),
                )
                script = build_playlist_ass_script(plan, duration_seconds=6.0)
                self.assertIn("[V4+ Styles]", script)
                self.assertIn(expected_tag, script)
                self.assertIn(r"\{mới\}", script)
                self.assertIn(r"mưa\\nắng", script)

        self.assertEqual(len(CONCRETE_TEXT_ANIMATIONS), 10)

    def test_compose_master_playlist_video_with_real_ffmpeg_multi_folder_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bg_mp4 = root / "bg.mp4"
            eff1_mov = root / "cam_alpha.mov"
            eff2_png = root / "badge.png"
            out_mp4 = root / "master_composed.mp4"

            # 1) Create short 1.5s background video with an audio track (audio must be stripped on output)
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=0x162447:s=640x360:r=30:d=1.5",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(bg_mp4),
                ],
                check=True,
            )
            # 2) Create ARGB qtrle MOV overlay (with its own audio stream that must be ignored)
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=red@0.45:s=640x360:r=30:d=1.2",
                    "-f", "lavfi", "-i", "sine=frequency=880:duration=1.2",
                    "-c:v", "qtrle", "-pix_fmt", "argb", "-c:a", "pcm_s16le",
                    str(eff1_mov),
                ],
                check=True,
            )
            # 3) Create PNG RGBA still overlay via FFmpeg
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=white@0.25:s=320x180:d=1",
                    "-frames:v", "1", "-pix_fmt", "rgba",
                    str(eff2_png),
                ],
                check=True,
            )

            self.assertTrue(probe_overlay_stream(eff1_mov)["has_alpha"])
            self.assertTrue(probe_overlay_stream(eff2_png)["is_still"])

            res = compose_master_playlist_video(
                source_video_path=bg_mp4,
                output_path=out_mp4,
                effect_paths=[eff1_mov, eff2_png],
                text_overlay_enabled=True,
                overlay_title="Cứ Đi Rồi Sẽ Đến",
                overlay_subtitle="PLAYLIST",
                overlay_song_list="01. Cứ đi rồi sẽ đến\n02. Ngày còn đôi mươi\n03. Không môn đăng hộ đối",
                text_layout_mode="split_center_top",
                text_animation_mode="wipe_lr_tb",
                target_duration=3.0,
                loop_transition=True,
                rng=random.Random(11),
            )
            self.assertTrue(out_mp4.is_file())
            self.assertEqual(res["layout_mode"], "split_center_top")
            self.assertEqual(res["animation_mode"], "wipe_lr_tb")

            probe = subprocess.run(
                [
                    "ffprobe", "-v", "error",
                    "-show_entries", "stream=codec_type,width,height:format=duration",
                    "-of", "json", str(out_mp4),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            info = json.loads(probe.stdout)
            video_streams = [s for s in info["streams"] if s.get("codec_type") == "video"]
            audio_streams = [s for s in info["streams"] if s.get("codec_type") == "audio"]
            self.assertEqual(len(video_streams), 1)
            self.assertEqual(video_streams[0]["width"], 1920)
            self.assertEqual(video_streams[0]["height"], 1080)
            self.assertEqual(audio_streams, [])
            self.assertGreaterEqual(float(info["format"]["duration"]), 2.8)


if __name__ == "__main__":
    unittest.main()
