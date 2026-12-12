import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from scripts.check_video_links import (
    VideoLink,
    check_link,
    extract_sheet_video_hyperlinks,
    is_youtube,
    load_video_links,
    parse_sheet_video_links,
)


class VideoLinkTests(unittest.TestCase):
    def test_youtube_detection_includes_short_and_mobile_hosts(self):
        self.assertTrue(is_youtube("Other", "https://youtu.be/abc"))
        self.assertTrue(is_youtube("Other", "https://m.youtube.com/watch?v=abc"))
        self.assertFalse(is_youtube("Vimeo", "https://vimeo.com/123"))

    def test_load_video_links_filters_to_youtube(self):
        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            (data_dir / "song.json").write_text(
                json.dumps(
                    {
                        "title": "Song",
                        "videoLinks": {
                            "YouTube": "https://youtu.be/abc",
                            "Vimeo": "https://vimeo.com/123",
                        },
                    }
                ),
                encoding="utf-8",
            )

            youtube_links = load_video_links(data_dir, "youtube")
            all_links = load_video_links(data_dir, "all")

        self.assertEqual(
            [(link.platform, link.url) for link in youtube_links],
            [("YouTube", "https://youtu.be/abc")],
        )
        self.assertEqual(len(all_links), 2)

    def test_sheet_source_includes_in_progress_rows_and_uses_chip_urls(self):
        records = [
            {"Song Name": "In progress", "Status": "In Progress", "Youtube": "YouTube"},
            {"Song Name": "Completed", "Status": "Completed", "Youtube": "https://youtu.be/done"},
        ]
        hyperlinks = {2: {"Youtube": "https://youtu.be/wip"}}

        links = parse_sheet_video_links(records, hyperlinks, "youtube")

        self.assertEqual(
            [(link.song, link.url) for link in links],
            [
                ("In progress", "https://youtu.be/wip"),
                ("Completed", "https://youtu.be/done"),
            ],
        )

    @patch("requests.get")
    def test_extract_sheet_video_hyperlinks_reads_rich_links_and_hyperlinks(
        self, mocked_get
    ):
        worksheet = Mock()
        worksheet.title = "Song's Status"
        worksheet.spreadsheet.id = "sheet-id"
        worksheet.spreadsheet.client.auth.token = "access-token"
        worksheet.spreadsheet.client.auth.expired = False
        mocked_get.return_value.json.return_value = {
            "sheets": [
                {
                    "data": [
                        {
                            "rowData": [
                                {
                                    "values": [
                                        {"formattedValue": "Song Name"},
                                        {"formattedValue": "Youtube"},
                                    ]
                                },
                                {
                                    "values": [
                                        {"formattedValue": "In progress"},
                                        {
                                            "chipRuns": [
                                                {
                                                    "chip": {
                                                        "richLinkProperties": {
                                                            "uri": "https://youtu.be/wip"
                                                        }
                                                    }
                                                }
                                            ]
                                        },
                                    ]
                                },
                                {
                                    "values": [
                                        {"formattedValue": "Completed"},
                                        {"hyperlink": "https://youtu.be/done"},
                                    ]
                                },
                            ]
                        }
                    ]
                }
            ]
        }

        hyperlinks = extract_sheet_video_hyperlinks(worksheet)

        self.assertEqual(
            hyperlinks,
            {
                2: {"Youtube": "https://youtu.be/wip"},
                3: {"Youtube": "https://youtu.be/done"},
            },
        )
        self.assertEqual(
            mocked_get.call_args.kwargs["params"]["ranges"],
            "'Song''s Status'!A:Z",
        )

    @patch("scripts.check_video_links.urlopen")
    def test_check_link_reports_success(self, mocked_urlopen):
        response = mocked_urlopen.return_value.__enter__.return_value
        response.status = 206
        response.reason = "Partial Content"
        link = VideoLink("Song", "Vimeo", "https://vimeo.com/abc")

        result = check_link(link, timeout=1)

        self.assertEqual(result.status, "206")
        self.assertTrue(result.ok)

    @patch("scripts.check_video_links.urlopen")
    def test_check_link_reports_http_error(self, mocked_urlopen):
        mocked_urlopen.side_effect = HTTPError(
            "https://vimeo.com/missing", 404, "Not Found", {}, None
        )
        link = VideoLink("Song", "Vimeo", "https://vimeo.com/missing")

        result = check_link(link, timeout=1)

        self.assertEqual(result.status, "404")
        self.assertFalse(result.ok)

    @patch("scripts.check_video_links.urlopen")
    def test_check_link_rejects_non_http_urls(self, mocked_urlopen):
        link = VideoLink("Song", "Vimeo", "javascript:alert(1)")

        result = check_link(link, timeout=1)

        mocked_urlopen.assert_not_called()
        self.assertEqual(result.status, "INVALID")
        self.assertFalse(result.ok)

    @patch("scripts.check_video_links.urlopen")
    def test_check_link_reports_malformed_urls_instead_of_raising(self, mocked_urlopen):
        link = VideoLink("Song", "Vimeo", "https://[invalid")

        result = check_link(link, timeout=1)

        mocked_urlopen.assert_not_called()
        self.assertEqual(result.status, "INVALID")
        self.assertFalse(result.ok)

    @patch("yt_dlp.YoutubeDL")
    def test_youtube_success_reports_video_metadata_and_disables_geo_bypass(
        self, mocked_youtube_dl
    ):
        ydl = mocked_youtube_dl.return_value.__enter__.return_value
        ydl.extract_info.return_value = {
            "availability": "public",
            "title": "Public video",
        }
        link = VideoLink("Song", "YouTube", "https://youtu.be/abc")

        result = check_link(link, timeout=5)

        options = mocked_youtube_dl.call_args.args[0]
        self.assertFalse(options["geo_bypass"])
        self.assertTrue(options["noplaylist"])
        ydl.extract_info.assert_called_once_with(link.url, download=False)
        self.assertEqual(result.status, "AVAILABLE")
        self.assertTrue(result.ok)

    @patch("yt_dlp.YoutubeDL")
    def test_youtube_availability_restrictions_fail(self, mocked_youtube_dl):
        ydl = mocked_youtube_dl.return_value.__enter__.return_value
        ydl.extract_info.return_value = {"availability": "private"}
        link = VideoLink("Song", "YouTube", "https://youtu.be/abc")

        result = check_link(link, timeout=5)

        self.assertEqual(result.status, "PRIVATE")
        self.assertFalse(result.ok)

    @patch("yt_dlp.YoutubeDL")
    def test_youtube_region_error_is_reported(self, mocked_youtube_dl):
        from yt_dlp.utils import DownloadError

        ydl = mocked_youtube_dl.return_value.__enter__.return_value
        ydl.extract_info.side_effect = DownloadError(
            "This video is not available in your country"
        )
        link = VideoLink("Song", "YouTube", "https://youtu.be/abc")

        result = check_link(link, timeout=5)

        self.assertEqual(result.status, "REGION_BLOCKED")
        self.assertFalse(result.ok)

    @patch("yt_dlp.YoutubeDL")
    def test_youtube_copyright_error_is_reported(self, mocked_youtube_dl):
        from yt_dlp.utils import DownloadError

        ydl = mocked_youtube_dl.return_value.__enter__.return_value
        ydl.extract_info.side_effect = DownloadError(
            "This video is unavailable due to a copyright claim"
        )
        link = VideoLink("Song", "YouTube", "https://youtu.be/abc")

        result = check_link(link, timeout=5)

        self.assertEqual(result.status, "COPYRIGHT_REMOVED")
        self.assertFalse(result.ok)


if __name__ == "__main__":
    unittest.main()
