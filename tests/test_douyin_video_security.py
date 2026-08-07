import importlib.util
import importlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "douyin-video" / "scripts" / "douyin_downloader.py"
SPEC = importlib.util.spec_from_file_location("douyin_downloader_under_test", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeResponse:
    def __init__(self, chunks=(), content_length=None, redirect_to=None):
        self.chunks = chunks
        self.headers = {}
        if content_length is not None:
            self.headers["content-length"] = str(content_length)
        self.is_redirect = redirect_to is not None
        self.is_permanent_redirect = False
        if redirect_to is not None:
            self.headers["location"] = redirect_to
        self.url = "https://cdn.example/video.mp4"
        self.closed = False

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield from self.chunks

    def close(self):
        self.closed = True

    def json(self):
        return {"text": "ok"}

    text = "ok"


class OutboundUrlTests(unittest.TestCase):
    def test_rejects_http_before_dns_or_request(self):
        with mock.patch.object(MODULE.socket, "getaddrinfo") as dns:
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                MODULE._validate_allowed_https_url(
                    "http://v.douyin.com/abc",
                    MODULE.ALLOWED_DOUYIN_HOST_SUFFIXES,
                )
        dns.assert_not_called()

    def test_rejects_non_douyin_host_before_dns_or_request(self):
        with mock.patch.object(MODULE.socket, "getaddrinfo") as dns:
            with self.assertRaisesRegex(ValueError, "未授权"):
                MODULE._validate_allowed_https_url(
                    "https://example.com/video",
                    MODULE.ALLOWED_DOUYIN_HOST_SUFFIXES,
                )
        dns.assert_not_called()

    def test_rejects_loopback_ip(self):
        with self.assertRaisesRegex(ValueError, "非公网地址"):
            MODULE._validate_allowed_https_url(
                "https://127.0.0.1/video",
                ("127.0.0.1",),
            )

    def test_rejects_literal_proxy_fake_ip(self):
        with self.assertRaisesRegex(ValueError, "非公网地址"):
            MODULE._validate_allowed_https_url(
                "https://198.18.28.226/video",
                ("198.18.28.226",),
            )

    def test_allows_proxy_fake_ip_only_for_validated_hostname(self):
        fake_dns = [(MODULE.socket.AF_INET, MODULE.socket.SOCK_STREAM, 6, "", ("198.18.28.226", 443))]
        with mock.patch.object(MODULE.socket, "getaddrinfo", return_value=fake_dns):
            result = MODULE._validate_allowed_https_url(
                "https://v.douyin.com/abc",
                MODULE.ALLOWED_DOUYIN_HOST_SUFFIXES,
            )
        self.assertEqual(result, "https://v.douyin.com/abc")

    def test_redirect_to_private_ip_is_rejected_before_second_request(self):
        response = FakeResponse(redirect_to="https://127.0.0.1/private")
        fake_dns = [(MODULE.socket.AF_INET, MODULE.socket.SOCK_STREAM, 6, "", ("198.18.28.226", 443))]
        with mock.patch.object(MODULE.socket, "getaddrinfo", return_value=fake_dns):
            with mock.patch.object(MODULE.requests, "get", return_value=response) as get:
                with self.assertRaisesRegex(ValueError, "未授权|非公网"):
                    MODULE._safe_get(
                        "https://v.douyin.com/abc",
                        allowed_suffixes=MODULE.ALLOWED_DOUYIN_HOST_SUFFIXES,
                    )
        self.assertEqual(get.call_count, 1)
        self.assertTrue(response.closed)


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

    def test_declared_oversize_removes_stale_partial(self):
        response = FakeResponse(content_length=5000)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            partial = output / "1234567890123456789.mp4.part"
            partial.write_bytes(b"stale")
            with mock.patch.object(MODULE, "_safe_get", return_value=response):
                with self.assertRaisesRegex(ValueError, "超过上限"):
                    MODULE.DouyinProcessor().download_video(
                        self.VIDEO_INFO,
                        output,
                        show_progress=False,
                        max_download_bytes=4096,
                    )
            self.assertFalse(partial.exists())
            self.assertTrue(response.closed)

    def test_keyboard_interrupt_removes_partial(self):
        class InterruptedResponse(FakeResponse):
            def iter_content(self, chunk_size):
                yield b"partial"
                raise KeyboardInterrupt()

        response = InterruptedResponse()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with mock.patch.object(MODULE, "_safe_get", return_value=response):
                with self.assertRaises(KeyboardInterrupt):
                    MODULE.DouyinProcessor().download_video(
                        self.VIDEO_INFO,
                        output,
                        show_progress=False,
                    )
            self.assertFalse((output / "1234567890123456789.mp4.part").exists())
            self.assertFalse((output / "1234567890123456789.mp4").exists())


class UntrustedContentTests(unittest.TestCase):
    def test_terminal_controls_are_removed(self):
        self.assertEqual(MODULE._sanitize_terminal_text("safe\x1b[31mred\r\x00"), "safered")

    def test_remote_title_is_single_line(self):
        self.assertEqual(MODULE._sanitize_title(" title\nERROR: fake\rnext "), "title ERROR: fakenext")

    def test_terminal_data_lines_are_prefixed(self):
        self.assertEqual(MODULE._terminal_data_block("first\nERROR: fake"), "| first\n| ERROR: fake")

    def test_markdown_fence_cannot_be_broken_by_transcript(self):
        rendered = MODULE._markdown_code_block("before ``` after")
        self.assertTrue(rendered.startswith("````\n"))
        self.assertTrue(rendered.endswith("\n````"))

    def test_transcription_redirect_is_rejected_and_response_closed(self):
        response = FakeResponse(redirect_to="https://evil.example/upload")
        with tempfile.NamedTemporaryFile(suffix=".mp3") as audio:
            processor = MODULE.DouyinProcessor(api_key="secret")
            with mock.patch.object(MODULE, "_validate_allowed_https_url"):
                with mock.patch.object(MODULE.requests, "post", return_value=response) as post:
                    with self.assertRaisesRegex(Exception, "不允许重定向"):
                        processor.transcribe_single_audio(Path(audio.name))
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(post.call_args.kwargs["timeout"], MODULE.TRANSCRIPTION_TIMEOUT)
        self.assertTrue(response.closed)


class InstalledImportTests(unittest.TestCase):
    def test_skill_root_python_import_path(self):
        skill_root = str(SCRIPT.parents[1])
        sys.path.insert(0, skill_root)
        try:
            imported = importlib.import_module("scripts.douyin_downloader")
        finally:
            sys.path.remove(skill_root)
            sys.modules.pop("scripts.douyin_downloader", None)
            sys.modules.pop("scripts", None)
        self.assertTrue(callable(imported.get_video_info))

    def test_explicit_custom_transcription_host_is_preserved(self):
        response = FakeResponse()
        fake_dns = [(MODULE.socket.AF_INET, MODULE.socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with tempfile.NamedTemporaryFile(suffix=".mp3") as audio:
            processor = MODULE.DouyinProcessor(
                api_key="secret",
                api_base_url="https://transcribe.example.test/v1/audio",
            )
            with mock.patch.object(MODULE.socket, "getaddrinfo", return_value=fake_dns):
                with mock.patch.object(MODULE.requests, "post", return_value=response) as post:
                    result = processor.transcribe_single_audio(Path(audio.name))
        self.assertEqual(result, "ok")
        self.assertEqual(post.call_args.args[0], "https://transcribe.example.test/v1/audio")
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertTrue(response.closed)


if __name__ == "__main__":
    unittest.main()
