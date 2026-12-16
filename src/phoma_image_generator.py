"""Adapt phoma image jobs to the resumable publishing workflow."""
import base64
import json
import re
import shutil
import uuid
from pathlib import Path

from loguru import logger

from src import gpt_service
from src.paths import get_data_dir
from src.publishing_browser import ChatGPTSessionNeedsAction
from src.task_runtime import TaskStopped, check_stopped, wait_interruptibly
from src.video_publishing import reference_search_query


IMAGE_MODELS = ("gpt-image-2", "gpt-6", "gpt-6-medium", "gpt-6-high")
_ERRORS = {
    "account_auth": "Session ChatGPT không hợp lệ hoặc đã hết hạn. Hãy thay session.",
    "account_challenge": "ChatGPT yêu cầu xác minh. Hãy kiểm tra tài khoản và thử lại sau.",
    "app_access": "ChatGPT từ chối truy cập. Hãy kiểm tra tài khoản và thử lại sau.",
    "chrome_missing": "Không tìm thấy Google Chrome.",
    "network": "Không kết nối được tới ChatGPT.",
    "prompt_rejected": "ChatGPT từ chối nội dung tạo ảnh.",
    "rate_limited": "Tài khoản đã đạt giới hạn tạo ảnh.",
    "reference_image": "Không tải được ảnh tham chiếu.",
    "timeout": "Hết thời gian chờ ảnh ChatGPT.",
    "invalid_output": "ChatGPT không trả ảnh hợp lệ.",
    "upstream_unavailable": "Dịch vụ ChatGPT đang không khả dụng.",
    "unknown": "Không tạo được ảnh. Kiểm tra log ứng dụng để biết thêm.",
}


def parse_access_token(text):
    token = text.strip()
    if token.startswith("{"):
        try:
            session = json.loads(token)
        except json.JSONDecodeError:
            raise ValueError("Session JSON không hợp lệ.") from None
        if not isinstance(session, dict):
            raise ValueError("Session JSON không hợp lệ.")
        token = session.get("accessToken") or session.get("access_token")
    elif token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not isinstance(token, str) or not token.strip() or any(char.isspace() for char in token.strip()):
        raise ValueError("Hãy nhập Session JSON có accessToken hoặc access token, không phải cookie.")
    if "=" in token or len(token) > 100000:
        raise ValueError("Access token không hợp lệ; không dùng Cookie header.")
    return token.strip()


def generated_image(job_id):
    identifier = str(uuid.UUID(job_id))
    root = get_data_dir() / "gpt_runtime" / "app" / "gpt" / "images"
    for suffix in (".png", ".jpg", ".webp"):
        path = root / (identifier + suffix)
        if path.is_file():
            return path
    return None


_LEADING_TRACK_PREFIX_RE = re.compile(r"^\s*(?:[•\-\*·]\s*)?\d{1,3}\s*[\.\)\-:]\s*")
_TRAILING_TRACK_SUFFIX_RE = re.compile(r"\s*[\.\-]\s*\d{1,3}\s*$")
_URL_LINE_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _clean_scanned_song_item(raw: object) -> str:
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    text = _LEADING_TRACK_PREFIX_RE.sub("", text).strip()
    text = _TRAILING_TRACK_SUFFIX_RE.sub("", text).strip()
    return text.lstrip("•-*· ").strip()


