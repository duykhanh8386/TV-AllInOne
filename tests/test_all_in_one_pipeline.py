from __future__ import annotations

import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import src.all_in_one_pipeline as aio_mod
from src.all_in_one_pipeline import (
    AllInOnePipelineController,
    PIPELINE_MANIFEST_NAME,
    is_auto_seo_eligible,
)
from src.module.upload_video_module import (
    VideoProcessingResult,
    VideoProcessingState,
    _sanitize_title,
)


class MemoryStorage:
    def __init__(self):
        self.data = {}

    def save_state(self, key, value):
        self.data[key] = json.loads(json.dumps(value))
        return True

    def load_state(self, key):
        raw = self.data.get(key)
        return json.loads(json.dumps(raw)) if raw is not None else None


def _make_channel(channel_id="UC_TEST_CHANNEL_00000001", name="Test Channel", overlay_png=""):
    return types.SimpleNamespace(
        id=channel_id,
        name=name,
        overlay_png=overlay_png,
        cookies=[],
        sapisidhash="",
        delegated_session_id="",
    )


def _setup_mp3_folder(tmp_path: Path, filenames=("Bai Hat 01.mp3",)) -> Path:
    mp3_dir = tmp_path / "mp3s"
    mp3_dir.mkdir(parents=True, exist_ok=True)
    for fn in filenames:
        (mp3_dir / fn).write_bytes(b"ID3_FAKE_MP3" * 100)
    return mp3_dir


def _setup_source_visual_folders(tmp_path: Path, *, num_effect_folders: int = 4) -> tuple[Path, list[str]]:
    src_vids = tmp_path / "source_videos"
    src_vids.mkdir(parents=True, exist_ok=True)
    for name in ("bg_01.mp4", "bg_02.mp4"):
        (src_vids / name).write_bytes(b"BG_MP4")
    eff_folders: list[str] = []
    for folder_idx in range(1, num_effect_folders + 1):
        folder = tmp_path / f"effect_folder_{folder_idx}"
        folder.mkdir(parents=True, exist_ok=True)
        for item_idx in range(1, 3):
            (folder / f"fx_{folder_idx}_{item_idx}.mov").write_bytes(b"MOV_FX")
        eff_folders.append(str(folder))
    return src_vids, eff_folders


