from __future__ import annotations

import unittest

from src import paths, runtime_instance, updater
from src.video_publishing import reference_search_query, reference_video_id


class TvAllInOneIsolationTests(unittest.TestCase):
    def test_runtime_isolation(self):
        self.assertEqual(paths.APP_NAMESPACE_ID, "A1101E01-9D4C-4B6E-8F2A-3C7E5D1A9B04")
        self.assertEqual(paths.APP_DATA_NAMESPACE, "TVAllInOne-A1101E01")
        self.assertEqual(runtime_instance.APP_PORT_START, 18121)
        self.assertEqual(runtime_instance.APP_PORT_END, 18140)
        self.assertIn("TVAllInOne-Isolated-", runtime_instance._MUTEX_NAME)
        self.assertTrue(runtime_instance.RUNTIME_HEALTH_PATH.startswith("/__tvallinone_"))
        self.assertEqual(updater.REPO_NAME, "TV-AllInOne")
        self.assertEqual(updater.UPDATE_BRANCH, "main")
        self.assertEqual(updater.DEFAULT_INSTALLER_NAME, "TVAllInOne_Setup.exe")

    def test_audio_extension_youtube_id_detection(self):
        self.assertEqual(reference_video_id("Song Title [dQw4w9WgXcQ].mp3"), "dQw4w9WgXcQ")
        self.assertEqual(reference_video_id("Song Title [dQw4w9WgXcQ].wav"), "dQw4w9WgXcQ")
        self.assertEqual(reference_video_id("Song Title [dQw4w9WgXcQ].mp4"), "dQw4w9WgXcQ")
        self.assertEqual(reference_search_query("Best Chill Mix [dQw4w9WgXcQ].mp3"), "Best Chill Mix")
        self.assertEqual(reference_search_query("Plain Song Name.mp3"), "Plain Song Name")

    def test_app_route_registration(self):
        import app as _app  # noqa: F401
        import web.views  # noqa: F401
        from src.route_manager import router

        for expected in ("/all-in-one", "/studio", "/audio/flow", "/reup/delete-back-flow", "/videos/publishing"):
            self.assertIn(expected, router.routes)


if __name__ == "__main__":
    unittest.main()