def _normalize_song_items(raw_items: object, *, limit: int = 20) -> list[str]:
    if not isinstance(raw_items, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        cleaned = _clean_scanned_song_item(raw)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if len(out) >= limit:
            break
    return out


JSON_START_TAG = "<<<TVA_JSON_START>>>"
JSON_END_TAG = "<<<TVA_JSON_END>>>"

MASTER_JSON_SYSTEM_PROMPT = (
    "[SYSTEM MASTER DIRECTIVE — HEADLESS JSON EXTRACTION ENGINE]\n"
    "You are a deterministic structured-data extraction and SEO engine for an automated video pipeline.\n"
    "STRICT OUTPUT CONTRACT (MANDATORY):\n"
    f"1. Output ONLY a single valid RFC 8259 JSON object wrapped strictly between {JSON_START_TAG} and {JSON_END_TAG}.\n"
    "2. DO NOT output greetings, explanations, markdown code fences (```), bullet commentary, or any text outside the tags.\n"
    "3. Use the EXACT JSON keys and value types specified in <OUTPUT_SCHEMA>; never rename, omit, or nest extra root keys.\n"
    "4. Escape internal line breaks inside JSON strings as \\n and internal double quotes as \\\".\n"
    "5. Preserve 100% accurate spelling and diacritics of the song's native language (Vietnamese, Spanish, Thai, English, Hindi, etc.)."
)

DEFAULT_SEO_PROMPT = '"{mp3_name}" hãy cho tôi 1 title và 1 mô tả mới tối ưu SEO và CTR nhất'
SINGER_CUTOUT_PROMPT = (
    "[MASTER IMAGE CUTOUT DIRECTIVE]\n"
    "Tách riêng ca sĩ / nhóm ca sĩ / nhân vật chính trong ảnh thumbnail đính kèm ra khỏi nền "
    "(xóa phông, xóa hoàn toàn nền cảnh vật, xóa toàn bộ chữ và logo).\n"
    "Yêu cầu bắt buộc:\n"
    "- Căn khung cận cảnh / bán thân (waist-up hero portrait) thật lớn, chủ thể chiếm 85-95% diện tích khung ảnh PNG, "
    "KHÔNG thu nhỏ đứng xa hay chừa viền trống thừa.\n"
    "- Giữ nguyên 100% khuôn mặt, mái tóc, mũ, trang phục, nhạc cụ/micro (nếu đang cầm), "
    "ánh sáng và thần thái của ca sĩ/nhân vật, đường viền tách mượt sạch.\n"
    "- Xuất ảnh PNG nền trong suốt thật sự (true transparent PNG background, alpha = 0). "
    "KHÔNG vẽ ô caro (checkerboard), KHÔNG đổ nền trắng/đen/màu, KHÔNG chèn bất kỳ chữ hay khung viền nào."
)


def wrap_master_json_prompt(
    *,
    task_name: str,
    input_context: str,
    task_rules: str,
    output_schema: str,
    user_directive: str = "",
) -> str:
    """Wrap any structured GPT query with strict sentinel JSON Master Prompt guardrails."""
    sections = [
        MASTER_JSON_SYSTEM_PROMPT,
        f"<TASK>{task_name}</TASK>",
    ]
    if user_directive.strip():
        sections.append(f"<USER_SEO_DIRECTIVE>\n{user_directive.strip()}\n</USER_SEO_DIRECTIVE>")
    sections.extend([
        f"<INPUT_CONTEXT>\n{input_context.strip()}\n</INPUT_CONTEXT>",
        f"<RULES>\n{task_rules.strip()}\n</RULES>",
        f"<OUTPUT_SCHEMA>\n{JSON_START_TAG}\n{output_schema.strip()}\n{JSON_END_TAG}\n</OUTPUT_SCHEMA>",
    ])
    return "\n\n".join(sections)


def build_thumbnail_redraw_prompt(user_prompt: str, reference_title: str = "") -> str:
    """Wrap user's thumbnail redraw instructions with concise 16:9 composition guardrails."""
    clean_prompt = str(user_prompt or "").strip()
    clean_title = " ".join(str(reference_title or "").split())
    parts = [
        "[MASTER THUMBNAIL REDRAW DIRECTIVE]",
        f"Style / Redraw Instruction: {clean_prompt}",
    ]
    if clean_title:
        parts.append(f"Title video: {clean_title}")
    parts.append(
        "Constraints: 16:9 widescreen YouTube thumbnail composition, crisp readable typography if present, "
        "do NOT draw any YouTube player progress bar, play button, timestamp badge, or watermark."
    )
    return "\n\n".join(parts)


def build_thumbnail_scan_prompt(song_title: str, reference_description: str = "") -> str:
    """Build Master-Prompt vision query to extract thumbnail text, singer presence, or playlist."""
    clean_title = " ".join(str(song_title or "").split()) or "Music Mix"
    desc_lines = []
    for raw_line in str(reference_description or "").replace("\r\n", "\n").splitlines():
        line = _URL_LINE_RE.sub("", raw_line).strip()
        if line:
            desc_lines.append(line)
    clean_desc = "\n".join(desc_lines)[:600]
    context_block = f"Song/Video Title: {clean_title}"
    if clean_desc:
        context_block += f"\nReference Description Context:\n{clean_desc}"

    rules = (
        "1. Extract ONLY intentional overlay typography printed on the thumbnail image (ignore tiny corner watermarks, "
        "YouTube player timestamps like '3:02 / 2:11:17', and incidental text on street signs or clothes):\n"
        "- has_thumb_text (boolean): true ONLY if real main headline/title or playlist tracklist typography appears on the thumbnail; otherwise false.\n"
        "- has_person (boolean): true if ANY singer, person, couple, band, or character figure appears in the image; "
        "false ONLY when the thumbnail is 100% pure scenery/nature/object with zero people.\n"
        "- thumb_title (string): verbatim main headline/title on the thumbnail (preserve exact language & accents; \"\" if none).\n"
        "- thumb_subtitle (string): verbatim secondary subtitle/badge (e.g. \"PLAYLIST\", tagline; \"\" if none, never duplicate thumb_title).\n"
        "- thumb_songs (string[]): ordered track names if >= 2 songs appear on the thumbnail (strip track numbers like '01.', '1)', '.09' and bullets; deduplicate repeated columns; [] if no playlist on thumbnail).\n"
        "2. generated_songs (string[]): IF thumb_songs is [], invent 10 to 12 realistic song titles in the EXACT SAME language, "
        "artist/genre style, and mood as Song/Video Title (prioritize any song titles mentioned in Song/Video Title or Reference Description Context; "
        "2-6 words each, unnumbered). If thumb_songs already has >= 2 songs, set generated_songs to []."
    )
    schema = '{"has_thumb_text": boolean, "has_person": boolean, "thumb_title": "", "thumb_subtitle": "", "thumb_songs": [], "generated_songs": []}'
    return wrap_master_json_prompt(
        task_name="THUMBNAIL_VISION_SCAN_AND_PLAYLIST",
        input_context=context_block,
        task_rules=rules,
        output_schema=schema,
    )


def _strip_json_fences(text: str) -> str:
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    return cleaned


def _decode_json_dict_candidates(text: str) -> dict | None:
    cleaned = _strip_json_fences(text)
    lenient_decoder = json.JSONDecoder(strict=False)
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        snippet = cleaned[idx:]
        try:
            obj, _end = lenient_decoder.raw_decode(snippet)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            # Repair trailing commas and smart quotes inside candidate JSON block.
            end_brace = snippet.rfind("}")
            if end_brace > 0:
                repaired = snippet[: end_brace + 1]
                repaired = repaired.replace("“", '"').replace("”", '"')
                repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
                try:
                    obj, _ = lenient_decoder.raw_decode(repaired)
                    if isinstance(obj, dict):
                        return obj
                except json.JSONDecodeError:
                    pass
    return None


def _extract_first_json_dict(raw_text: str) -> dict:
    raw = str(raw_text or "")
    if JSON_START_TAG in raw:
        after_start = raw.split(JSON_START_TAG, 1)[1]
        sentinel_slice = after_start.split(JSON_END_TAG, 1)[0] if JSON_END_TAG in after_start else after_start
        obj = _decode_json_dict_candidates(sentinel_slice)
        if obj is not None:
            return obj
    obj = _decode_json_dict_candidates(raw)
    if obj is not None:
        return obj
    raise ValueError("ChatGPT không trả về JSON hợp lệ.")


def _parse_labeled_seo_fallback(raw_text: str) -> dict[str, str] | None:
    cleaned = _strip_json_fences(raw_text).replace(JSON_START_TAG, "").replace(JSON_END_TAG, "").strip()
    if not cleaned:
        return None
    title_match = re.search(
        r"(?im)^(?:\*\*|#+\s*)?(?:title|tiêu\s*đề(?:\s*seo)?|new\s*title)(?:\*\*)?\s*[:\-]\s*(.+?)\s*$",
        cleaned,
    )
    if not title_match:
        return None
    raw_title = title_match.group(1).strip().strip('"\'“”')
    after_title = cleaned[title_match.end() :].strip()
    desc_match = re.search(
        r"(?ims)^(?:\*\*|#+\s*)?(?:description|mô\s*tả(?:\s*video|\s*seo)?)(?:\*\*)?\s*[:\-]\s*(.+)$",
        after_title,
    )
    raw_desc = (desc_match.group(1) if desc_match else after_title).strip().strip('"\'')
    title = _sanitize_youtube_text(raw_title, max_utf16_bytes=196, single_line=True)
    description = _sanitize_youtube_text(raw_desc, max_utf16_bytes=9600, single_line=False)
    if not title:
        return None
    return {"title": title, "description": description}


def parse_scanned_thumbnail_text(raw_text: str) -> dict:
    """Parse ChatGPT thumbnail OCR & playlist JSON response into a normalized dict."""
    data = _extract_first_json_dict(raw_text)
    thumb_title = " ".join(str(data.get("thumb_title") or data.get("title") or "").split())
    thumb_subtitle = " ".join(str(data.get("thumb_subtitle") or data.get("subtitle") or "").split())
    if thumb_subtitle.casefold() == thumb_title.casefold():
        thumb_subtitle = ""

    raw_thumb_songs = data.get("thumb_songs")
    if raw_thumb_songs is None:
        raw_thumb_songs = data.get("song_list")
    thumb_songs = _normalize_song_items(raw_thumb_songs)
    generated_songs = _normalize_song_items(data.get("generated_songs"))
    if len(thumb_songs) >= 2:
        # Prefer authentic tracklist scanned from the thumbnail itself.
        generated_songs = []

    raw_has = data.get("has_thumb_text")
    has_content = bool(thumb_title or thumb_subtitle or thumb_songs)
    has_thumb_text = bool(raw_has) and has_content if raw_has is not None else has_content
    raw_person = data.get("has_person")
    has_person = True if raw_person is None else bool(raw_person)

    return {
        "has_thumb_text": has_thumb_text,
        "has_person": has_person,
        "thumb_title": thumb_title,
        "thumb_subtitle": thumb_subtitle,
        "thumb_songs": thumb_songs,
        "generated_songs": generated_songs,
    }


def _sanitize_youtube_text(text: str, *, max_utf16_bytes: int, single_line: bool) -> str:
    cleaned = str(text or "").replace("<", "‹").replace(">", "›")
    if single_line:
        cleaned = " ".join(cleaned.split())
    else:
        lines = [ln.rstrip() for ln in cleaned.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if len(cleaned.encode("utf-16-le")) <= max_utf16_bytes:
        return cleaned
    trimmed = cleaned
    while trimmed and len(trimmed.encode("utf-16-le")) > max_utf16_bytes:
        trimmed = trimmed[:-1]
    if single_line and " " in trimmed:
        word_cut = trimmed.rsplit(" ", 1)[0].rstrip(" -–—:|•.,")
        if len(word_cut) >= max(8, len(trimmed) // 2):
            trimmed = word_cut
    return trimmed.rstrip()


def build_seo_generation_prompt(
    mp3_name: str,
    user_prompt_template: str = DEFAULT_SEO_PROMPT,
    *,
    reference_title: str = "",
    playlist_songs: list[str] | None = None,
) -> str:
    """Build Master-Prompt SEO query for a fresh YouTube CTR title and description."""
    clean_mp3 = reference_search_query(str(mp3_name or "")) or " ".join(str(mp3_name or "").split()) or "Music Mix"
    template = str(user_prompt_template or "").strip() or DEFAULT_SEO_PROMPT
    if "{mp3_name}" in template:
        instruction = template.replace("{mp3_name}", clean_mp3)
    elif "{ten_nhac}" in template:
        instruction = template.replace("{ten_nhac}", clean_mp3)
    else:
        instruction = f'"{clean_mp3}" {template}'

    context_lines = [f'MP3 Track Name: "{clean_mp3}"']
    clean_ref = " ".join(str(reference_title or "").split())
    if clean_ref:
        context_lines.append(f"Reference Video Topic/Language Hint (DO NOT copy verbatim): {clean_ref}")
    songs = [str(s).strip() for s in (playlist_songs or []) if str(s).strip()]
    if songs:
        context_lines.append("Playlist Tracks:\n" + "\n".join(f"{i:02d}. {s}" for i, s in enumerate(songs[:15], 1)))

    rules = (
        "- Apply <USER_SEO_DIRECTIVE> as your content goal while strictly obeying the JSON schema output contract.\n"
        "- Write in the SAME language as MP3 Track Name / Reference Topic.\n"
        "- title (string): 1 brand-new, high-CTR & YouTube-SEO title (<= 90 chars, NO '<' or '>', NO wrapping quotes, DO NOT copy Reference Title verbatim).\n"
        "- description (string): 1 complete, engaging, SEO-rich YouTube description with a compelling hook, keywords, numbered tracklist if Playlist Tracks exist, and 3-6 relevant #hashtags (NO '<' or '>')."
    )
    return wrap_master_json_prompt(
        task_name="YOUTUBE_SEO_TITLE_AND_DESCRIPTION",
        user_directive=instruction,
        input_context="\n".join(context_lines),
        task_rules=rules,
        output_schema='{"title": "...", "description": "..."}',
    )


def parse_generated_seo_metadata(raw_text: str) -> dict[str, str]:
    """Parse ChatGPT SEO title + description response (sentinel JSON or labeled fallback) and sanitize."""
    try:
        data = _extract_first_json_dict(raw_text)
        title = _sanitize_youtube_text(str(data.get("title") or ""), max_utf16_bytes=196, single_line=True)
        description = _sanitize_youtube_text(str(data.get("description") or ""), max_utf16_bytes=9600, single_line=False)
        if title:
            return {"title": title, "description": description}
    except ValueError:
        pass
    fallback = _parse_labeled_seo_fallback(raw_text)
    if fallback is not None:
        return fallback
    raise ValueError("ChatGPT không trả về tiêu đề SEO hợp lệ.")


class PhomaImageGenerator:
    def __init__(self, session_text=""):
        self.session_text = session_text
        self.account_id = None

    def update_session(self, text):
        if text.strip():
            parse_access_token(text)
        self.session_text = text
        self.account_id = None

    def close(self):
        self.account_id = None

    def ensure_ready(self, *, on_status=lambda message: None, on_state=lambda state, message: None,
                     wait_for_user=False, allow_image_result=False):
        check_stopped()
        try:
            if self.session_text:
                account = gpt_service.call("add", session=self.session_text)
                gpt_service.call("select", id=account["id"])
                self.account_id = account["id"]
                self.session_text = ""
            accounts = gpt_service.call("accounts")
            if self.account_id is None:
                self.account_id = next((account["id"] for account in accounts if account.get("active")), None)
            if not any(account["id"] == self.account_id for account in accounts):
                raise ChatGPTSessionNeedsAction("Hãy thêm và chọn tài khoản GPT bằng Session JSON hoặc access token.", reason="login")
            if not wait_for_user:
                on_status("Đang kiểm tra tài khoản GPT bằng backend phoma…")
                gpt_service.call("check", id=self.account_id)
        except gpt_service.GPTServiceError as error:
            if error.code in ("account_auth", "account_challenge", "app_access"):
                raise ChatGPTSessionNeedsAction(str(error), reason="verification") from None
            raise
        check_stopped()
        on_state("ready", "Tài khoản GPT đã chọn; dùng backend phoma để tạo thumbnail.")

    def generate(self, reference_image, prompt, reference, destination, *, video_id="", request=None,
                 conversation_url="", on_request=lambda request: None, on_conversation=lambda url: None,
                 on_state=lambda state, message: None, on_progress=lambda message: None,
                 model="gpt-image-2", cleanup=False):
        check_stopped()
        receipt = dict(request or {})
        if receipt and (receipt.get("video_id") != video_id or receipt.get("title") != reference["title"]):
            raise ValueError("Mã yêu cầu ảnh không thuộc đúng video và nguồn tham chiếu.")
        if (receipt and receipt.get("provider") != "phoma") or (conversation_url and not receipt):
            raise ValueError("Yêu cầu ảnh cũ dùng Selenium. Bấm Tạo lại ảnh chưa tải để chuyển sang phoma.")
        if receipt.get("status") in ("error", "cancelled", "not_sent"):
            receipt = {}
        job_id = receipt.get("job_id")
        if receipt and not job_id:
            raise ValueError("Yêu cầu phoma đã lưu thiếu mã tác vụ. Bấm Tạo lại ảnh chưa tải nếu muốn gửi yêu cầu mới.")
        if not job_id:
            self.ensure_ready(wait_for_user=True, on_state=on_state)
            path = Path(reference_image)
            if path.stat().st_size > 15000000:
                raise ValueError("Ảnh tham chiếu vượt giới hạn 15 MB.")
            content = base64.b64encode(path.read_bytes()).decode("ascii")
            on_progress("Đang gửi ảnh tham chiếu và prompt tới backend phoma…")
            job = gpt_service.call(
                "start", id=self.account_id, prompt=build_thumbnail_redraw_prompt(prompt, reference["title"]),
                model=model, size="16:9", cleanup=cleanup,
                images=[{"name": path.name, "content": content}],
            )
            job_id = job["id"]
            receipt = {"provider": "phoma", "job_id": job_id, "video_id": video_id,
                       "title": reference["title"], "status": "sent"}
            try:
                on_request(dict(receipt))
            except Exception:
                self._cancel(job_id)
                raise
        try:
            while True:
                check_stopped()
                try:
                    job = gpt_service.call("job", id=job_id)
                except gpt_service.GPTServiceError as error:
                    if error.code == "job_missing":
                        if generated_image(job_id) is None:
                            raise ValueError("Backend đã khởi động lại và chưa có ảnh của yêu cầu đã lưu. Bấm Tạo lại ảnh chưa tải nếu muốn gửi yêu cầu mới.") from None
                        job = {"status": "success"}
                    else:
                        raise
                if job["status"] == "success":
                    source = generated_image(job_id)
                    if source is None:
                        raise ValueError("Tác vụ GPT báo hoàn thành nhưng không tìm thấy tệp ảnh.")
                    output = Path(destination).with_suffix(source.suffix)
                    shutil.copyfile(source, output)
                    check_stopped()
                    on_request({**receipt, "status": "success"})
                    on_progress("Đã tải ảnh GPT bằng backend phoma.")
                    return str(output)
                if job["status"] in ("error", "cancelled"):
                    on_request({**receipt, "status": job["status"]})
                    code = job.get("errorCode", "unknown")
                    message = _ERRORS.get(code, f"Lỗi GPT: {code}")
                    if code in ("account_auth", "account_challenge", "app_access"):
                        raise ChatGPTSessionNeedsAction(message, reason="verification")
                    if code == "rate_limited":
                        raise ChatGPTSessionNeedsAction(message, reason="quota")
                    raise ValueError("Tác vụ GPT đã bị hủy." if job["status"] == "cancelled" else message)
                on_progress("GPT đang tạo thumbnail: " + job["stage"])
                wait_interruptibly(2)
        except TaskStopped:
            job = self._cancel(job_id)
            on_request({**receipt, "status": job["status"]})
            raise

    def _run_scan_job(
        self,
        *,
        prompt: str,
        images: list[dict],
        model: str = "gpt-image-2",
        cleanup: bool = True,
        progress_prefix: str = "GPT đang xử lý: ",
        parser=None,
        max_parse_attempts: int = 2,
        on_state=lambda state, message: None,
        on_progress=lambda message: None,
    ):
        attempts = max(1, int(max_parse_attempts)) if parser is not None else 1
        last_parse_err: ValueError | None = None
        for attempt in range(attempts):
            check_stopped()
            self.ensure_ready(wait_for_user=True, on_state=on_state)
            chosen_model = model if model in IMAGE_MODELS else IMAGE_MODELS[0]
            cur_prompt = (
                prompt
                if attempt == 0
                else (
                    prompt
                    + f"\n\nCRITICAL RETRY REMINDER: Output ONLY one valid JSON object wrapped strictly between {JSON_START_TAG} and {JSON_END_TAG}."
                )
            )
            job = gpt_service.call(
                "start_scan",
                id=self.account_id,
                prompt=cur_prompt,
                model=chosen_model,
                cleanup=bool(cleanup),
                images=images,
            )
            job_id = job["id"]
            try:
                while True:
                    check_stopped()
                    job = gpt_service.call("job", id=job_id)
                    if job["status"] == "success":
                        raw_text = str(job.get("textResult") or "")
                        if parser is None:
                            return raw_text
                        try:
                            return parser(raw_text)
                        except ValueError as exc:
                            last_parse_err = exc
                            logger.warning(
                                "GPT scan response parse failed (attempt {}/{}): {}",
                                attempt + 1,
                                attempts,
                                exc,
                            )
                            break
                    if job["status"] in ("error", "cancelled"):
                        code = job.get("errorCode", "unknown")
                        message = _ERRORS.get(code, f"Lỗi GPT: {code}")
                        if code in ("account_auth", "account_challenge", "app_access"):
                            raise ChatGPTSessionNeedsAction(message, reason="verification")
                        if code == "rate_limited":
                            raise ChatGPTSessionNeedsAction(message, reason="quota")
                        raise ValueError("Tác vụ GPT đã bị hủy." if job["status"] == "cancelled" else message)
                    on_progress(progress_prefix + str(job.get("stage") or "processing"))
                    wait_interruptibly(1)
            except TaskStopped:
                self._cancel(job_id)
                raise
        assert last_parse_err is not None
        raise last_parse_err

    def scan_thumbnail_text(
        self,
        reference_image,
        *,
        song_title="",
        reference_description="",
        model="gpt-image-2",
        cleanup=True,
        on_state=lambda state, message: None,
        on_progress=lambda message: None,
    ):
        """Scan reference thumbnail text, singer presence, and invent a matching playlist if missing."""
        check_stopped()
        path = Path(reference_image)
        if path.stat().st_size > 15000000:
            raise ValueError("Ảnh tham chiếu vượt giới hạn 15 MB.")
        content = base64.b64encode(path.read_bytes()).decode("ascii")
        prompt = build_thumbnail_scan_prompt(song_title, reference_description)
        on_progress("Đang nhờ ChatGPT quét chữ & tạo playlist từ thumbnail gốc…")
        parsed = self._run_scan_job(
            prompt=prompt,
            images=[{"name": path.name, "content": content}],
            model=model,
            cleanup=cleanup,
            progress_prefix="GPT đang quét chữ & playlist: ",
            parser=parse_scanned_thumbnail_text,
            on_state=on_state,
            on_progress=on_progress,
        )
        on_progress("Đã quét xong chữ & playlist cho video.")
        return parsed

    def generate_seo_metadata(
        self,
        mp3_name: str,
        *,
        seo_prompt: str = DEFAULT_SEO_PROMPT,
        reference_title: str = "",
        playlist_songs: list[str] | None = None,
        model: str = "gpt-image-2",
        cleanup: bool = True,
        on_state=lambda state, message: None,
        on_progress=lambda message: None,
    ) -> dict[str, str]:
        """Ask ChatGPT for a fresh SEO + CTR YouTube title and description for one MP3."""
        prompt = build_seo_generation_prompt(
            mp3_name,
            seo_prompt,
            reference_title=reference_title,
            playlist_songs=playlist_songs,
        )
        on_progress("Đang nhờ ChatGPT viết Title & Mô tả SEO mới…")
        parsed = self._run_scan_job(
            prompt=prompt,
            images=[],
            model=model,
            cleanup=cleanup,
            progress_prefix="GPT đang viết SEO Title & Mô tả: ",
            parser=parse_generated_seo_metadata,
            on_state=on_state,
            on_progress=on_progress,
        )
        on_progress(f"Đã tạo Title SEO mới: {parsed['title'][:50]}")
        return parsed

    def extract_singer_cutout(
        self,
        thumbnail_image,
        destination,
        *,
        prompt: str = SINGER_CUTOUT_PROMPT,
        model: str = "gpt-image-2",
        cleanup: bool = True,
        on_state=lambda state, message: None,
        on_progress=lambda message: None,
    ) -> str:
        """Ask ChatGPT to separate the singer from the new thumbnail into a transparent PNG."""
        check_stopped()
        self.ensure_ready(wait_for_user=True, on_state=on_state)
        path = Path(thumbnail_image)
        if path.stat().st_size > 15000000:
            raise ValueError("Ảnh tham chiếu vượt giới hạn 15 MB.")
        content = base64.b64encode(path.read_bytes()).decode("ascii")
        chosen_model = model if model in IMAGE_MODELS else IMAGE_MODELS[0]
        on_progress("Đang gửi thumbnail mới tới ChatGPT để tách ca sĩ xóa nền…")
        job = gpt_service.call(
            "start",
            id=self.account_id,
            prompt=str(prompt or SINGER_CUTOUT_PROMPT).strip(),
            model=chosen_model,
            size="auto",
            cleanup=bool(cleanup),
            images=[{"name": path.name, "content": content}],
        )
        job_id = job["id"]
        try:
            while True:
                check_stopped()
                job = gpt_service.call("job", id=job_id)
                if job["status"] == "success":
                    source = generated_image(job_id)
                    if source is None:
                        raise ValueError("ChatGPT báo tách ca sĩ xong nhưng không thấy file ảnh.")
                    dest_path = Path(destination)
                    dest_path.parent.mkdir(parents=True, exist_ok=True)
                    output = dest_path.with_suffix(source.suffix)
                    shutil.copyfile(source, output)
                    check_stopped()
                    on_progress("Đã tải ảnh tách ca sĩ từ ChatGPT.")
                    return str(output)
                if job["status"] in ("error", "cancelled"):
                    code = job.get("errorCode", "unknown")
                    message = _ERRORS.get(code, f"Lỗi GPT: {code}")
                    if code in ("account_auth", "account_challenge", "app_access"):
                        raise ChatGPTSessionNeedsAction(message, reason="verification")
                    if code == "rate_limited":
                        raise ChatGPTSessionNeedsAction(message, reason="quota")
                    raise ValueError("Tác vụ tách ca sĩ GPT đã bị hủy." if job["status"] == "cancelled" else message)
                on_progress("GPT đang tách ảnh ca sĩ xóa nền: " + str(job.get("stage") or "processing"))
                wait_interruptibly(2)
        except TaskStopped:
            self._cancel(job_id)
            raise

    @staticmethod
    def _cancel(job_id):
        try:
            return gpt_service.call("cancel", id=job_id)
        except gpt_service.GPTServiceError:
            logger.exception("Không hủy được tác vụ GPT {}", job_id)
            raise