class AllInOnePipelineTests(unittest.TestCase):
    def test_full_add_audio_flow_and_auto_seo_reuses_thumb_without_redraw(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = MemoryStorage()
            mp3_dir = _setup_mp3_folder(tmp_path, ("Calm River.mp3",))
            src_vids, eff_folders = _setup_source_visual_folders(tmp_path, num_effect_folders=4)
            events = {"ref_calls": 0, "gpt_calls": 0, "compose_calls": [], "mux_kwargs": [], "seo_publishes": []}

            class FakeRefBrowser:
                def find(self, query, *, source_title="", duration_seconds=None, exclude_ids=()):
                    events["ref_calls"] += 1
                    return {
                        "video_id": "refVid00001",
                        "url": "https://www.youtube.com/watch?v=refVid00001",
                        "title": "Calm River SEO Title",
                        "description": "Calm River Description",
                        "thumbnail": "https://i.ytimg.com/vi/refVid00001/maxresdefault.jpg",
                        "selection_label": "Duration match",
                    }

                def close(self):
                    pass

            class FakeImageGen:
                def __init__(self, session_text=""):
                    pass

                def ensure_ready(self, **kwargs):
                    return True

                def generate(self, ref_path, prompt, ref, out_base, **kwargs):
                    events["gpt_calls"] += 1
                    p = Path(out_base + ".png")
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b"FAKE_GENERATED_IMG")
                    return str(p)

                def close(self):
                    pass

            def fake_compose(**kwargs):
                events["compose_calls"].append(kwargs)
                out = Path(kwargs["output_path"])
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"COMPOSED_MP4")
                return {
                    "video_path": str(out),
                    "layout_mode": "split_center_top",
                    "animation_mode": "char_spin_lr",
                }

            class FakeThumbBrowser:
                def publish(self, channel_id, video_id, thumb_path, reference, publish_at, **kwargs):
                    events["seo_publishes"].append(
                        {
                            "channel_id": channel_id,
                            "video_id": video_id,
                            "thumb_path": thumb_path,
                            "title": reference["title"],
                            "publish_at": publish_at,
                        }
                    )
                    return {
                        "verified": True,
                        "playlist_id": "PL001",
                        "video_id": video_id,
                        "channel_id": channel_id,
                        "publish_at": publish_at,
                    }

            fake_upload = types.SimpleNamespace(
                upload=lambda **kw: {"frontend_upload_id": "fup1", "scotty_resource_id": "sc1"},
                create_video=lambda **kw: "vid_new_001",
                get_processing_status=lambda cid, vid: VideoProcessingResult(state=VideoProcessingState.PROCESSED),
                _get_video_info=lambda **kw: types.SimpleNamespace(id="vid_new_001", duration_ms=120000, audio_language="en"),
            )
            fake_audio = types.SimpleNamespace(add=lambda **kw: 200, get_original_audio_language=lambda vid, cid: "en")
            fake_list = types.SimpleNamespace(list_all_videos=lambda cid, **kw: ([], None))

            def fake_norm(src, dst):
                Path(dst).write_bytes(b"NORM_JPG")
                return dst

            def fake_j2p(src, dst):
                Path(dst).write_bytes(b"NORM_PNG")
                return dst

            def fake_mux(**kwargs):
                events["mux_kwargs"].append(kwargs)
                Path(kwargs["video_out"]).write_bytes(b"FINAL_MP4")

            ctrl = AllInOnePipelineController(
                storage=storage,
                reference_factory=FakeRefBrowser,
                image_factory=FakeImageGen,
                compose_video_fn=fake_compose,
                thumbnail_factory=FakeThumbBrowser,
                upload_module=fake_upload,
                audio_module=fake_audio,
                list_module=fake_list,
                channel_lookup=lambda cid: _make_channel(cid, name="My Sleep Channel", overlay_png=""),
                duration_probe=lambda p: 180.0,
                download_ref_fn=lambda url, dst: (Path(dst).write_bytes(b"REF"), dst)[1],
                normalize_thumb_fn=fake_norm,
                jpg_to_png_fn=fake_j2p,
                intermittent_audio_fn=lambda **kw: (Path(kw["audio_out"]).write_bytes(b"AUD"), 180.0)[1],
                mux_fn=fake_mux,
                multiply_audio_fn=lambda **kw: Path(kw["output_file"]).write_bytes(b"MP3"),
                processing_poll_interval=0.0,
            )
            ctrl.change_settings(
                channel_id="UC_TEST_CHANNEL_00000001",
                mp3_folder=str(mp3_dir),
                source_video_folder=str(src_vids),
                effect_folders=eff_folders,
                overlay_title="Cứ Đi Rồi Sẽ Đến",
                overlay_song_list="Bài 1\nBài 2",
                flow_mode="add_audio_flow",
                auto_seo_enabled=True,
                start_date="2030-01-10",
                hour="18:00",
            )
            ctrl.scan_mp3_folder()
            ctrl.start("full", wait=True)

            snap = ctrl.snapshot()
            item = snap["items"][0]
            self.assertEqual(item["status"], "successful")
            self.assertEqual(item["steps"]["find_seo"], "successful")
            self.assertEqual(item["steps"]["redraw_thumb"], "successful")
            self.assertEqual(item["steps"]["compose_video"], "successful")
            self.assertEqual(item["steps"]["add_audio"], "successful")
            self.assertEqual(item["steps"]["add_description"], "successful")
            self.assertEqual(item["steps"]["auto_seo"], "successful")
            self.assertEqual(events["gpt_calls"], 1)
            self.assertEqual(len(events["compose_calls"]), 1)
            self.assertEqual(len(events["compose_calls"][0]["effect_paths"]), 4)
            self.assertEqual(len(item["selected_effects"]), 4)
            self.assertEqual(len(events["seo_publishes"]), 1)
            self.assertEqual(events["seo_publishes"][0]["thumb_path"], item["studio_thumbnail_path"])
            self.assertTrue(events["mux_kwargs"][0]["loop_transition"])
            self.assertNotIn("channel_name", events["mux_kwargs"][0])
            self.assertTrue((mp3_dir / "all_in_one_images" / PIPELINE_MANIFEST_NAME).is_file())

            # Resuming with storage reloaded does NOT redo completed stages
            ctrl2 = AllInOnePipelineController(
                storage=storage,
                reference_factory=FakeRefBrowser,
                image_factory=FakeImageGen,
                compose_video_fn=fake_compose,
                thumbnail_factory=FakeThumbBrowser,
                upload_module=fake_upload,
                audio_module=fake_audio,
                list_module=fake_list,
                channel_lookup=lambda cid: _make_channel(cid, name="My Sleep Channel"),
            )
            ctrl2.set_selected({"Calm River"})
            ctrl2.start("full", wait=True)
            self.assertEqual(events["ref_calls"], 1)
            self.assertEqual(events["gpt_calls"], 1)
            self.assertEqual(len(events["compose_calls"]), 1)
            self.assertEqual(len(events["seo_publishes"]), 1)

    def test_auto_seo_eligibility_matrix(self):
        cases = [
            ("successful", "unsuccessful", True),
            ("unsuccessful", "successful", True),
            ("unsuccessful", "unsuccessful", False),
        ]
        for add_audio_status, add_desc_status, expected_seo_run in cases:
            with self.subTest(add_audio=add_audio_status, add_desc=add_desc_status):
                ok, _ = is_auto_seo_eligible(
                    {"steps": {"add_audio": add_audio_status, "add_description": add_desc_status}}
                )
                self.assertIs(ok, expected_seo_run)

                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    storage = MemoryStorage()
                    mp3_dir = _setup_mp3_folder(tmp_path, ("Track One.mp3",))
                    src_vids, _ = _setup_source_visual_folders(tmp_path, num_effect_folders=0)
                    seo_calls = []

                    class FakeAudio:
                        def add(self, **kw):
                            if kw.get("audio_content_type") == "descriptive":
                                if add_desc_status != "successful":
                                    raise RuntimeError("desc failed")
                                return 200
                            if add_audio_status != "successful":
                                raise RuntimeError("audio failed")
                            return 200

                        def get_original_audio_language(self, vid, cid):
                            return "en"

                    class FakeThumb:
                        def publish(self, *args, **kwargs):
                            seo_calls.append(args)
                            return {"verified": True, "playlist_id": "PL1"}

                    fake_upload = types.SimpleNamespace(
                        upload=lambda **kw: {"frontend_upload_id": "f1", "scotty_resource_id": "s1"},
                        create_video=lambda **kw: "vid_123",
                        get_processing_status=lambda cid, vid: VideoProcessingResult(state=VideoProcessingState.PROCESSED),
                        _get_video_info=lambda **kw: types.SimpleNamespace(id="vid_123", duration_ms=90000, audio_language="en"),
                    )

                    ctrl = AllInOnePipelineController(
                        storage=storage,
                        reference_factory=lambda: types.SimpleNamespace(
                            find=lambda *a, **kw: {
                                "video_id": "ref1",
                                "title": "Ref Title",
                                "description": "Ref Desc",
                                "thumbnail": "https://i.ytimg.com/vi/ref1/hqdefault.jpg",
                            },
                            close=lambda: None,
                        ),
                        image_factory=lambda s: types.SimpleNamespace(
                            ensure_ready=lambda **kw: True,
                            generate=lambda ref_p, pr, ref, base, **kw: (Path(base + ".png").write_bytes(b"I"), base + ".png")[1],
                            close=lambda: None,
                        ),
                        compose_video_fn=lambda **kw: (
                            Path(kw["output_path"]).parent.mkdir(parents=True, exist_ok=True),
                            Path(kw["output_path"]).write_bytes(b"V"),
                            {"video_path": str(kw["output_path"])},
                        )[2],
                        thumbnail_factory=FakeThumb,
                        upload_module=fake_upload,
                        audio_module=FakeAudio(),
                        list_module=types.SimpleNamespace(list_all_videos=lambda cid, **kw: ([], None)),
                        channel_lookup=lambda cid: _make_channel(cid),
                        duration_probe=lambda p: 90.0,
                        download_ref_fn=lambda url, dst: (Path(dst).write_bytes(b"R"), dst)[1],
                        normalize_thumb_fn=lambda s, d: (Path(d).write_bytes(b"J"), d)[1],
                        jpg_to_png_fn=lambda s, d: (Path(d).write_bytes(b"P"), d)[1],
                        intermittent_audio_fn=lambda **kw: (Path(kw["audio_out"]).write_bytes(b"A"), 90.0)[1],
                        mux_fn=lambda **kw: Path(kw["video_out"]).write_bytes(b"M"),
                        multiply_audio_fn=lambda **kw: Path(kw["output_file"]).write_bytes(b"X"),
                        processing_poll_interval=0.0,
                    )
                    orig_sleep = aio_mod.time.sleep
                    aio_mod.time.sleep = lambda _s: None
                    try:
                        ctrl.change_settings(
                            channel_id="UC_TEST_CHANNEL_00000001",
                            mp3_folder=str(mp3_dir),
                            source_video_folder=str(src_vids),
                            flow_mode="add_audio_flow",
                            auto_seo_enabled=True,
                            start_date="2030-01-10",
                            hour="18:00",
                        )
                        ctrl.scan_mp3_folder()
                        ctrl.start("full", wait=True)
                    finally:
                        aio_mod.time.sleep = orig_sleep

                    item = ctrl.snapshot()["items"][0]
                    self.assertEqual(len(seo_calls), 1 if expected_seo_run else 0)
                    if expected_seo_run:
                        self.assertEqual(item["steps"]["auto_seo"], "successful")
                        self.assertEqual(item["status"], "successful")
                    else:
                        self.assertEqual(item["steps"]["auto_seo"], "skipped")
                        self.assertEqual(item["status"], "error")

    def test_auto_seo_toggle_off_skips_seo(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = MemoryStorage()
            mp3_dir = _setup_mp3_folder(tmp_path, ("Disabled SEO.mp3",))
            src_vids, _ = _setup_source_visual_folders(tmp_path, num_effect_folders=0)
            seo_calls = []

            ctrl = AllInOnePipelineController(
                storage=storage,
                reference_factory=lambda: types.SimpleNamespace(
                    find=lambda *a, **kw: {"video_id": "r1", "title": "T", "description": "D", "thumbnail": "https://i.ytimg.com/vi/r1/hqdefault.jpg"},
                    close=lambda: None,
                ),
                image_factory=lambda s: types.SimpleNamespace(
                    ensure_ready=lambda **kw: True,
                    generate=lambda ref_p, pr, ref, base, **kw: (Path(base + ".png").write_bytes(b"I"), base + ".png")[1],
                    close=lambda: None,
                ),
                compose_video_fn=lambda **kw: (
                    Path(kw["output_path"]).parent.mkdir(parents=True, exist_ok=True),
                    Path(kw["output_path"]).write_bytes(b"V"),
                    {"video_path": str(kw["output_path"])},
                )[2],
                thumbnail_factory=lambda: types.SimpleNamespace(publish=lambda *a, **kw: seo_calls.append(a)),
                upload_module=types.SimpleNamespace(
                    upload=lambda **kw: {"frontend_upload_id": "f1", "scotty_resource_id": "s1"},
                    create_video=lambda **kw: "vid_1",
                    get_processing_status=lambda cid, vid: VideoProcessingResult(state=VideoProcessingState.PROCESSED),
                    _get_video_info=lambda **kw: types.SimpleNamespace(id="vid_1", duration_ms=90000, audio_language="en"),
                ),
                audio_module=types.SimpleNamespace(add=lambda **kw: 200, get_original_audio_language=lambda vid, cid: "en"),
                list_module=types.SimpleNamespace(list_all_videos=lambda cid, **kw: ([], None)),
                channel_lookup=lambda cid: _make_channel(cid),
                duration_probe=lambda p: 90.0,
                download_ref_fn=lambda url, dst: (Path(dst).write_bytes(b"R"), dst)[1],
                normalize_thumb_fn=lambda s, d: (Path(d).write_bytes(b"J"), d)[1],
                jpg_to_png_fn=lambda s, d: (Path(d).write_bytes(b"P"), d)[1],
                intermittent_audio_fn=lambda **kw: (Path(kw["audio_out"]).write_bytes(b"A"), 90.0)[1],
                mux_fn=lambda **kw: Path(kw["video_out"]).write_bytes(b"M"),
                multiply_audio_fn=lambda **kw: Path(kw["output_file"]).write_bytes(b"X"),
                processing_poll_interval=0.0,
            )
            ctrl.change_settings(
                channel_id="UC_TEST_CHANNEL_00000001",
                mp3_folder=str(mp3_dir),
                source_video_folder=str(src_vids),
                flow_mode="add_audio_flow",
                auto_seo_enabled=False,
            )
            ctrl.scan_mp3_folder()
            ctrl.start("full", wait=True)

            item = ctrl.snapshot()["items"][0]
            self.assertEqual(item["status"], "successful")
            self.assertEqual(item["steps"]["auto_seo"], "skipped")
            self.assertEqual(seo_calls, [])

    def test_delete_back_flow_runs_with_shift_d_and_stops_without_seo(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = MemoryStorage()
            mp3_dir = _setup_mp3_folder(tmp_path, ("Delete Song.mp3",))
            src_vids, _ = _setup_source_visual_folders(tmp_path, num_effect_folders=0)
            deleted = []
            seo_calls = []
            mux_calls = []

            ctrl = AllInOnePipelineController(
                storage=storage,
                reference_factory=lambda: types.SimpleNamespace(
                    find=lambda *a, **kw: {"video_id": "r1", "title": "T", "description": "D", "thumbnail": "https://i.ytimg.com/vi/r1/hqdefault.jpg"},
                    close=lambda: None,
                ),
                image_factory=lambda s: types.SimpleNamespace(
                    ensure_ready=lambda **kw: True,
                    generate=lambda ref_p, pr, ref, base, **kw: (Path(base + ".png").write_bytes(b"I"), base + ".png")[1],
                    close=lambda: None,
                ),
                compose_video_fn=lambda **kw: (
                    Path(kw["output_path"]).parent.mkdir(parents=True, exist_ok=True),
                    Path(kw["output_path"]).write_bytes(b"V"),
                    {"video_path": str(kw["output_path"])},
                )[2],
                thumbnail_factory=lambda: types.SimpleNamespace(publish=lambda *a, **kw: seo_calls.append(a)),
                upload_module=types.SimpleNamespace(
                    upload=lambda **kw: {"frontend_upload_id": "f1", "scotty_resource_id": "s1"},
                    create_video=lambda **kw: "vid_del_1",
                ),
                list_module=types.SimpleNamespace(
                    get_copyright_statuses=lambda cid, vids: {"vid_del_1": "UPLOAD_CHECKS_DATA_COPYRIGHT_STATUS_COMPLETED"},
                ),
                delete_module=types.SimpleNamespace(
                    delete=lambda vid, cid: (deleted.append((vid, cid)), 200)[1],
                ),
                channel_lookup=lambda cid: _make_channel(cid),
                duration_probe=lambda p: 150.0,
                download_ref_fn=lambda url, dst: (Path(dst).write_bytes(b"R"), dst)[1],
                normalize_thumb_fn=lambda s, d: (Path(d).write_bytes(b"J"), d)[1],
                jpg_to_png_fn=lambda s, d: (Path(d).write_bytes(b"P"), d)[1],
                mux_fn=lambda **kw: (mux_calls.append(kw), Path(kw["video_out"]).write_bytes(b"M"))[1],
                copyright_poll_interval=0.0,
            )
            ctrl.change_settings(
                channel_id="UC_TEST_CHANNEL_00000001",
                mp3_folder=str(mp3_dir),
                source_video_folder=str(src_vids),
                flow_mode="delete_back_flow",
                auto_seo_enabled=True,
            )
            ctrl.scan_mp3_folder()
            ctrl.start("full", wait=True)

            item = ctrl.snapshot()["items"][0]
            self.assertEqual(item["status"], "successful")
            self.assertEqual(item["steps"]["delete_back"], "successful")
            self.assertEqual(item["steps"]["auto_seo"], "skipped")
            self.assertEqual(deleted, [("vid_del_1", "UC_TEST_CHANNEL_00000001")])
            self.assertEqual(seo_calls, [])
            self.assertTrue(mux_calls[0]["loop_transition"])
            self.assertTrue(mux_calls[0]["audio_file"].endswith("Delete Song.mp3"))

    def test_standalone_flows_default_name_match_and_shift_d_true(self):
        add_text = Path("web/components/add_audio_flow.py").read_text(encoding="utf-8")
        del_text = Path("web/components/delete_back_flow.py").read_text(encoding="utf-8")
        self.assertIn('{"loop_transition": True, "match_music_by_name": True, "audio_language": "en"}', add_text)
        self.assertIn('{"loop_transition": True, "match_music_by_name": True}', del_text)

    def test_long_sanitized_title_and_intermittent_cleanup_and_isolated_stage_no_ref_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = MemoryStorage()
            long_stem = "A" * 105 + " Long Tail"
            mp3_dir = _setup_mp3_folder(tmp_path, (f"{long_stem}.mp3",))
            src_vids, _ = _setup_source_visual_folders(tmp_path, num_effect_folders=0)
            out_dir = tmp_path / "custom_out"
            events = {"ref_inits": 0, "published_titles": [], "recovery_calls": []}

            def make_ref():
                events["ref_inits"] += 1
                return types.SimpleNamespace(
                    find=lambda *a, **kw: {
                        "video_id": "ref999",
                        "title": "Ref SEO",
                        "description": "Ref Desc",
                        "thumbnail": "https://i.ytimg.com/vi/ref999/maxresdefault.jpg",
                    },
                    close=lambda: None,
                )

            class FakeThumb:
                def publish(self, channel_id, video_id, thumb_path, reference, publish_at, **kwargs):
                    events["published_titles"].append(kwargs.get("expected_title"))
                    return {"verified": True, "playlist_id": "PL1"}

            fake_upload = types.SimpleNamespace(
                upload=lambda **kw: {"frontend_upload_id": "f1", "scotty_resource_id": "s1"},
                create_video=lambda **kw: "vid_long_1",
                get_processing_status=lambda cid, vid: VideoProcessingResult(state=VideoProcessingState.PROCESSED),
                _get_video_info=lambda **kw: types.SimpleNamespace(id="vid_long_1", duration_ms=100000, audio_language="en"),
            )
            fake_audio = types.SimpleNamespace(add=lambda **kw: 200, get_original_audio_language=lambda vid, cid: "en")
            fake_list = types.SimpleNamespace(list_all_videos=lambda cid, **kw: ([], None))

            ctrl = AllInOnePipelineController(
                storage=storage,
                reference_factory=make_ref,
                image_factory=lambda s: types.SimpleNamespace(
                    ensure_ready=lambda **kw: True,
                    generate=lambda ref_p, pr, ref, base, **kw: (Path(base + ".png").write_bytes(b"I"), base + ".png")[1],
                    close=lambda: None,
                ),
                compose_video_fn=lambda **kw: (
                    Path(kw["output_path"]).parent.mkdir(parents=True, exist_ok=True),
                    Path(kw["output_path"]).write_bytes(b"V"),
                    {"video_path": str(kw["output_path"])},
                )[2],
                thumbnail_factory=FakeThumb,
                upload_module=fake_upload,
                audio_module=fake_audio,
                list_module=fake_list,
                channel_lookup=lambda cid: _make_channel(cid),
                duration_probe=lambda p: 100.0,
                download_ref_fn=lambda url, dst: (Path(dst).write_bytes(b"R"), dst)[1],
                normalize_thumb_fn=lambda s, d: (Path(d).write_bytes(b"J"), d)[1],
                jpg_to_png_fn=lambda s, d: (Path(d).write_bytes(b"P"), d)[1],
                intermittent_audio_fn=lambda **kw: (Path(kw["audio_out"]).write_bytes(b"AUD"), 100.0)[1],
                mux_fn=lambda **kw: Path(kw["video_out"]).write_bytes(b"FINAL"),
                multiply_audio_fn=lambda **kw: Path(kw["output_file"]).write_bytes(b"X"),
                processing_poll_interval=0.0,
            )
            with patch.object(
                aio_mod,
                "register_audio_recovery",
                side_effect=lambda **kw: (events["recovery_calls"].append(kw), True)[1],
            ):
                ctrl.change_settings(
                    channel_id="UC_TEST_CHANNEL_00000001",
                    mp3_folder=str(mp3_dir),
                    source_video_folder=str(src_vids),
                    output_folder=str(out_dir),
                    flow_mode="add_audio_flow",
                    auto_seo_enabled=True,
                )
                ctrl.scan_mp3_folder()

                # Seed png + mp4 directly to test isolated flow_upload does not launch reference browser
                img_dir = mp3_dir / "all_in_one_images"
                vid_dir = mp3_dir / "all_in_one_videos"
                img_dir.mkdir(parents=True, exist_ok=True)
                vid_dir.mkdir(parents=True, exist_ok=True)
                (img_dir / f"{long_stem}.png").write_bytes(b"PNG")
                (img_dir / f"{long_stem}.jpg").write_bytes(b"JPG")
                (vid_dir / f"{long_stem}.mp4").write_bytes(b"MP4")
                ctrl.scan_mp3_folder()

                ctrl.start("flow_upload", wait=True)
                self.assertEqual(events["ref_inits"], 0)
                self.assertFalse(any(p.suffix == ".m4a" for p in out_dir.iterdir()))

                # Run full: still finishes auto_seo with sanitized expected_title (<=100 chars, no < >)
                ctrl.start("full", wait=True)

            item = ctrl.snapshot()["items"][0]
            self.assertEqual(item["uploaded_title"], _sanitize_title(long_stem))
            self.assertEqual(events["published_titles"], [_sanitize_title(long_stem)])
            self.assertEqual(len(events["published_titles"][0]), 100)
            self.assertTrue(events["recovery_calls"][0]["merge_languages"])

    def test_failed_audio_is_retried_and_retry_distinguishes_transient_vs_permanent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = MemoryStorage()
            mp3_dir = _setup_mp3_folder(tmp_path, ("Retry Song.mp3",))
            src_vids, _ = _setup_source_visual_folders(tmp_path, num_effect_folders=0)
            call_log = []
            state = {"attempt": 0}

            class SelectiveAudio:
                def add(self, **kw):
                    lang = kw["language"]
                    kind = kw.get("audio_content_type", "dub")
                    call_log.append((kind, lang))
                    if kind == "descriptive":
                        return 200
                    if lang == "ja":
                        state["attempt"] += 1
                        if state["attempt"] == 1:
                            # Non-retryable permanent error: should fail immediately without sleeping/retrying
                            raise RuntimeError("invalid track")
                        if state["attempt"] == 2:
                            # Retryable ConnectionError on second pipeline run: retries inline and succeeds
                            raise requests.exceptions.ConnectionError("transient drop")
                    return 200

                def get_original_audio_language(self, vid, cid):
                    return "en"

            fake_upload = types.SimpleNamespace(
                upload=lambda **kw: {"frontend_upload_id": "f1", "scotty_resource_id": "s1"},
                create_video=lambda **kw: "vid_retry_1",
                get_processing_status=lambda cid, vid: VideoProcessingResult(state=VideoProcessingState.PROCESSED),
                _get_video_info=lambda **kw: types.SimpleNamespace(id="vid_retry_1", duration_ms=90000, audio_language="en"),
            )

            ctrl = AllInOnePipelineController(
                storage=storage,
                reference_factory=lambda: types.SimpleNamespace(
                    find=lambda *a, **kw: {"video_id": "r1", "title": "T", "description": "D", "thumbnail": "https://i.ytimg.com/vi/r1/hqdefault.jpg"},
                    close=lambda: None,
                ),
                image_factory=lambda s: types.SimpleNamespace(
                    ensure_ready=lambda **kw: True,
                    generate=lambda ref_p, pr, ref, base, **kw: (Path(base + ".png").write_bytes(b"I"), base + ".png")[1],
                    close=lambda: None,
                ),
                compose_video_fn=lambda **kw: (
                    Path(kw["output_path"]).parent.mkdir(parents=True, exist_ok=True),
                    Path(kw["output_path"]).write_bytes(b"V"),
                    {"video_path": str(kw["output_path"])},
                )[2],
                thumbnail_factory=lambda: types.SimpleNamespace(publish=lambda *a, **kw: {"verified": True, "playlist_id": "PL1"}),
                upload_module=fake_upload,
                audio_module=SelectiveAudio(),
                list_module=types.SimpleNamespace(list_all_videos=lambda cid, **kw: ([], None)),
                channel_lookup=lambda cid: _make_channel(cid),
                duration_probe=lambda p: 90.0,
                download_ref_fn=lambda url, dst: (Path(dst).write_bytes(b"R"), dst)[1],
                normalize_thumb_fn=lambda s, d: (Path(d).write_bytes(b"J"), d)[1],
                jpg_to_png_fn=lambda s, d: (Path(d).write_bytes(b"P"), d)[1],
                intermittent_audio_fn=lambda **kw: (Path(kw["audio_out"]).write_bytes(b"A"), 90.0)[1],
                mux_fn=lambda **kw: Path(kw["video_out"]).write_bytes(b"M"),
                multiply_audio_fn=lambda **kw: Path(kw["output_file"]).write_bytes(b"X"),
                processing_poll_interval=0.0,
            )

            with (
                patch.object(aio_mod, "register_audio_recovery", return_value=True),
                patch.object(aio_mod, "wait_interruptibly", return_value=None) as mock_wait,
            ):
                ctrl.change_settings(
                    channel_id="UC_TEST_CHANNEL_00000001",
                    mp3_folder=str(mp3_dir),
                    source_video_folder=str(src_vids),
                    flow_mode="add_audio_flow",
                    audio_languages="ja en",
                    auto_seo_enabled=False,
                )
                ctrl.scan_mp3_folder()
                # Run 1: ja raises non-retryable RuntimeError once (no retry wait), en succeeds -> add_audio='unsuccessful'
                ctrl.start("full", wait=True)
                self.assertEqual(mock_wait.call_count, 0)
                item_after_run1 = ctrl.snapshot()["items"][0]
                self.assertEqual(item_after_run1["steps"]["add_audio"], "unsuccessful")

                # Re-select and run again: en is skipped (already done), ja retries and recovers on transient ConnectionError
                ctrl.set_selected({"Retry Song"})
                ctrl.start("flow_upload", wait=True)
                self.assertGreaterEqual(mock_wait.call_count, 1)
                item_after_run2 = ctrl.snapshot()["items"][0]
                self.assertEqual(item_after_run2["steps"]["add_audio"], "successful")
                dub_calls = [lang for kind, lang in call_log if kind == "dub"]
                self.assertEqual(dub_calls, ["ja", "en", "ja", "ja"])

    def test_all_in_one_ui_chatgpt_phoma_controls(self):
        ui_text = Path("web/components/all_in_one.py").read_text(encoding="utf-8")
        self.assertIn("wait_for_user=False", ui_text)
        self.assertNotIn("wait_for_user=True", ui_text)
        self.assertIn('"Kiểm tra tài khoản"', ui_text)
        self.assertIn('"Thêm tài khoản"', ui_text)
        self.assertIn('"Thay session"', ui_text)
        self.assertIn("password_toggle_button=True", ui_text)

    def test_full_pipeline_closes_ref_browser_after_each_find_seo_while_find_seo_only_keeps_it_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            mp3_dir = tmp_path / "mp3"
            mp3_dir.mkdir()
            (mp3_dir / "Song A.mp3").write_bytes(b"MP3A")
            (mp3_dir / "Song B.mp3").write_bytes(b"MP3B")
            src_vids, _ = _setup_source_visual_folders(tmp_path, num_effect_folders=0)

            for action_name in ("find_seo", "full"):
                events = []
                storage = MemoryStorage()
                ctrl = AllInOnePipelineController(
                    storage=storage,
                    reference_factory=lambda ev=events: types.SimpleNamespace(
                        find=lambda q, **kw: (
                            ev.append(("find", q)),
                            {
                                "video_id": "r1",
                                "title": q,
                                "description": "D",
                                "thumbnail": "https://i.ytimg.com/vi/r1/hqdefault.jpg",
                            },
                        )[1],
                        close=lambda: ev.append(("ref_close", None)),
                    ),
                    image_factory=lambda s, ev=events: types.SimpleNamespace(
                        ensure_ready=lambda **kw: True,
                        generate=lambda ref_p, pr, ref, base, **kw: (
                            ev.append(("img", ref["title"])),
                            Path(base + ".png").write_bytes(b"I"),
                            base + ".png",
                        )[2],
                        close=lambda: None,
                    ),
                    compose_video_fn=lambda **kw: (
                        Path(kw["output_path"]).parent.mkdir(parents=True, exist_ok=True),
                        Path(kw["output_path"]).write_bytes(b"V"),
                        {"video_path": str(kw["output_path"])},
                    )[2],
                    thumbnail_factory=lambda: types.SimpleNamespace(
                        publish=lambda *a, **kw: {"verified": True, "playlist_id": "PL1"}
                    ),
                    upload_module=types.SimpleNamespace(
                        upload=lambda **kw: {"frontend_upload_id": "f1", "scotty_resource_id": "s1"},
                        create_video=lambda **kw: "vid1",
                        get_processing_status=lambda cid, vid: VideoProcessingResult(state=VideoProcessingState.PROCESSED),
                        _get_video_info=lambda **kw: types.SimpleNamespace(id="vid1", duration_ms=90000, audio_language="en"),
                    ),
                    audio_module=types.SimpleNamespace(add=lambda **kw: 200, get_original_audio_language=lambda v, c: "en"),
                    list_module=types.SimpleNamespace(list_all_videos=lambda cid, **kw: ([], None)),
                    channel_lookup=lambda cid: _make_channel(cid),
                    duration_probe=lambda p: 90.0,
                    download_ref_fn=lambda url, dst: (Path(dst).write_bytes(b"R"), dst)[1],
                    normalize_thumb_fn=lambda s, d: (Path(d).write_bytes(b"J"), d)[1],
                    jpg_to_png_fn=lambda s, d: (Path(d).write_bytes(b"P"), d)[1],
                    intermittent_audio_fn=lambda **kw: (Path(kw["audio_out"]).write_bytes(b"A"), 90.0)[1],
                    mux_fn=lambda **kw: Path(kw["video_out"]).write_bytes(b"M"),
                    multiply_audio_fn=lambda **kw: Path(kw["output_file"]).write_bytes(b"X"),
                    processing_poll_interval=0.0,
                )
                with patch.object(aio_mod, "register_audio_recovery", return_value=True):
                    ctrl.change_settings(
                        channel_id="UC_TEST_CHANNEL_00000001",
                        mp3_folder=str(mp3_dir),
                        source_video_folder=str(src_vids),
                        flow_mode="add_audio_flow",
                        audio_languages="en",
                        auto_seo_enabled=False,
                    )
                    ctrl.scan_mp3_folder()
                    ctrl.start(action_name, wait=True)

                if action_name == "find_seo":
                    self.assertEqual(
                        events,
                        [("find", "Song A"), ("find", "Song B"), ("ref_close", None)],
                    )
                else:
                    self.assertEqual(
                        events,
                        [
                            ("find", "Song A"),
                            ("ref_close", None),
                            ("img", "Song A"),
                            ("find", "Song B"),
                            ("ref_close", None),
                            ("img", "Song B"),
                            ("ref_close", None),
                        ],
                    )

    def test_changing_title_or_effects_invalidates_compose_signature_and_keeps_seo_thumb(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = MemoryStorage()
            mp3_dir = _setup_mp3_folder(tmp_path, ("Song Alpha.mp3",))
            src_vids, eff_folders = _setup_source_visual_folders(tmp_path, num_effect_folders=4)
            events = {"ref": 0, "gpt": 0, "compose": []}

            def fake_compose(**kw):
                events["compose"].append(kw)
                out = Path(kw["output_path"])
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"COMPOSED")
                return {"video_path": str(out), "layout_mode": "left_showcase", "animation_mode": "wave"}

            ctrl = AllInOnePipelineController(
                storage=storage,
                reference_factory=lambda: types.SimpleNamespace(
                    find=lambda *a, **kw: (
                        events.__setitem__("ref", events["ref"] + 1),
                        {"video_id": "r1", "title": "T", "description": "D", "thumbnail": "https://i.ytimg.com/vi/r1/hqdefault.jpg"},
                    )[1],
                    close=lambda: None,
                ),
                image_factory=lambda s: types.SimpleNamespace(
                    ensure_ready=lambda **kw: True,
                    generate=lambda *a, **kw: (
                        events.__setitem__("gpt", events["gpt"] + 1),
                        (tmp_path / "g.png").write_bytes(b"I"),
                        str(tmp_path / "g.png"),
                    )[2],
                    close=lambda: None,
                ),
                compose_video_fn=fake_compose,
                duration_probe=lambda p: 120.0,
                download_ref_fn=lambda url, dst: (Path(dst).write_bytes(b"R"), dst)[1],
                normalize_thumb_fn=lambda s, d: (Path(d).write_bytes(b"J"), d)[1],
                jpg_to_png_fn=lambda s, d: (Path(d).write_bytes(b"P"), d)[1],
            )
            ctrl.change_settings(
                mp3_folder=str(mp3_dir),
                source_video_folder=str(src_vids),
                effect_folders=eff_folders,
                overlay_title="Title V1",
                overlay_song_list="Song 1\nSong 2",
            )
            ctrl.scan_mp3_folder()
            ctrl.start("find_seo", wait=True)
            ctrl.start("redraw_thumb", wait=True)
            ctrl.start("compose_video", wait=True)
            self.assertEqual(len(events["compose"]), 1)
            self.assertEqual(len(events["compose"][0]["effect_paths"]), 4)

            # Updating Title invalidates compose_signature and re-composes without redoing SEO or ChatGPT
            ctrl.change_settings(overlay_title="Title V2")
            ctrl.start("compose_video", wait=True)
            self.assertEqual(events["ref"], 1)
            self.assertEqual(events["gpt"], 1)
            self.assertEqual(len(events["compose"]), 2)
            self.assertEqual(events["compose"][1]["overlay_title"], "Title V2")


if __name__ == "__main__":
    unittest.main()
