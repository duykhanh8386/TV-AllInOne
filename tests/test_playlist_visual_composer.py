from __future__ import annotations

import json
import random
import subprocess
import tempfile
import unittest
from pathlib import Path

from src.playlist_visual_composer import (
    CONCRETE_SINGER_TEXT_LAYOUTS,
    CONCRETE_TEXT_ANIMATIONS,
    CONCRETE_TEXT_LAYOUTS,
    EFFECT_MEDIA_EXTENSIONS,
    active_effect_folders,
    build_playlist_ass_script,
    build_text_placement_plan,
    clean_fallback_video_title,
    compose_master_playlist_video,
    compute_plan_bounding_boxes,
    extract_songs_from_description,
    format_song_list_lines,
    list_folder_media,
    normalize_effect_folders,
    pick_least_used_file,
    prepare_singer_cutout_png,
    probe_image_dimensions,
    probe_overlay_stream,
    split_graphemes,
    wrap_balanced_title_lines,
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
                self.assertGreaterEqual(plan.title_size, 52)
                self.assertGreaterEqual(plan.song_size, 26)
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
            "neon_sway": r"\frz-6",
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

    def test_fallback_title_cleaning_balanced_wrap_and_title_only_layouts(self):
        cleaned = clean_fallback_video_title(
            "Sesión Íntima En Vivo - Andrés Franco 🔥 #music | Official Mix 2027 [2Uj7iu98oPo].mp3"
        )
        self.assertEqual(cleaned, "Sesión Íntima En Vivo - Andrés Franco")
        self.assertEqual(
            clean_fallback_video_title("", "ANDRES FRANCO MIX (1) [dQw4w9WgXcQ].mp3", ""),
            "ANDRES FRANCO MIX",
        )
        wrapped = wrap_balanced_title_lines("Sesión Íntima En Vivo Con El Agropecuario", max_line_chars=26)
        self.assertEqual(len(wrapped), 2)
        self.assertEqual(" ".join(wrapped), "Sesión Íntima En Vivo Con El Agropecuario")

        desc_songs = extract_songs_from_description(
            "Intro info\n00:00 Ni Plata Ni Nada\n03:45 Mujer Traidora\n07:20 Cajón de Madera\nhttps://example.com"
        )
        self.assertEqual(desc_songs, ["Ni Plata Ni Nada", "Mujer Traidora", "Cajón de Madera"])

        centers_y = []
        for layout_mode in CONCRETE_TEXT_LAYOUTS:
            plan = build_text_placement_plan(
                title="Sesión Íntima En Vivo Con El Agropecuario",
                subtitle="",
                song_lines=[],
                layout_mode=layout_mode,
                animation_mode="wipe_lr_tb",
                rng=random.Random(9),
            )
            self.assertEqual(plan.song_columns, ())
            self.assertEqual(len(plan.title_lines), 2)
            self.assertGreaterEqual(plan.title_size, 40)
            centers_y.append((plan.title_x, plan.title_y))
            script = build_playlist_ass_script(plan, duration_seconds=6.0)
            self.assertIn(r"\N", script)
        self.assertGreater(len(set(centers_y)), 2)

    def test_all_5_singer_layouts_have_zero_bounding_box_overlaps(self):
        def _rects_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
            return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]

        frame_area = 1920 * 1080
        songs = [f"{i:02d}. Bài hát rất hay số {i} thử nghiệm độ dài" for i in range(1, 17)]
        for singer_dims in ((400, 800), (850, 1000), (900, 410)):
            for layout_mode in CONCRETE_SINGER_TEXT_LAYOUTS:
                with self.subTest(singer_dims=singer_dims, layout=layout_mode):
                    plan = build_text_placement_plan(
                        title="Sesión Íntima En Vivo Con El Agropecuario",
                        subtitle="PLAYLIST",
                        song_lines=songs,
                        layout_mode=layout_mode,
                        animation_mode="wipe_lr_tb",
                        singer_image_path="singer.png",
                        singer_size=singer_dims,
                        rng=random.Random(5),
                    )
                    self.assertIsNotNone(plan.singer_placement)
                    sp = plan.singer_placement
                    area_ratio = (sp.width * sp.height) / float(frame_area)
                    if singer_dims == (400, 800) and layout_mode in ("singer_left_right_stage", "singer_right_left_stage"):
                        self.assertGreaterEqual(area_ratio, 0.40)
                    elif singer_dims == (850, 1000):
                        self.assertGreaterEqual(area_ratio, 0.40)
                    elif singer_dims == (900, 410) and layout_mode in ("singer_bottom_left_header_top", "singer_bottom_right_header_top"):
                        self.assertGreaterEqual(area_ratio, 0.40)
                    self.assertLessEqual(area_ratio, 0.50)

                    self.assertGreaterEqual(plan.title_size, 70)
                    self.assertGreaterEqual(plan.song_size, 29)

                    boxes = compute_plan_bounding_boxes(plan)
                    self.assertEqual(len(boxes["singer"]), 1)
                    self.assertEqual(len(boxes["subtitle"]), 1)
                    self.assertEqual(len(boxes["title"]), 1)
                    self.assertEqual(len(boxes["song_rows"]), 16)
                    # Slight overlap over singer cutout is allowed; text elements must NEVER overlap each other.
                    named_rects: list[tuple[str, tuple[float, float, float, float]]] = []
                    for kind in ("subtitle", "title", "song_rows"):
                        for idx, rect in enumerate(boxes[kind]):
                            named_rects.append((f"{kind}[{idx}]", rect))
                    for i in range(len(named_rects)):
                        for j in range(i + 1, len(named_rects)):
                            n1, r1 = named_rects[i]
                            n2, r2 = named_rects[j]
                            self.assertFalse(
                                _rects_overlap(r1, r2),
                                f"Overlap between {n1}={r1} and {n2}={r2} in {layout_mode}",
                            )

        # Aspect-matched 'random' mode always gives huge hero singer placement + large editorial typography
        for s_dims in ((400, 800), (900, 410)):
            plan_rand = build_text_placement_plan(
                title="MIX POPULAR 2026",
                subtitle="PLAYLIST",
                song_lines=songs[:12],
                layout_mode="random",
                singer_image_path="singer.png",
                singer_size=s_dims,
                rng=random.Random(1),
            )
            sp = plan_rand.singer_placement
            self.assertGreaterEqual((sp.width * sp.height) / float(frame_area), 0.40)
            self.assertGreaterEqual(plan_rand.title_size, 102)
            self.assertGreaterEqual(plan_rand.song_size, 31)

    def test_font_variety_and_italic_vs_regular_styles(self):
        songs_vn = [f"{i:02d}. Bài hát số {i}" for i in range(1, 9)]
        songs_lat = [f"{i:02d}. Song Name {i}" for i in range(1, 9)]
        plain_fallbacks = {"Arial", "Tahoma", "Verdana"}
        for title_sample, song_sample in (("Cứ Đi Rồi Sẽ Đến", songs_vn), ("MIX POPULAR 2026", songs_lat)):
            title_families: set[str] = set()
            song_families: set[str] = set()
            title_italics: set[bool] = set()
            song_italics: set[bool] = set()
            for seed in range(30):
                plan = build_text_placement_plan(
                    title=title_sample,
                    subtitle="PLAYLIST",
                    song_lines=song_sample,
                    rng=random.Random(seed),
                )
                self.assertNotIn(plan.title_font.family_name, plain_fallbacks)
                self.assertNotIn(plan.song_font.family_name, plain_fallbacks)
                self.assertNotEqual(plan.title_font.family_name, plan.song_font.family_name)
                title_families.add(plan.title_font.family_name)
                song_families.add(plan.song_font.family_name)
                title_italics.add(plan.title_italic)
                song_italics.add(plan.song_italic)
                ass = build_playlist_ass_script(plan, duration_seconds=9.0)
                expected_t_col = f",-1,{-1 if plan.title_italic else 0},0,0,"
                self.assertIn(expected_t_col, ass)
            self.assertGreaterEqual(len(title_families), 5)
            self.assertGreaterEqual(len(song_families), 4)
            self.assertEqual(title_italics, {True, False})
            self.assertEqual(song_italics, {True, False})

    def test_all_10_animations_have_continuous_mid_cycle_motion_in_ffmpeg(self):
        from src.channel_watermark import ffmpeg_escape_filter_path

        songs = ["01. No Sufriré Por Nadie", "02. El Mejor", "03. Contentoso", "04. Me Voy De Tu Vida"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for anim_mode in CONCRETE_TEXT_ANIMATIONS:
                with self.subTest(animation=anim_mode):
                    plan = build_text_placement_plan(
                        title="MIX POPULAR 2026",
                        subtitle="PLAYLIST",
                        song_lines=songs,
                        layout_mode="split_center_top",
                        animation_mode=anim_mode,
                        rng=random.Random(7),
                    )
                    ass_path = root / f"{anim_mode}.ass"
                    ass_path.write_text(build_playlist_ass_script(plan, duration_seconds=9.0), encoding="utf-8-sig")
                    esc = ffmpeg_escape_filter_path(str(ass_path))
                    f1 = root / f"{anim_mode}_t1.rgb"
                    f2 = root / f"{anim_mode}_t2.rgb"
                    for ts, out_rgb in (("4.40", f1), ("5.05", f2)):
                        subprocess.run(
                            [
                                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                                "-f", "lavfi", "-i", "color=c=0x101828:s=1920x1080:r=30:d=9.0",
                                "-ss", ts,
                                "-vf", f"ass='{esc}',scale=480:270",
                                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24",
                                str(out_rgb),
                            ],
                            check=True,
                        )
                    self.assertNotEqual(
                        f1.read_bytes(),
                        f2.read_bytes(),
                        f"Animation '{anim_mode}' rendered static identical frames at t=4.40s vs t=5.05s",
                    )

    def test_prepare_singer_cutout_png_and_real_ffmpeg_composite(self):
        def _write_raw_png(rgba_bytes: bytes, w: int, h: int, dest: Path) -> None:
            raw = dest.with_suffix(".rgba")
            raw.write_bytes(rgba_bytes)
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{w}x{h}", "-i", str(raw),
                    "-frames:v", "1", str(dest),
                ],
                check=True,
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            w, h = 240, 300
            # Case A: True RGBA transparent outer area + 80x200 central opaque singer silhouette
            buf_alpha = bytearray(w * h * 4)
            for y in range(50, 250):
                for x in range(80, 160):
                    off = (y * w + x) * 4
                    buf_alpha[off : off + 4] = bytes((220, 140, 100, 255))
            raw_a = root / "case_a.png"
            _write_raw_png(bytes(buf_alpha), w, h, raw_a)
            res_a = prepare_singer_cutout_png(raw_a, root / "cut_a.png")
            self.assertIsNotNone(res_a)
            self.assertTrue(Path(res_a["path"]).is_file())
            self.assertLess(res_a["width"], 120)
            self.assertLess(res_a["height"], 220)

            # Case B: Opaque white outer background + dark singer silhouette with white inner shirt patch
            buf_solid = bytearray([255, 255, 255, 255] * (w * h))
            for y in range(40, 260):
                for x in range(70, 170):
                    off = (y * w + x) * 4
                    # Dark jacket / hair
                    col = (35, 30, 45, 255)
                    # Interior white shirt chest patch must remain intact after flood-fill!
                    if 100 <= y <= 145 and 100 <= x <= 140:
                        col = (255, 255, 255, 255)
                    buf_solid[off : off + 4] = bytes(col)
            raw_b = root / "case_b.png"
            _write_raw_png(bytes(buf_solid), w, h, raw_b)
            res_b = prepare_singer_cutout_png(raw_b, root / "cut_b.png")
            self.assertIsNotNone(res_b)
            # Decode cut_b back to check outer corner alpha == 0 and inner white patch preserved
            check_rgba = root / "check_b.rgba"
            cw, ch = probe_image_dimensions(Path(res_b["path"]))
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(res_b["path"]), "-f", "rawvideo", "-pix_fmt", "rgba", str(check_rgba),
                ],
                check=True,
            )
            dec = check_rgba.read_bytes()
            self.assertEqual(dec[3], 0)  # outer corner transparent
            mid_off = ((ch // 2) * cw + (cw // 2)) * 4
            self.assertGreater(dec[mid_off + 3], 200)  # center opaque

            # Case C: Complex noisy gradient background -> rejected safely (returns None)
            buf_noisy = bytearray(w * h * 4)
            for y in range(h):
                for x in range(w):
                    off = (y * w + x) * 4
                    buf_noisy[off : off + 4] = bytes(((x * 7) % 255, (y * 11) % 255, ((x + y) * 5) % 255, 255))
            raw_c = root / "case_c.png"
            _write_raw_png(bytes(buf_noisy), w, h, raw_c)
            self.assertIsNone(prepare_singer_cutout_png(raw_c, root / "cut_c.png"))

            # Real FFmpeg compose with singer_image_path
            bg_mp4 = root / "bg.mp4"
            out_mp4 = root / "composed_singer.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=c=0x162447:s=640x360:r=30:d=2.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(bg_mp4),
                ],
                check=True,
            )
            render_res = compose_master_playlist_video(
                source_video_path=bg_mp4,
                output_path=out_mp4,
                singer_image_path=res_a["path"],
                overlay_title="Romantic Chill Mix",
                overlay_subtitle="PLAYLIST",
                overlay_song_list="\n".join(f"Song {i}" for i in range(1, 13)),
                text_layout_mode="singer_left_right_stage",
                text_animation_mode="wipe_lr_tb",
                target_duration=2.0,
                loop_transition=False,
                rng=random.Random(3),
            )
            self.assertTrue(out_mp4.is_file())
            self.assertTrue(render_res["singer_placed"])
            self.assertEqual(render_res["layout_mode"], "singer_left_right_stage")


if __name__ == "__main__":
    unittest.main()
