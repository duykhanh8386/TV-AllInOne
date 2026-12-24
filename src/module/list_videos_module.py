# RECOVERED: reconstructed from CPython 3.12 bytecode
import requests
from loguru import logger
from src.module.base import IModule, YouTubeRequestError, _response_json_or_error
from src.module.model import Video, VideoType, extract_video_view_count
from src.utils import get_channels_info
from src.task_runtime import check_stopped, post_with_stop
from src.youtube_auth import studio_authorization_header
from src.video_publishing import restriction_details
class ListVideosModule(IModule):
    """Public wrapper around IModule._list_videos for use in UI pages."""
    pass

    def list_videos(self, channel_id: str, video_type: VideoType, limit: int=50) -> list[Video]:
        """
        Fetch videos from a channel filtered by privacy type.

        Args:
            channel_id: The YouTube channel ID.
            video_type: VideoType.PRIVATE | PUBLIC | UNLISTED.
            limit:      Maximum number of videos to return (default 50, max 500).

        Returns:
            List of Video dataclass instances.
        """
        return self._list_videos(channel_id, video_type, limit)

    pass
    pass

    def list_all_videos(self, channel_id: str, limit: int=50, page_token: str | None=None, *, draft_only: bool=False, scheduled_only: bool=False, public_only: bool=False, exclude_public: bool=False, include_all_origins: bool=False) -> tuple[list[Video], str | None]:
        """
        Fetch all uploaded videos for a channel regardless of privacy type.

        Uses a broader filter that omits any privacyIs constraint, returning
        private, public, and unlisted videos together unless constrained by
        status filters.

        Args:
            channel_id:  The YouTube channel ID.
            limit:       Maximum number of videos per page (default 50, max 500).
            page_token:  Continuation token from a previous call for pagination.
            draft_only:  Ask Studio for draft rows explicitly. Draft uploads are
                         not consistently included in the unfiltered listing.
            scheduled_only: Ask Studio for scheduled rows explicitly.
            public_only: Ask Studio for live public rows explicitly.
            exclude_public: Exclude live public rows server-side while keeping
                            drafts, scheduled, private, and unlisted videos.
            include_all_origins: Include livestream archives as well as uploads.
                                 Existing audio scans keep their current default.

        Returns:
            (videos, next_page_token) — next_page_token is None on the last page.
        """
        check_stopped()
        channel_info = get_channels_info(channel_id)
        if channel_info is None:
            raise ValueError(f"Channel '{channel_id}' not found in database")
        last_request: dict = {}

        def build_request(active_channel, session_token: str):
            cookie_string = active_channel.cookie_string()
            payload = {"filter": {"and": {"operands": [{"channelIdIs": {"value": active_channel.id}},
    {"videoOriginIs": {"value": "VIDEO_ORIGIN_UPLOAD"}},
    {"not": {"operand": {"tvfilmTypeIs": {"value": "VIDEO_TVFILM_TYPE_MOVIE"}}}},
    {"not": {"operand": {"tvfilmTypeIs": {"value": "VIDEO_TVFILM_TYPE_EPISODE"}}}},
    {"not": {"operand": {"tvfilmTypeIs": {"value": "VIDEO_TVFILM_TYPE_EVENT"}}}}]}}, "order": "VIDEO_ORDER_DISPLAY_TIME_DESC", "pageSize": limit, "mask": {"channelId": True, "videoId": True, "lengthSeconds": True, "livestream": {"all": True}, "publicLivestream": {"all": True}, "origin": True, "premiere": {"all": True}, "publicPremiere": {"all": True}, "status": True, "thumbnailDetails": {"all": True}, "title": True,
    "draftStatus": True, "downloadUrl": True, "watchUrl": True, "shareUrl": True, "permissions": {"all": True}, "features": {"all": True},
    "collaboration": {"all": True}, "timeCreatedSeconds": True, "timePublishedSeconds": True,
    "privacy": True, "contentOwnershipModelSettings": {"all": True}, "contentType": True,
    "publicShorts": {"all": True}, "podcastRssMetadata": {"all": True}, "videoLinkageShortsAttribution": {"all": True}, "alteredContentSettings": {"all": True}, "superfansOnly": {"all": True}, "tvfilmMetadata": {"all": True}, "videoCreatorExperiment": {"all": True}, "responseStatus": {"all": True}, "statusDetails": {"all": True}, "description": True, "titleFormattedString": {"all": True}, "descriptionDetails": {"all": True}, "descriptionFormattedString": {"all": True}, "titleDetails": {"all": True},
    "videoDurationMs": True, "publicMetrics": {"all": True}, "audienceRestriction": {"all": True}, "releaseInfo": {"all": True}, "privateMetrics": {"dislikeCount": True}, "monetization": {"all": True}, "selfCertification": {"all": True}, "allRestrictions": {"all": True}, "mfkSettings": {"all": True}, "inlineEditProcessingStatus": True, "videoPrechecks": {"all": True}, "videoStreamUrl": True, "thumbnailEditorState": {"all": True}, "videoResolutions": {"all": True},
    "shorts": {"all": True}, "scheduledPublishingDetails": {"all": True}, "visibility": {"all": True}, "privateShare": {"all": True}, "sponsorsOnly": {"all": True}, "unlistedExpired": True, "videoTrailers": {"all": True}, "remix": {"isSource": True}, "isPaygated": True}, "context": {"client": {"clientName": 62, "clientVersion": "1.20260520.00.00", "hl": "vi", "gl": "VN", "experimentsToken": "", "utcOffsetMinutes": 420, "userInterfaceTheme": "USER_INTERFACE_THEME_DARK", "screenWidthPoints": 1920, "screenHeightPoints": 150, "screenPixelDensity": 1, "screenDensityFloat": 1}, "request": {"returnLogEntry": True, "internalExperimentFlags": [], "eats": self.EATS, "sessionInfo": {"token": session_token}, "consistencyTokenJars": []}, "user": {"onBehalfOfUser": active_channel.delegated_session_id, "delegationContext": {"externalChannelId": active_channel.id, "roleType": {"channelRoleType": active_channel.role}}, "serializedDelegationContext": ""}, "clickTracking": {"visualElement": {"veType": 31_402}}, "clientScreenNonce": self.CLIENT_SCREEN_NONCE}}
            payload["context"] = self._current_studio_context(active_channel, session_token, base_context=payload["context"])
            payload["mask"]["scheduledCreatorVisibility"] = {"all": True}
            operands = payload["filter"]["and"]["operands"]
            if include_all_origins:
                operands[:] = [operand for operand in operands if "videoOriginIs" not in operand]
            if draft_only:
                operands.insert(1, {"isDraft": {}})
            elif scheduled_only:
                operands.insert(1, {"isScheduledToBePublic": {}})
            elif public_only:
                operands.insert(
                    1,
                    {
                        "and": {
                            "operands": [
                                {"privacyIs": {"value": "VIDEO_PRIVACY_PUBLIC"}},
                                {"not": {"operand": {"isDraft": {}}}},
                                {"not": {"operand": {"isScheduledToBePublic": {}}}},
                            ]
                        }
                    },
                )
            elif exclude_public:
                operands.insert(
                    1,
                    {
                        "or": {
                            "operands": [
                                {"isDraft": {}},
                                {"isScheduledToBePublic": {}},
                                {"privacyIs": {"value": "VIDEO_PRIVACY_PRIVATE"}},
                                {"privacyIs": {"value": "VIDEO_PRIVACY_UNLISTED"}},
                            ]
                        }
                    },
                )
            payload["mask"].update({"copyrightSummary": {"all": True}, "claimDetails": {"all": True}})
            headers = {"origin": "https://studio.youtube.com", "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36", "cookie": cookie_string, "content-type": "application/json", "authorization": studio_authorization_header(active_channel.cookies)}
            headers["user-agent"] = payload["context"]["client"].get("userAgent") or headers["user-agent"]
            if page_token:
                payload["pageToken"] = page_token
            url = "https://studio.youtube.com/youtubei/v1/creator/list_creator_videos?alt=json"
            last_request.update(url=url, headers=headers, payload=payload, operands=operands)
            return url, headers, payload

        extra_status_filter = bool(scheduled_only or public_only or exclude_public)
        try:
            response = self._post_studio_with_token_retry(
                channel_info, build_request, post_fn=post_with_stop
            )
            res = _response_json_or_error(response, "channel video scan")
        except YouTubeRequestError as exc:
            if extra_status_filter and exc.status_code == 400 and last_request.get("operands"):
                logger.warning("Retrying channel video scan without extra status filter after HTTP 400")
                last_request["operands"].pop(1)
                response = post_with_stop(
                    last_request["url"],
                    headers=last_request["headers"],
                    json=last_request["payload"],
                )
                res = _response_json_or_error(response, "channel video scan")
            else:
                raise
        next_page_token = res.get("nextPageToken") or None
        videos = []
        for item in res.get("videos", []):
            try:
                prechecks = item.get("videoPrechecks", {})
                monetized = prechecks.get("videoUploadChecksMonetized", {})
                copyright_status = monetized.get("copyrightCheck", {}).get("checkStatus", "")
                if not copyright_status:
                    not_mon = prechecks.get("videoUploadChecksNotMonetized", {})
                    copyright_status = not_mon.get("copyrightCheck", {}).get("checkStatus", "")
                draft_status = item.get("draftStatus", "")
                # Use filtered membership only when the status is absent,
                # preserving explicit false/NONE after a concurrent save.
                if draft_only and (draft_status is None or draft_status == "" or draft_status == {}):
                    draft_status = {"isDraft": True}
                scheduled_publishing_details = item.get("scheduledPublishingDetails", "")
                scheduled_creator_visibility = item.get("scheduledCreatorVisibility", "")
                if scheduled_only and not scheduled_publishing_details and not scheduled_creator_visibility:
                    scheduled_publishing_details = {"isScheduled": True}
                videos.append(
                    Video(
                        id=item.get("videoId", ""),
                        title=item.get("title", ""),
                        description=item.get("description", ""),
                        channel_id=item.get("channelId", ""),
                        duration_ms=item.get("videoDurationMs", 0),
                        thumbnail=item.get("thumbnailDetails", {})
                        .get("thumbnails", [{}])[0]
                        .get("url", ""),
                        privacy=item.get("privacy", ""),
                        video_status=item.get("status", ""),
                        copyright_check_status=copyright_status,
                        draft_status=draft_status,
                        scheduled_publishing_details=scheduled_publishing_details,
                        scheduled_creator_visibility=scheduled_creator_visibility,
                        visibility=item.get("visibility", ""),
                        time_created_seconds=item.get("timeCreatedSeconds", ""),
                        time_published_seconds=item.get("timePublishedSeconds", ""),
                        restriction_details=restriction_details(item),
                        video_stream_url=str(item.get("videoStreamUrl") or ""),
                        view_count=extract_video_view_count(item),
                    )
                )
            except Exception as exc:
                logger.warning(f"Skipping malformed video entry: {exc}")
        return videos, next_page_token

    def get_copyright_statuses(self, channel_id: str, video_ids: set[str]) -> dict[str, str]:
        """
        Return {video_id: copyright_check_status} for the given video IDs.
        Scans pages newest-first and stops once every requested ID is found.

        Args:
            channel_id: The YouTube channel ID.
            video_ids:  Set of video IDs to look up.

        Returns:
            Dict mapping each found video ID to its current copyright check status.
        """
        remaining = set(video_ids)
        result = {}
        page_token = None
        while remaining:
            check_stopped()
            videos, next_token = self.list_all_videos(channel_id, 50, page_token)
            for v in videos:
                if v.id in remaining:
                    result[v.id] = v.copyright_check_status
                    remaining.discard(v.id)
            if not next_token or not remaining:
                break
            page_token = next_token
        return result


list_videos_module = ListVideosModule()
