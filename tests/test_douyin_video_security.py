import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "douyin-video" / "scripts" / "douyin_downloader.py"
SPEC = importlib.util.spec_from_file_location("douyin_downloader_under_test", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeResponse:
    def __init__(self, chunks=(), content_length=None):
        self.chunks = chunks
        self.headers = {}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)
        self.is_redirect = False
        self.is_permanent_redirect = False
        self.url = "https://cdn.example/video.mp4"
        self.closed = False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield from self.chunks

    def close(self):
        self.closed = True


class OutboundUrlTests(unittest.TestCase):
    def test_rejects_http_before_dns_or_request(self):
        with mock.patch.object(MODULE.socket, "getaddrinfo") as dns:
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                MODULE._validate_public_https_url("http://v.douyin.com/abc")
        dns.assert_not_called()

    def test_rejects_non_douyin_host_before_dns_or_request(self):
        with mock.patch.object(MODULE.socket, "getaddrinfo") as dns:
            with self.assertRaisesRegex(ValueError, "仅支持抖音官方"):
                MODULE._validate_public_https_url(
                    "https://example.com/video",
                    MODULE.ALLOWED_DOUYIN_HOST_SUFFIXES,
                )
        dns.assert_not_called()

    def test_rejects_loopback_ip(self):
        with self.assertRaisesRegex(ValueError, "非公网地址"):
            MODULE._validate_public_https_url("https://127.0.0.1/video")

    def test_rejects_literal_proxy_fake_ip(self):
        with self.assertRaisesRegex(ValueError, "非公网地址"):
            MODULE._validate_public_https_url("https://198.18.28.226/video")

    def test_allows_proxy_fake_ip_only_for_validated_hostname(self):
        fake_dns = [(MODULE.socket.AF_INET, MODULE.socket.SOCK_STREAM, 6, "", ("198.18.28.226", 443))]
        with mock.patch.object(MODULE.socket, "getaddrinfo", return_value=fake_dns):
            result = MODULE._validate_public_https_url(
                "https://v.douyin.com/abc",
                MODULE.ALLOWED_DOUYIN_HOST_SUFFIXES,
            )
        self.assertEqual(result, "https://v.douyin.com/abc")


class DownloadLimitTests(unittest.TestCase):
    VIDEO_INFO = {
        "video_id": "1234567890123456789",
        "title": "test",
        "url": "https://cdn.example/video.mp4",
    }

    def test_stream_limit_removes_partial_and_final_files(self):
        response = FakeResponse(chunks=[b"A" * 1024 * 1024] * 3)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with mock.patch.object(MODULE, "_safe_get", return_value=response):
                with self.assertRaisesRegex(ValueError, "超过上限"):
                    MODULE.DouyinProcessor().download_video(
                        self.VIDEO_INFO,
                        output,
                        show_progress=False,
                        max_download_bytes=2 * 1024 * 1024,
                    )
            self.assertFalse((output / "1234567890123456789.mp4").exists())
            self.assertFalse((output / "1234567890123456789.mp4.part").exists())
            self.assertTrue(response.closed)

    def test_success_atomically_creates_final_file(self):
        response = FakeResponse(chunks=[b"A" * 1024, b"B" * 1024], content_length=2048)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with mock.patch.object(MODULE, "_safe_get", return_value=response):
                result = MODULE.DouyinProcessor().download_video(
                    self.VIDEO_INFO,
                    output,
                    show_progress=False,
                    max_download_bytes=4096,
                )
            self.assertEqual(result.stat().st_size, 2048)
            self.assertFalse((output / "1234567890123456789.mp4.part").exists())
            self.assertTrue(response.closed)


if __name__ == "__main__":
    unittest.main()
