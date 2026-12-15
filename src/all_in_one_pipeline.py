"""Unified MP3 -> YouTube SEO -> ChatGPT Thumb -> Local Visual Composer -> Flow -> Auto SEO controller."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import random
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import requests
from loguru import logger

from src.audio_language import (
    audio_error_message,
    parse_language_codes,
    summarize_audio_errors,
)
from src.audio_recovery import get_audio_mutation_guard, register_audio_recovery
from src.module.audio_module import update_audio_module
from src.module.delete_video_module import delete_video_module
from src.module.list_videos_module import list_videos_module
from src.module.upload_video_module import (
    VideoProcessingResult,
    VideoProcessingState,
    _sanitize_title,
    upload_video_module,
)
from src.music_assignment import build_balanced_music_plan
from src.paths import get_data_dir
from src.phoma_image_generator import PhomaImageGenerator
from src.playlist_visual_composer import (
    EFFECT_MEDIA_EXTENSIONS,
    TEXT_ANIMATION_MODES,
    TEXT_LAYOUT_MODES,
    active_effect_folders,
    compose_master_playlist_video,
    list_folder_media,
    normalize_effect_folders,
    pick_least_used_file,
)
from src.publishing_browser import (
    ChatGPTSessionNeedsAction,
    StudioThumbnailBrowser,
    YouTubeReferenceBrowser,
    download_reference_image,
    normalize_thumbnail,
)
from src.state_manager import state_manager
from src.task_runtime import (
    TaskStopped,
    bind_run_context,
    check_stopped,
    create_run_context,
    current_run_context,
    run_owned_process,
    wait_interruptibly,
)
from src.utils import (
    AUDIO_EXTENSIONS,
    VIDEO_EXTENSIONS,
    build_intermittent_audio,
    get_channels_info,
    get_video_duration,
    list_media_files,
    multiply_audio,
    mux_audio_into_video,
    normalize_path,
)
from src.video_publishing import first_song, plan_daily, schedule_timestamp
from src.video_scan_dates import VIETNAM_TIMEZONE

STATE_KEY = "all_in_one_pipeline"
PIPELINE_MANIFEST_NAME = "pipeline_manifest.json"
DEFAULT_IMAGE_PROMPT = (
    "Vẽ lại thumbnail dựa trên ảnh tham chiếu, bố cục rõ ràng, chữ dễ đọc, "
    "phù hợp nội dung bài nhạc; tỷ lệ 16:9."
)

COPYRIGHT_CHECK_STARTED = "UPLOAD_CHECKS_DATA_COPYRIGHT_STATUS_STARTED"
COPYRIGHT_CHECK_COMPLETED = "UPLOAD_CHECKS_DATA_COPYRIGHT_STATUS_COMPLETED"
COPYRIGHT_DELETE_READY_STATUSES = {
    COPYRIGHT_CHECK_STARTED,
    COPYRIGHT_CHECK_COMPLETED,
}

PIPELINE_ACTIONS = frozenset(
    {"full", "find_seo", "redraw_thumb", "compose_video", "muse_video", "flow_upload", "auto_seo"}
)
FLOW_MODES = frozenset({"add_audio_flow", "delete_back_flow"})

STEP_KEYS = (
    "find_seo",
    "redraw_thumb",
    "compose_video",
    "merge",
    "upload",
    "wait",
    "add_audio",
    "add_description",
    "delete_back",
    "auto_seo",
)

STEP_LABELS = {
    "pending": "Chờ",
    "processing": "Đang xử lý",
    "successful": "Xong",
    "unsuccessful": "Lỗi",
    "skipped": "Bỏ qua",
    "stopped": "Đã dừng",
}


def default_pipeline_settings() -> dict[str, Any]:
    """Return default settings with name-matching and Shift+D Cross Dissolve enabled."""
    return {
        "channel_id": "",
        "mp3_folder": "",
        "source_video_folder": "",
        "image_folder": "",
        "video_folder": "",
        "output_folder": "",
        "flow_mode": "add_audio_flow",
        "auto_seo_enabled": True,
        "match_music_by_name": True,
        "loop_transition": True,
        "audio_languages": "en",
        "image_prompt": DEFAULT_IMAGE_PROMPT,
        "image_model": "gpt-image-2",
        "image_cleanup": False,
        "effect_folders": ["", "", "", ""],
        "text_overlay_enabled": True,
        "overlay_title": "",
        "overlay_subtitle": "",
        "overlay_song_list": "",
        "auto_number_songs": True,
        "text_layout_mode": "random",
        "text_animation_mode": "random",
        "start_date": (datetime.now(VIETNAM_TIMEZONE).date() + timedelta(days=1)).isoformat(),
        "hour": "18:00",
    }


def _compose_signature(settings: dict[str, Any]) -> str:
    payload = {
        "source_video_folder": normalize_path(str(settings.get("source_video_folder") or "")),
        "effect_folders": active_effect_folders(settings.get("effect_folders")),
        "text_overlay_enabled": bool(settings.get("text_overlay_enabled", True)),
        "overlay_title": " ".join(str(settings.get("overlay_title") or "").split()),
        "overlay_subtitle": " ".join(str(settings.get("overlay_subtitle") or "").split()),
        "overlay_song_list": str(settings.get("overlay_song_list") or "").strip(),
        "auto_number_songs": bool(settings.get("auto_number_songs", True)),
        "text_layout_mode": str(settings.get("text_layout_mode") or "random"),
        "text_animation_mode": str(settings.get("text_animation_mode") or "random"),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _new_item_steps() -> dict[str, str]:
    return {key: "pending" for key in STEP_KEYS}


def _has_successful_track(results: Any) -> bool:
    if not isinstance(results, dict):
        return False
    return any(
        isinstance(entry, dict)
        and entry.get("status") in ("successful", "already_added")
        for entry in results.values()
    )


def is_auto_seo_eligible(item: dict[str, Any]) -> tuple[bool, str]:
    """Return True when at least one of Add audio or Audio description succeeded."""
    steps = item.get("steps") or {}
    add_audio_ok = steps.get("add_audio") == "successful" or _has_successful_track(
        item.get("audio_language_results")
    )
    add_desc_ok = steps.get("add_description") == "successful" or _has_successful_track(
        item.get("audio_description_results")
    )
    if add_audio_ok or add_desc_ok:
        return True, ""
    return (
        False,
        "Bỏ qua SEO tự động vì cả Add audio và Âm thanh mô tả đều thất bại.",
    )


def _export_jpg_to_png(jpg_path: Path, png_path: Path) -> Path:
    """Convert normalized 1280x720 JPEG thumbnail to PNG for Muse AI image input."""
    png_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_png = png_path.with_suffix(".tmp.png")
    try:
        from PIL import Image

        with Image.open(jpg_path) as img:
            img.convert("RGB").save(tmp_png, "PNG")
        os.replace(tmp_png, png_path)
        return png_path
    except ImportError:
        pass
    except Exception:
        tmp_png.unlink(missing_ok=True)

    run_owned_process(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(jpg_path),
            str(tmp_png),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    os.replace(tmp_png, png_path)
    return png_path


def _resolve_folder_defaults(settings: dict[str, Any]) -> tuple[Path, Path, Path, Path]:
    mp3_dir = Path(normalize_path(str(settings.get("mp3_folder") or "")))
    img_raw = normalize_path(str(settings.get("image_folder") or ""))
    vid_raw = normalize_path(str(settings.get("video_folder") or ""))
    out_raw = normalize_path(str(settings.get("output_folder") or ""))
    img_dir = Path(img_raw) if img_raw else (mp3_dir / "all_in_one_images")
    vid_dir = Path(vid_raw) if vid_raw else (mp3_dir / "all_in_one_videos")
    out_dir = Path(out_raw) if out_raw else (mp3_dir / "all_in_one_output")
    return mp3_dir, img_dir, vid_dir, out_dir


def _build_item_record(
    mp3_path: Path,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    prev = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    raw_steps = dict(prev.get("steps") or {})
    if "compose_video" not in raw_steps and "muse_video" in raw_steps:
        raw_steps["compose_video"] = raw_steps["muse_video"]
    raw_steps.pop("muse_video", None)
    steps = {**_new_item_steps(), **raw_steps}
    for k, v in list(steps.items()):
        if v == "processing":
            steps[k] = "pending"
    status = prev.get("status", "pending")
    if status == "processing":
        status = "stopped"
    return {
        "stem": mp3_path.stem,
        "mp3_name": mp3_path.name,
        "mp3_path": str(mp3_path),
        "mp3_duration": prev.get("mp3_duration"),
        "selected": bool(prev.get("selected", True)),
        "reference": dict(prev.get("reference") or {}),
        "reference_image_path": str(prev.get("reference_image_path") or ""),
        "image_path": str(prev.get("image_path") or ""),
        "studio_thumbnail_path": str(prev.get("studio_thumbnail_path") or ""),
        "video_path": str(prev.get("video_path") or ""),
        "source_video_path": str(prev.get("source_video_path") or ""),
        "selected_effects": list(prev.get("selected_effects") or []),
        "chosen_layout": str(prev.get("chosen_layout") or ""),
        "chosen_animation": str(prev.get("chosen_animation") or ""),
        "compose_signature": str(prev.get("compose_signature") or ""),
        "output_path": str(prev.get("output_path") or ""),
        "audio_path": str(prev.get("audio_path") or ""),
        "frontend_upload_id": str(prev.get("frontend_upload_id") or ""),
        "scotty_resource_id": str(prev.get("scotty_resource_id") or ""),
        "video_id": str(prev.get("video_id") or ""),
        "uploaded_title": str(prev.get("uploaded_title") or ""),
        "audio_language_results": dict(prev.get("audio_language_results") or {}),
        "audio_description_language": str(prev.get("audio_description_language") or ""),
        "audio_description_results": dict(prev.get("audio_description_results") or {}),
        "delete_requested": bool(prev.get("delete_requested", False)),
        "publish_at": prev.get("publish_at"),
        "publish_label": str(prev.get("publish_label") or ""),
        "playlist_id": str(prev.get("playlist_id") or ""),
        "steps": steps,
        "status": status,
        "detail": str(prev.get("detail") or "Chờ xử lý"),
    }


def _acquire_audio_mutation_guard_sync(channel_id: str, video_id: str):
    """Acquire per-video mutation lock while remaining responsive to Stop."""
    guard = get_audio_mutation_guard(channel_id, video_id)
    while not guard.acquire(blocking=False):
        check_stopped()
        wait_interruptibly(0.25)
    return guard


def _call_audio_update_sync(
    operation: Callable[[], int],
    *,
    max_retries: int = 3,
    base_delay: float = 2.0,
    on_retry: Callable[[int, float, BaseException], None] | None = None,
) -> int:
    """Synchronous equivalent of call_audio_update_with_retry using interruptible waits."""
    for attempt in range(max_retries + 1):
        check_stopped()
        try:
            status = operation()
            if status in (200, 409):
                return status
            error = RuntimeError(f"YouTube returned HTTP {status}")
            error.retryable = status == 429 or status >= 500  # type: ignore[attr-defined]
            raise error
        except TaskStopped:
            raise
        except Exception as exc:
            retryable = bool(getattr(exc, "retryable", False)) or isinstance(
                exc,
                (
                    requests.exceptions.Timeout,
                    requests.exceptions.ConnectionError,
                    requests.exceptions.SSLError,
                    requests.exceptions.ChunkedEncodingError,
                ),
            )
            if not retryable or attempt >= max_retries:
                raise
            delay = base_delay * (2**attempt)
            if on_retry is not None:
                on_retry(attempt + 1, delay, exc)
            wait_interruptibly(delay)
    raise RuntimeError("Audio update retry loop ended unexpectedly")


def _default_add_audio_description(
    *,
    channel_id: str,
    video_id: str,
    audio_path: str,
    languages: list[str],
    item: dict[str, Any],
    audio_mod: Any,
    upload_mod: Any,
    multiply_audio_fn: Callable[..., Any] = multiply_audio,
    persist: Callable[[], object],
    on_log: Callable[[str], None],
) -> str:
    """Upload full music track as descriptive audio across original + target languages."""
    info = upload_mod._get_video_info(video_id=video_id, channel_id=channel_id)
    if not info or info.id != video_id:
        raise RuntimeError(f"Không đọc được thông tin video {video_id}")
    language = info.audio_language or audio_mod.get_original_audio_language(video_id, channel_id)
    if not language:
        raise RuntimeError(f"Video {video_id} chưa có ngôn ngữ gốc.")
    if getattr(info, "duration_ms", 0) <= 0:
        raise RuntimeError(f"Không đọc được thời lượng video {video_id}")

    targets = parse_language_codes(" ".join([language, *languages]))
    results = dict(item.get("audio_description_results") or {})
    item["audio_description_language"] = language
    item["audio_description_results"] = results

    pending = [
        lang
        for lang in targets
        if not (isinstance(results.get(lang), dict) and results[lang].get("status") in ("successful", "already_added"))
    ]
    if not pending:
        return language

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
        matched_path = tf.name
    run_context = current_run_context()
    if run_context is not None:
        run_context.register_cleanup_path(matched_path)
    guard = None
    try:
        multiply_audio_fn(
            input_file=normalize_path(audio_path),
            output_file=matched_path,
            times=1,
            extra_minutes=0,
            video_duration_seconds=info.duration_ms / 1000.0,
        )
        guard = _acquire_audio_mutation_guard_sync(channel_id, video_id)
        errors = []
        for lang in pending:
            check_stopped()
            on_log(f"Âm thanh mô tả — đang tải {lang}…")
            try:
                status_code = _call_audio_update_sync(
                    lambda lang=lang: audio_mod.add(
                        id_video=video_id,
                        channel_id=channel_id,
                        file_name=audio_path,
                        language=lang,
                        upload_path=matched_path,
                        audio_content_type="descriptive",
                    ),
                    on_retry=lambda attempt, delay, _exc, lang=lang: on_log(
                        f"Âm thanh mô tả {lang}: thử lại sau {delay:g}s ({attempt}/3)"
                    ),
                )
            except TaskStopped:
                raise
            except Exception as exc:
                msg = audio_error_message(exc)
                results[lang] = {"status": "unsuccessful", "error": msg}
                errors.append(f"{lang}: {msg}")
                persist()
                continue
            results[lang] = {
                "status": "successful" if status_code == 200 else "already_added",
                "error": "",
            }
            persist()
        if errors:
            raise RuntimeError(f"Âm thanh mô tả thất bại: {summarize_audio_errors(errors)}")
        return language
    finally:
        if guard is not None:
            guard.release()
        try:
            Path(matched_path).unlink(missing_ok=True)
        except OSError:
            pass


class AllInOnePipelineController:
    """Orchestrate MP3 -> SEO -> ChatGPT Thumb -> Local Visual Composer -> Flow -> Auto SEO."""

    def __init__(
        self,
        *,
        storage=None,
        muse_store: Any = None,
        reference_factory=None,
        image_factory=None,
        muse_factory=None,
        compose_video_fn=None,
        thumbnail_factory=None,
        upload_module=None,
        audio_module=None,
        list_module=None,
        delete_module=None,
        channel_lookup=None,
        duration_probe=None,
        download_ref_fn=None,
        normalize_thumb_fn=None,
        jpg_to_png_fn=None,
        intermittent_audio_fn=None,
        mux_fn=None,
        multiply_audio_fn=None,
        description_audio_fn=None,
        processing_poll_interval: float = 15.0,
        processing_timeout: float = 3600.0,
        copyright_poll_interval: float = 5.0,
        copyright_timeout: float = 1800.0,
    ) -> None:
        del muse_factory
        self.storage = storage or state_manager
        self.muse_store = muse_store
        self.reference_factory = reference_factory or YouTubeReferenceBrowser
        self.image_factory = image_factory or PhomaImageGenerator
        self.compose_video_fn = compose_video_fn or compose_master_playlist_video
        self.thumbnail_factory = thumbnail_factory or StudioThumbnailBrowser
        self.upload_module = upload_module or upload_video_module
        self.audio_module = audio_module or update_audio_module
        self.list_module = list_module or list_videos_module
        self.delete_module = delete_module or delete_video_module
        self.channel_lookup = channel_lookup or get_channels_info
        self.duration_probe = duration_probe or get_video_duration
        self.download_ref_fn = download_ref_fn or download_reference_image
        self.normalize_thumb_fn = normalize_thumb_fn or normalize_thumbnail
        self.jpg_to_png_fn = jpg_to_png_fn or _export_jpg_to_png
        self.intermittent_audio_fn = intermittent_audio_fn or build_intermittent_audio
        self.mux_fn = mux_fn or mux_audio_into_video
        self.multiply_audio_fn = multiply_audio_fn or multiply_audio
        self.description_audio_fn = description_audio_fn or _default_add_audio_description
        self.processing_poll_interval = processing_poll_interval
        self.processing_timeout = processing_timeout
        self.copyright_poll_interval = copyright_poll_interval
        self.copyright_timeout = copyright_timeout

        self.lock = threading.RLock()
        saved = self.storage.load_state(STATE_KEY) or {}
        defaults = default_pipeline_settings()
        valid_keys = set(defaults)
        filtered_saved = {
            k: v for k, v in dict(saved.get("settings") or {}).items() if k in valid_keys
        }
        self.settings = {**defaults, **filtered_saved}
        if self.settings.get("flow_mode") not in FLOW_MODES:
            self.settings["flow_mode"] = "add_audio_flow"
        self.settings["effect_folders"] = normalize_effect_folders(
            self.settings.get("effect_folders"), min_slots=4
        )
        if self.settings.get("text_layout_mode") not in TEXT_LAYOUT_MODES:
            self.settings["text_layout_mode"] = "random"
        if self.settings.get("text_animation_mode") not in TEXT_ANIMATION_MODES:
            self.settings["text_animation_mode"] = "random"
        self.items: list[dict[str, Any]] = [
            _build_item_record(Path(it["mp3_path"]), it)
            for it in (saved.get("items") or [])
            if isinstance(it, dict) and it.get("mp3_path")
        ]
        self.occupied: dict[str, list[int]] = dict(saved.get("occupied") or {})
        self.logs: list[dict[str, str]] = []
        self.message = str(
            saved.get("message")
            or "Chọn kênh, nạp Folder MP3, Folder Video có sẵn và cấu hình chữ / hiệu ứng."
        )
        self.busy = False
        self.revision = 0
        self.run = None
        self.thread: threading.Thread | None = None

    def _save(self) -> None:
        self.storage.save_state(
            STATE_KEY,
            {
                "settings": self.settings,
                "items": self.items,
                "occupied": self.occupied,
                "message": self.message,
            },
        )
        self._write_manifest()

    def _write_manifest(self) -> None:
        mp3_folder = str(self.settings.get("mp3_folder") or "").strip()
        if not mp3_folder or not self.items:
            return
        try:
            _, img_dir, _, _ = _resolve_folder_defaults(self.settings)
            img_dir.mkdir(parents=True, exist_ok=True)
            manifest = {
                "updated_at": datetime.now(VIETNAM_TIMEZONE).isoformat(timespec="seconds"),
                "channel_id": self.settings.get("channel_id", ""),
                "flow_mode": self.settings.get("flow_mode", "add_audio_flow"),
                "items": [
                    {
                        "stem": it["stem"],
                        "mp3_path": it["mp3_path"],
                        "image_path": it["image_path"],
                        "studio_thumbnail_path": it["studio_thumbnail_path"],
                        "video_path": it["video_path"],
                        "video_id": it["video_id"],
                        "reference": it["reference"],
                    }
                    for it in self.items
                ],
            }
            manifest_path = img_dir / PIPELINE_MANIFEST_NAME
            tmp = manifest_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, manifest_path)
        except OSError:
            pass

    def _push_log(self, text: str, level: str = "info") -> None:
        with self.lock:
            self.logs.append(
                {"time": datetime.now().strftime("%H:%M:%S"), "level": level, "text": text}
            )
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]
            self.revision += 1

    def _progress(self, message: str, *, level: str = "info") -> None:
        with self.lock:
            self.message = message
            self.logs.append(
                {"time": datetime.now().strftime("%H:%M:%S"), "level": level, "text": message}
            )
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]
            self.revision += 1
            self._save()

    def _checkpoint_item(self, item: dict[str, Any], **updates: Any) -> None:
        step_updates = updates.pop("steps", None)
        with self.lock:
            for key, value in updates.items():
                item[key] = value
            if isinstance(step_updates, dict):
                item["steps"].update(step_updates)
            self.revision += 1
            self._save()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return copy.deepcopy(
                {
                    "settings": self.settings,
                    "items": self.items,
                    "logs": self.logs,
                    "message": self.message,
                    "busy": self.busy,
                    "revision": self.revision,
                }
            )

    def change_settings(self, **changes: Any) -> None:
        with self.lock:
            if self.busy:
                raise ValueError("Dừng tác vụ đang chạy trước khi đổi cấu hình.")
            valid_keys = set(default_pipeline_settings())
            unknown = set(changes) - valid_keys
            if unknown:
                raise ValueError(f"Cấu hình không hợp lệ: {sorted(unknown)}")
            if "flow_mode" in changes and changes["flow_mode"] not in FLOW_MODES:
                raise ValueError("Chế độ quy trình phải là add_audio_flow hoặc delete_back_flow.")
            if "text_layout_mode" in changes and changes["text_layout_mode"] not in TEXT_LAYOUT_MODES:
                raise ValueError("Kiểu bố cục chữ không hợp lệ.")
            if "text_animation_mode" in changes and changes["text_animation_mode"] not in TEXT_ANIMATION_MODES:
                raise ValueError("Kiểu hiệu ứng chữ không hợp lệ.")
            updated = dict(changes)
            if "effect_folders" in updated:
                updated["effect_folders"] = normalize_effect_folders(
                    updated["effect_folders"], min_slots=1
                )
            self.settings.update(updated)
            self.revision += 1
            self._save()

    def set_selected(self, stems: set[str]) -> None:
        with self.lock:
            if self.busy:
                raise ValueError("Dừng tác vụ trước khi thay đổi danh sách chọn.")
            for item in self.items:
                item["selected"] = item["stem"] in stems
            self.revision += 1
            self._save()

    def set_item_selected(self, stem: str, selected: bool) -> None:
        with self.lock:
            if self.busy:
                raise ValueError("Dừng tác vụ trước khi thay đổi lựa chọn.")
            for item in self.items:
                if item["stem"] == stem:
                    item["selected"] = bool(selected)
                    break
            self.revision += 1
            self._save()

    def reset_progress(self, *, clear_items: bool = False) -> None:
        with self.lock:
            if self.busy:
                raise ValueError("Dừng tác vụ trước khi xóa tiến độ.")
            if clear_items:
                self.items = []
                self.message = "Đã xóa danh sách và tiến độ."
            else:
                for item in self.items:
                    item.update(
                        _build_item_record(Path(item["mp3_path"]), None)
                    )
                self.message = "Đã đặt lại trạng thái các bài hát."
            self.logs.clear()
            self.revision += 1
            self._save()

    def scan_mp3_folder(self, folder: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            if self.busy:
                raise ValueError("Dừng tác vụ trước khi quét lại Folder MP3.")
            target = normalize_path(folder if folder is not None else str(self.settings.get("mp3_folder") or ""))
            if not target or not Path(target).is_dir():
                raise ValueError("Hãy chọn Folder MP3 hợp lệ.")
            self.settings["mp3_folder"] = target
            _, img_dir, vid_dir, _ = _resolve_folder_defaults(self.settings)

            mp3_files = list_media_files(target, AUDIO_EXTENSIONS)
            if not mp3_files:
                raise ValueError("Không tìm thấy file nhạc (.mp3, .wav, ...) trong thư mục đã chọn.")

            existing_by_path = {
                str(Path(normalize_path(it["mp3_path"])).resolve(strict=False)).casefold(): it
                for it in self.items
            }
            existing_by_stem = {it["stem"].casefold(): it for it in self.items}

            scanned: list[dict[str, Any]] = []
            for mp3 in mp3_files:
                resolved_key = str(mp3.resolve(strict=False)).casefold()
                prev = existing_by_path.get(resolved_key) or existing_by_stem.get(mp3.stem.casefold())
                rec = _build_item_record(mp3, prev)

                # Detect existing PNG/JPG/MP4 matching exact stem if on disk
                candidate_png = img_dir / f"{mp3.stem}.png"
                candidate_jpg = img_dir / f"{mp3.stem}.jpg"
                candidate_mp4 = vid_dir / f"{mp3.stem}.mp4"
                if not rec["image_path"] and candidate_png.is_file():
                    rec["image_path"] = str(candidate_png)
                if not rec["studio_thumbnail_path"] and candidate_jpg.is_file():
                    rec["studio_thumbnail_path"] = str(candidate_jpg)
                if rec["image_path"] and rec["studio_thumbnail_path"] and Path(rec["image_path"]).is_file() and Path(rec["studio_thumbnail_path"]).is_file():
                    rec["steps"]["redraw_thumb"] = "successful"
                if not rec["video_path"] and candidate_mp4.is_file():
                    rec["video_path"] = str(candidate_mp4)
                if (
                    rec["video_path"]
                    and Path(rec["video_path"]).is_file()
                    and rec.get("compose_signature") == _compose_signature(self.settings)
                ):
                    rec["steps"]["compose_video"] = "successful"
                scanned.append(rec)

            self.items = scanned
            self.message = f"Đã quét {len(scanned)} file nhạc từ Folder MP3."
            self.revision += 1
            self._save()
            return copy.deepcopy(self.items)

    def start(self, action: str = "full", *, wait: bool = False) -> None:
        if action not in PIPELINE_ACTIONS:
            raise ValueError(f"Thao tác pipeline không hợp lệ: {action}")
        normalized_action = "compose_video" if action == "muse_video" else action
        with self.lock:
            if self.busy:
                raise ValueError("Pipeline đang chạy; bấm Dừng trước khi bắt đầu lượt mới.")
            selected = [it for it in self.items if it.get("selected")]
            if not selected:
                raise ValueError("Chưa tích chọn bài hát nào trong danh sách.")
            if normalized_action in {"full", "flow_upload", "auto_seo"}:
                if not str(self.settings.get("channel_id") or "").strip():
                    raise ValueError("Chưa chọn kênh YouTube để xử lý.")
                ch = self.channel_lookup(self.settings["channel_id"])
                if not ch:
                    raise ValueError("Kênh đã chọn không tồn tại trong kho kênh. Hãy load lại kênh.")

            run = create_run_context(f"all_in_one_{normalized_action}")
            self.busy = True
            self.run = run
            self.revision += 1
            self.thread = threading.Thread(
                target=self._worker,
                args=(normalized_action, run),
                name=f"tv-all-in-one-{normalized_action}",
                daemon=True,
            )
            self.thread.start()
        if wait and self.thread is not None:
            self.thread.join()

    def stop(self) -> None:
        with self.lock:
            run = self.run
            thread = self.thread
        if run is not None:
            run.request_stop()
            self._progress("Đang dừng pipeline an toàn…")
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=15)

    def _stage_find_seo(self, item: dict[str, Any], ref_browser: Any) -> None:
        if item["steps"].get("find_seo") == "successful" and item.get("reference", {}).get("video_id"):
            return
        self._checkpoint_item(item, status="processing", steps={"find_seo": "processing"}, detail="Đang tìm video SEO trên YouTube…")
        mp3_path = Path(item["mp3_path"])
        dur = item.get("mp3_duration")
        if not dur:
            dur = float(self.duration_probe(str(mp3_path)) or 0.0)
            item["mp3_duration"] = dur
        query = first_song(item["stem"], "")
        found = ref_browser.find(
            query,
            source_title=mp3_path.name,
            duration_seconds=dur if dur > 0 else None,
        )
        self._checkpoint_item(
            item,
            reference=found,
            mp3_duration=dur,
            steps={"find_seo": "successful"},
            detail=f"SEO: {found.get('title', '')[:60]}",
        )

    def _stage_redraw_thumb(
        self,
        item: dict[str, Any],
        settings: dict[str, Any],
        image_gen: Any,
        img_dir: Path,
    ) -> None:
        existing_img = Path(item.get("image_path") or "")
        existing_thumb = Path(item.get("studio_thumbnail_path") or "")
        if (
            item["steps"].get("redraw_thumb") == "successful"
            and item.get("image_path")
            and item.get("studio_thumbnail_path")
            and existing_img.is_file()
            and existing_thumb.is_file()
        ):
            return
        ref = item.get("reference") or {}
        if not ref.get("thumbnail"):
            raise ValueError("Chưa có thumbnail tham chiếu từ bước Tìm SEO.")

        self._checkpoint_item(
            item,
            status="processing",
            steps={"redraw_thumb": "processing"},
            detail="Đang tải thumbnail gốc & vẽ lại bằng ChatGPT…",
        )
        img_dir.mkdir(parents=True, exist_ok=True)
        ref_dir = img_dir / "_reference"
        ref_dir.mkdir(parents=True, exist_ok=True)
        stem = item["stem"]
        ref_jpg = str(ref_dir / f"{stem}.reference.jpg")
        gen_base = str(ref_dir / f"{stem}.generated")
        studio_jpg = img_dir / f"{stem}.jpg"
        muse_png = img_dir / f"{stem}.png"

        downloaded_ref = self.download_ref_fn(ref["thumbnail"], ref_jpg)
        image_gen.ensure_ready(
            wait_for_user=True,
            allow_image_result=True,
            on_state=lambda _st, msg: self._push_log(f"ChatGPT ({stem}): {msg}"),
        )
        raw_generated = image_gen.generate(
            downloaded_ref,
            settings["image_prompt"],
            ref,
            gen_base,
            on_progress=lambda msg: self._push_log(f"ChatGPT ({stem}): {msg}"),
            model=settings["image_model"],
            cleanup=bool(settings.get("image_cleanup", False)),
        )
        norm_jpg = Path(self.normalize_thumb_fn(raw_generated, str(studio_jpg)))
        png_out = Path(self.jpg_to_png_fn(norm_jpg, muse_png))
        self._checkpoint_item(
            item,
            reference_image_path=str(downloaded_ref),
            studio_thumbnail_path=str(norm_jpg),
            image_path=str(png_out),
            steps={"redraw_thumb": "successful"},
            detail=f"Đã lưu ảnh mới: {png_out.name}",
        )

    def _stage_compose_video(
        self,
        item: dict[str, Any],
        settings: dict[str, Any],
        vid_dir: Path,
        *,
        rng: random.Random | None = None,
    ) -> None:
        signature = _compose_signature(settings)
        existing_vid = Path(item.get("video_path") or "")
        if (
            item["steps"].get("compose_video") == "successful"
            and item.get("video_path")
            and existing_vid.is_file()
            and item.get("compose_signature") == signature
        ):
            return

        src_folder = normalize_path(str(settings.get("source_video_folder") or ""))
        bg_candidates = list_folder_media(src_folder, VIDEO_EXTENSIONS)
        if not src_folder or not Path(src_folder).is_dir() or not bg_candidates:
            raise ValueError(
                "Hãy chọn Folder Video có sẵn chứa ít nhất 1 file video nền (.mp4, .mov, ...)."
            )

        configured_effect_folders = active_effect_folders(settings.get("effect_folders"))
        folder_candidates: list[tuple[str, list[Path]]] = []
        for eff_folder in configured_effect_folders:
            eff_dir = Path(eff_folder)
            eff_files = list_folder_media(eff_folder, EFFECT_MEDIA_EXTENSIONS)
            if not eff_dir.is_dir() or not eff_files:
                raise ValueError(
                    f"Folder hiệu ứng không hợp lệ hoặc không có file hiệu ứng (.mov/.png/.mp4): {eff_folder}"
                )
            folder_candidates.append((eff_folder, eff_files))

        chooser = rng or random.Random()
        with self.lock:
            used_bg = [str(it.get("source_video_path") or "") for it in self.items if it.get("source_video_path")]
            used_effs = [str(p) for it in self.items for p in (it.get("selected_effects") or []) if p]

        chosen_bg = pick_least_used_file(bg_candidates, used_bg, chooser)
        chosen_effects = [
            pick_least_used_file(files, used_effs, chooser)
            for _folder, files in folder_candidates
        ]

        dur = item.get("mp3_duration")
        if not dur:
            try:
                dur = float(self.duration_probe(str(item["mp3_path"])) or 0.0)
            except Exception:
                dur = 0.0

        self._checkpoint_item(
            item,
            status="processing",
            steps={"compose_video": "processing"},
            detail=f"Đang ghép video nền {chosen_bg.name} + {len(chosen_effects)} hiệu ứng + chữ…",
        )
        vid_dir.mkdir(parents=True, exist_ok=True)
        dest_mp4 = vid_dir / f"{item['stem']}.mp4"
        eff_names = ", ".join(p.name for p in chosen_effects) or "Không"
        self._push_log(
            f"Compose ({item['stem']}): Video nền={chosen_bg.name} | Hiệu ứng ({len(chosen_effects)})=[{eff_names}]"
        )
        render_info = self.compose_video_fn(
            source_video_path=str(chosen_bg),
            output_path=str(dest_mp4),
            effect_paths=[str(p) for p in chosen_effects],
            text_overlay_enabled=bool(settings.get("text_overlay_enabled", True)),
            overlay_title=str(settings.get("overlay_title") or ""),
            overlay_subtitle=str(settings.get("overlay_subtitle") or ""),
            overlay_song_list=str(settings.get("overlay_song_list") or ""),
            auto_number_songs=bool(settings.get("auto_number_songs", True)),
            text_layout_mode=str(settings.get("text_layout_mode") or "random"),
            text_animation_mode=str(settings.get("text_animation_mode") or "random"),
            target_duration=float(dur) if dur and float(dur) > 0 else None,
            loop_transition=True,
            rng=chooser,
        )
        if not isinstance(render_info, dict):
            render_info = {"video_path": str(dest_mp4)}
        out_path = str(render_info.get("video_path") or dest_mp4)
        layout_used = str(render_info.get("layout_mode") or "")
        anim_used = str(render_info.get("animation_mode") or "")
        if layout_used or anim_used:
            self._push_log(
                f"Compose ({item['stem']}): Chữ layout={layout_used or 'none'} · hiệu ứng={anim_used or 'none'}"
            )
        self._checkpoint_item(
            item,
            mp3_duration=dur or item.get("mp3_duration"),
            video_path=out_path,
            source_video_path=str(chosen_bg),
            selected_effects=[str(p) for p in chosen_effects],
            chosen_layout=layout_used,
            chosen_animation=anim_used,
            compose_signature=signature,
            steps={"compose_video": "successful", "merge": "pending"},
            detail=f"Đã ghép xong video nền + {len(chosen_effects)} hiệu ứng: {Path(out_path).name}",
        )

    def _validate_matched_pair(self, item: dict[str, Any], match_by_name: bool) -> None:
        if not match_by_name:
            return
        build_balanced_music_plan(
            [Path(item["mp3_path"])],
            [{"name": Path(item["video_path"]).name, "path": item["video_path"], "steps": {}}],
            randomize=False,
            match_by_name=True,
        )

    def _wait_add_audio_processed(self, channel_id: str, video_id: str, stem: str) -> None:
        started = time.monotonic()
        consecutive_transient = 0
        while True:
            check_stopped()
            if time.monotonic() - started > self.processing_timeout:
                raise TimeoutError(f"YouTube xử lý video quá {int(self.processing_timeout)}s ({video_id})")
            res: VideoProcessingResult = self.upload_module.get_processing_status(channel_id, video_id)
            if res.state == VideoProcessingState.PROCESSED:
                return
            if res.state == VideoProcessingState.PROCESSING:
                consecutive_transient = 0
            elif res.state == VideoProcessingState.TRANSIENT_ERROR:
                consecutive_transient += 1
                if consecutive_transient >= 3:
                    raise RuntimeError(res.message or "Lỗi tạm thời kiểm tra xử lý YouTube")
            else:
                raise RuntimeError(res.message or f"Video lỗi xử lý trên YouTube ({res.state.value})")
            self._push_log(f"{stem}: đang chờ YouTube xử lý ({int(time.monotonic() - started)}s)…")
            wait_interruptibly(self.processing_poll_interval)

    def _wait_delete_back_copyright(self, channel_id: str, video_id: str, stem: str) -> None:
        started = time.monotonic()
        while True:
            check_stopped()
            if time.monotonic() - started > self.copyright_timeout:
                raise TimeoutError(f"YouTube chưa bắt đầu kiểm tra bản quyền sau {int(self.copyright_timeout)}s")
            statuses = self.list_module.get_copyright_statuses(channel_id, {video_id}) or {}
            st = statuses.get(video_id)
            if str(st or "").strip() in COPYRIGHT_DELETE_READY_STATUSES:
                return
            self._push_log(f"{stem}: chờ YouTube check bản quyền trước khi xóa ({st or 'chờ'})…")
            wait_interruptibly(self.copyright_poll_interval)

    def _run_add_audio_track(
        self,
        item: dict[str, Any],
        *,
        channel_id: str,
        languages: list[str],
    ) -> None:
        video_id = item["video_id"]
        audio_path = item["mp3_path"]
        info = self.upload_module._get_video_info(video_id=video_id, channel_id=channel_id)
        video_dur = info.duration_ms / 1000.0 if info and getattr(info, "duration_ms", 0) > 0 else None
        results = dict(item.get("audio_language_results") or {})
        item["audio_language_results"] = results

        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            matched_path = tf.name
        run_context = current_run_context()
        if run_context is not None:
            run_context.register_cleanup_path(matched_path)
        guard = None
        try:
            if video_dur:
                self.multiply_audio_fn(
                    input_file=normalize_path(audio_path),
                    output_file=matched_path,
                    times=1,
                    extra_minutes=0,
                    video_duration_seconds=video_dur,
                )
                upload_audio_path = matched_path
            else:
                upload_audio_path = normalize_path(audio_path)

            guard = _acquire_audio_mutation_guard_sync(channel_id, video_id)
            errors = []
            for lang in languages:
                check_stopped()
                prev = results.get(lang) or {}
                if prev.get("status") in ("successful", "already_added"):
                    continue
                self._push_log(f"{item['stem']}: đang Add audio ({lang})…")
                try:
                    status_code = _call_audio_update_sync(
                        lambda lang=lang: self.audio_module.add(
                            id_video=video_id,
                            channel_id=channel_id,
                            file_name=audio_path,
                            language=lang,
                            data=None,
                            upload_path=upload_audio_path,
                        ),
                        on_retry=lambda attempt, delay, _exc, lang=lang: self._push_log(
                            f"{item['stem']}: Add audio {lang} thử lại sau {delay:g}s ({attempt}/3)"
                        ),
                    )
                except TaskStopped:
                    raise
                except Exception as exc:
                    msg = audio_error_message(exc)
                    results[lang] = {"status": "unsuccessful", "error": msg}
                    errors.append(f"{lang}: {msg}")
                    self._checkpoint_item(item, audio_language_results=results)
                    continue
                results[lang] = {
                    "status": "successful" if status_code == 200 else "already_added",
                    "error": "",
                }
                self._checkpoint_item(item, audio_language_results=results)

            completed = [
                lang
                for lang in languages
                if (results.get(lang) or {}).get("status") in ("successful", "already_added")
            ]
            if completed:
                try:
                    register_audio_recovery(
                        channel_id=channel_id,
                        video_id=video_id,
                        audio_path=audio_path,
                        languages=completed,
                        repeat_times=1,
                        extra_minutes=0,
                        merge_languages=True,
                    )
                except Exception:
                    pass
            if errors:
                self._checkpoint_item(item, steps={"add_audio": "unsuccessful"})
                self._push_log(f"{item['stem']}: Add audio lỗi ({'; '.join(errors)})", "error")
            else:
                self._checkpoint_item(item, steps={"add_audio": "successful"})
        finally:
            if guard is not None:
                guard.release()
            try:
                Path(matched_path).unlink(missing_ok=True)
            except OSError:
                pass

    def _stage_flow_and_upload(
        self,
        item: dict[str, Any],
        settings: dict[str, Any],
        out_dir: Path,
    ) -> None:
        channel_id = settings["channel_id"]
        channel = self.channel_lookup(channel_id)
        if not channel:
            raise ValueError(f"Không tìm thấy kênh {channel_id}")

        flow_mode = settings["flow_mode"]
        match_by_name = True
        loop_transition = True
        stem = item["stem"]
        video_src = Path(item.get("video_path") or "")
        if not item.get("video_path") or not video_src.is_file():
            raise ValueError("Chưa có video nền đã ghép hiệu ứng (.mp4) để chạy quy trình. Hãy chạy bước 3 trước.")
        self._validate_matched_pair(item, match_by_name)

        out_dir.mkdir(parents=True, exist_ok=True)
        overlay_png = getattr(channel, "overlay_png", "") or ""
        has_custom_visuals = bool(item.get("selected_effects")) or bool(item.get("chosen_layout")) or (
            bool(settings.get("text_overlay_enabled", True))
            and bool(
                str(settings.get("overlay_title") or "").strip()
                or str(settings.get("overlay_subtitle") or "").strip()
                or str(settings.get("overlay_song_list") or "").strip()
            )
        )
        channel_name = "" if has_custom_visuals else (getattr(channel, "name", "") or "")

        # Step: Merge (Shift+D Cross Dissolve without black start/end fades, name watermark if overlay unset)
        if item["steps"].get("merge") != "successful" or not item.get("output_path") or not Path(item["output_path"]).is_file():
            self._checkpoint_item(item, status="processing", steps={"merge": "processing"}, detail="Đang render video loop (Shift+D Cross Dissolve, không fade đen)…")
            video_out = out_dir / f"{stem}_final.mp4"
            temp_intermittent_audio: Path | None = None
            try:
                if flow_mode == "add_audio_flow":
                    with tempfile.NamedTemporaryFile(suffix=".m4a", delete=False) as tf:
                        temp_intermittent_audio = Path(tf.name)
                    run_context = current_run_context()
                    if run_context is not None:
                        run_context.register_cleanup_path(temp_intermittent_audio)
                    dur = float(
                        self.intermittent_audio_fn(
                            music_file=item["mp3_path"],
                            audio_out=str(temp_intermittent_audio),
                            play_sec=3.0,
                            mute_sec=7.0,
                        )
                    )
                    mux_audio = str(temp_intermittent_audio)
                else:
                    dur = float(self.duration_probe(item["mp3_path"]))
                    mux_audio = item["mp3_path"]

                mux_kwargs: dict[str, Any] = {
                    "video_file": str(video_src),
                    "audio_file": mux_audio,
                    "video_out": str(video_out),
                    "duration": dur,
                    "overlay_png": overlay_png or None,
                    "loop_transition": loop_transition,
                }
                if channel_name:
                    mux_kwargs["channel_name"] = channel_name
                self.mux_fn(**mux_kwargs)
            finally:
                if temp_intermittent_audio is not None:
                    try:
                        temp_intermittent_audio.unlink(missing_ok=True)
                    except OSError:
                        pass
            self._checkpoint_item(
                item,
                audio_path=item["mp3_path"],
                output_path=str(video_out),
                steps={"merge": "successful"},
            )

        # Step: Upload & create draft video on YouTube
        if item["steps"].get("upload") != "successful" or not item.get("video_id"):
            self._checkpoint_item(item, steps={"upload": "processing"}, detail="Đang upload video lên kênh YouTube…")
            if not item.get("frontend_upload_id") or not item.get("scotty_resource_id"):
                up = self.upload_module.upload(
                    channel_id=channel_id,
                    file_path=item["output_path"],
                    index=0,
                    progress={"sent": 0, "total": 0},
                )
                self._checkpoint_item(
                    item,
                    frontend_upload_id=up["frontend_upload_id"],
                    scotty_resource_id=up["scotty_resource_id"],
                )
            video_id = self.upload_module.create_video(
                channel_id=channel_id,
                scotty_resource_id=item["scotty_resource_id"],
                frontend_upload_id=item["frontend_upload_id"],
                title=stem,
            )
            self._checkpoint_item(
                item,
                video_id=video_id,
                uploaded_title=_sanitize_title(stem),
                steps={"upload": "successful"},
            )

        video_id = item["video_id"]

        if flow_mode == "delete_back_flow":
            if item["steps"].get("wait") != "successful":
                self._checkpoint_item(item, steps={"wait": "processing"}, detail="Đang chờ YouTube check bản quyền…")
                self._wait_delete_back_copyright(channel_id, video_id, stem)
                self._checkpoint_item(item, steps={"wait": "successful"})

            if item["steps"].get("delete_back") != "successful":
                self._checkpoint_item(item, steps={"delete_back": "processing"}, detail="Đang xóa video (Xóa Back Flow)…")
                already_deleted = False
                if item.get("delete_requested"):
                    statuses = self.list_module.get_copyright_statuses(channel_id, {video_id}) or {}
                    already_deleted = video_id not in statuses
                if not already_deleted:
                    self._checkpoint_item(item, delete_requested=True)
                    code = self.delete_module.delete(video_id, channel_id)
                    if code not in (200, 204):
                        raise RuntimeError(f"Xóa video thất bại (HTTP {code})")
                self._checkpoint_item(
                    item,
                    steps={
                        "delete_back": "successful",
                        "add_audio": "skipped",
                        "add_description": "skipped",
                        "auto_seo": "skipped",
                    },
                    status="successful",
                    selected=False,
                    detail="Xóa Back Flow hoàn tất và dừng theo cấu hình.",
                )
            return

        # Add Audio Flow branch
        if item["steps"].get("wait") != "successful":
            self._checkpoint_item(item, steps={"wait": "processing"}, detail="Đang chờ YouTube xử lý video…")
            self._wait_add_audio_processed(channel_id, video_id, stem)
            self._checkpoint_item(item, steps={"wait": "successful"})

        languages = parse_language_codes(settings.get("audio_languages") or "en") or ["en"]
        if item["steps"].get("add_audio") != "successful":
            self._checkpoint_item(item, steps={"add_audio": "processing"}, detail="Đang Add audio vào video…")
            try:
                self._run_add_audio_track(item, channel_id=channel_id, languages=languages)
            except TaskStopped:
                raise
            except Exception as exc:
                self._checkpoint_item(item, steps={"add_audio": "unsuccessful"})
                self._push_log(f"{stem}: Add audio lỗi ({exc}); vẫn tiếp tục Âm thanh mô tả.", "error")

        if item["steps"].get("add_description") != "successful":
            self._checkpoint_item(item, steps={"add_description": "processing"}, detail="Đang thêm Âm thanh mô tả…")
            try:
                desc_lang = self.description_audio_fn(
                    channel_id=channel_id,
                    video_id=video_id,
                    audio_path=item["mp3_path"],
                    languages=languages,
                    item=item,
                    audio_mod=self.audio_module,
                    upload_mod=self.upload_module,
                    multiply_audio_fn=self.multiply_audio_fn,
                    persist=lambda: self._checkpoint_item(item),
                    on_log=lambda msg: self._push_log(f"{stem}: {msg}"),
                )
                self._checkpoint_item(
                    item,
                    audio_description_language=desc_lang or item.get("audio_description_language", ""),
                    steps={"add_description": "successful", "delete_back": "skipped"},
                )
                if not _has_successful_track(item.get("audio_language_results")):
                    try:
                        register_audio_recovery(
                            channel_id=channel_id,
                            video_id=video_id,
                            audio_path=item["mp3_path"],
                            languages=languages,
                            repeat_times=1,
                            extra_minutes=0,
                            merge_languages=True,
                        )
                    except Exception:
                        pass
            except TaskStopped:
                raise
            except Exception as exc:
                self._checkpoint_item(
                    item,
                    steps={"add_description": "unsuccessful", "delete_back": "skipped"},
                )
                self._push_log(f"{stem}: Âm thanh mô tả lỗi ({exc})", "error")

    def _collect_occupied_timestamps(self, channel_id: str) -> list[int]:
        if channel_id in self.occupied:
            return list(self.occupied[channel_id])
        stamps: list[int] = []
        token = None
        seen_tokens: set[str] = set()
        while True:
            check_stopped()
            page, next_token = self.list_module.list_all_videos(
                channel_id, limit=100, page_token=token, scheduled_only=True
            )
            for vid in page:
                stamp = schedule_timestamp(vid)
                if stamp is not None:
                    stamps.append(int(stamp))
            if not next_token or next_token in seen_tokens:
                break
            seen_tokens.add(next_token)
            token = next_token
        self.occupied[channel_id] = list(dict.fromkeys(stamps))
        return list(self.occupied[channel_id])

    def _stage_auto_seo(
        self,
        item: dict[str, Any],
        settings: dict[str, Any],
        thumb_browser: Any,
    ) -> None:
        if settings["flow_mode"] == "delete_back_flow":
            self._checkpoint_item(
                item,
                steps={"auto_seo": "skipped"},
                status="successful",
                selected=False,
                detail="Quy trình Xóa Back Flow hoàn tất và dừng.",
            )
            return

        if not settings.get("auto_seo_enabled", True):
            eligible, _ = is_auto_seo_eligible(item)
            self._checkpoint_item(
                item,
                steps={"auto_seo": "skipped"},
                status="successful" if eligible else "error",
                selected=not eligible,
                detail="Đã hoàn tất Thêm Audio Flow (đã tắt Tự động SEO).",
            )
            return

        eligible, reason = is_auto_seo_eligible(item)
        if not eligible:
            self._checkpoint_item(
                item,
                steps={"auto_seo": "skipped"},
                status="error",
                detail=reason,
            )
            self._push_log(f"{item['stem']}: {reason}", "error")
            return

        if item["steps"].get("auto_seo") == "successful":
            return

        thumb_path = Path(item.get("studio_thumbnail_path") or "")
        ref = item.get("reference") or {}
        if not item.get("studio_thumbnail_path") or not thumb_path.is_file():
            raise ValueError("Chưa có ảnh thumbnail đã vẽ trước đó để chạy SEO tự động.")
        if not ref.get("title"):
            raise ValueError("Chưa có thông tin SEO tham chiếu để chép metadata.")

        channel_id = settings["channel_id"]
        video_id = item["video_id"]
        if not video_id:
            raise ValueError("Chưa có Video ID để SEO.")

        self._checkpoint_item(
            item,
            status="processing",
            steps={"auto_seo": "processing"},
            detail="Đang chạy Auto SEO (dùng lại ảnh thumb đã vẽ, không vẽ lại)…",
        )

        occupied_stamps = self._collect_occupied_timestamps(channel_id)
        if not item.get("publish_at"):
            planned = plan_daily(
                [{"video_id": video_id, "channel_id": channel_id, "selected": True, "status": "pending", "publish_at": None}],
                settings["start_date"],
                settings["hour"],
                occupied={channel_id: occupied_stamps},
            )
            slot = planned[0]
            publish_at = int(slot["publish_at"])
            publish_label = slot["publish_label"]
            occupied_stamps.append(publish_at)
            self.occupied[channel_id] = list(dict.fromkeys(occupied_stamps))
            self._checkpoint_item(item, publish_at=publish_at, publish_label=publish_label)
        else:
            publish_at = int(item["publish_at"])

        result = thumb_browser.publish(
            channel_id,
            video_id,
            str(thumb_path),
            ref,
            publish_at,
            expected_title=str(item.get("uploaded_title") or _sanitize_title(item["stem"])),
            expected_description="",
            on_progress=lambda step, msg: self._push_log(f"Auto SEO ({item['stem']} / {step}): {msg}"),
        )
        if not isinstance(result, dict) or result.get("verified") is not True:
            raise ValueError("Studio chưa xác nhận hoàn tất lưu SEO + thumbnail + lịch đăng.")

        self._checkpoint_item(
            item,
            playlist_id=str(result.get("playlist_id") or ""),
            steps={"auto_seo": "successful"},
            status="successful",
            selected=False,
            detail=f"Hoàn tất toàn bộ + Auto SEO ({item.get('publish_label') or publish_at}).",
        )

    def _worker(self, action: str, run) -> None:
        ref_browser = None
        image_gen = None
        thumb_browser = None
        try:
            with bind_run_context(run):
                settings = copy.deepcopy(self.settings)
                mp3_dir, img_dir, vid_dir, out_dir = _resolve_folder_defaults(settings)
                del mp3_dir
                self.occupied.pop(settings.get("channel_id", ""), None)
                selected = [it for it in self.items if it.get("selected")]

                needs_ref = action in {"full", "find_seo"} and any(
                    not (it["steps"].get("find_seo") == "successful" and (it.get("reference") or {}).get("video_id"))
                    for it in selected
                )
                needs_img = action in {"full", "redraw_thumb"}
                needs_seo = action in {"full", "auto_seo"} and settings["flow_mode"] == "add_audio_flow" and settings.get("auto_seo_enabled", True)

                if needs_ref:
                    ref_browser = self.reference_factory()
                if needs_img:
                    image_gen = self.image_factory("")
                if needs_seo:
                    thumb_browser = self.thumbnail_factory()

                for idx, item in enumerate(selected, 1):
                    check_stopped()
                    self._progress(f"[{idx}/{len(selected)}] Đang xử lý: {item['stem']}…")
                    try:
                        if action in {"full", "find_seo"}:
                            try:
                                self._stage_find_seo(item, ref_browser)
                            finally:
                                if action == "full" and ref_browser is not None:
                                    try:
                                        ref_browser.close()
                                    except Exception:
                                        pass
                        if action in {"full", "redraw_thumb"}:
                            self._stage_redraw_thumb(item, settings, image_gen, img_dir)
                        if action in {"full", "compose_video"}:
                            self._stage_compose_video(item, settings, vid_dir)
                        if action in {"full", "flow_upload"}:
                            self._stage_flow_and_upload(item, settings, out_dir)
                        if action in {"full", "auto_seo"} and action != "flow_upload":
                            self._stage_auto_seo(item, settings, thumb_browser)
                        elif action in {"find_seo", "redraw_thumb", "compose_video", "flow_upload"}:
                            # Mark ready/paused at stage boundary when running single stage
                            if item.get("status") == "processing":
                                self._checkpoint_item(item, status="pending")
                    except TaskStopped:
                        raise
                    except ChatGPTSessionNeedsAction as exc:
                        self._checkpoint_item(item, status="error", detail=f"ChatGPT cần đăng nhập lại: {exc}")
                        raise
                    except Exception as exc:
                        logger.exception("Pipeline item '{}' failed: {}", item["stem"], exc)
                        self._checkpoint_item(item, status="error", detail=f"Lỗi: {exc}")

                done_cnt = sum(1 for it in self.items if it.get("status") == "successful")
                err_cnt = sum(1 for it in self.items if it.get("status") == "error")
                self._progress(f"Hoàn tất lượt chạy ({done_cnt} xong · {err_cnt} lỗi).")
        except TaskStopped:
            self._progress("Đã dừng pipeline; tiến độ đã được lưu.")
        except Exception as exc:
            logger.exception("All-in-One worker aborted: {}", exc)
            self._progress(f"Pipeline tạm dừng: {exc}", level="error")
        finally:
            for adapter in (ref_browser, image_gen):
                if adapter is not None:
                    try:
                        adapter.close()
                    except Exception:
                        pass
            with self.lock:
                for it in self.items:
                    if it.get("status") == "processing":
                        it["status"] = "stopped"
                    for k, v in list(it["steps"].items()):
                        if v == "processing":
                            it["steps"][k] = "pending"
                self.busy = False
                self.run = None
                self.revision += 1
                self._save()
            run.cleanup()


_controller: AllInOnePipelineController | None = None
_controller_lock = threading.Lock()


def get_all_in_one_controller() -> AllInOnePipelineController:
    global _controller
    with _controller_lock:
        if _controller is None:
            _controller = AllInOnePipelineController()
        return _controller
