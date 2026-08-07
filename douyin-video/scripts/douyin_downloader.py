#!/usr/bin/env python3
"""
抖音无水印视频下载和文案提取工具

功能:
1. 从抖音分享链接获取无水印视频下载链接
2. 下载视频并提取音频
3. 使用硅基流动 API 从音频中提取文本
4. 自动保存文案到文件 (一个视频一个文件夹)

环境变量:
- API_KEY: 硅基流动 API 密钥 (用于文案提取功能)

使用示例:
  # 获取下载链接 (无需 API 密钥)
  python3 scripts/douyin_downloader.py --link "抖音分享链接" --action info

  # 下载视频
  python3 scripts/douyin_downloader.py --link "抖音分享链接" --action download --output ./videos

  # 提取文案并保存到文件 (需要 API_KEY 环境变量)
  python3 scripts/douyin_downloader.py --link "抖音分享链接" --action extract --output ./output
"""

import os
import re
import sys
import json
import argparse
import tempfile
import shutil
import socket
import ipaddress
from pathlib import Path
from typing import Optional
from datetime import datetime
from urllib.parse import urljoin, urlparse


def check_dependencies():
    """检查必要的依赖是否已安装"""
    missing = []
    try:
        import requests
    except ImportError:
        missing.append("requests")
    try:
        import ffmpeg
    except ImportError:
        missing.append("ffmpeg-python")

    if missing:
        print(f"缺少依赖: {', '.join(missing)}")
        print(f"请运行: pip install {' '.join(missing)}")
        sys.exit(1)


check_dependencies()

import requests
import ffmpeg

# 请求头，模拟移动端访问
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) EdgiOS/121.0.2277.107 Version/17.0 Mobile/15E148 Safari/604.1'
}

# 硅基流动 API 配置
DEFAULT_API_BASE_URL = "https://api.siliconflow.cn/v1/audio/transcriptions"
DEFAULT_MODEL = "FunAudioLLM/SenseVoiceSmall"
REQUEST_TIMEOUT = (10, 60)
TRANSCRIPTION_TIMEOUT = (10, 300)
MAX_REDIRECTS = 5
DEFAULT_MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024
ALLOWED_DOUYIN_HOST_SUFFIXES = ("douyin.com", "iesdouyin.com")
ALLOWED_MEDIA_HOST_SUFFIXES = (
    "snssdk.com",
    "douyinvod.com",
    "byteimg.com",
    "bytecdn.cn",
    "zjcdn.com",
    "douyin.com",
    "iesdouyin.com",
    "douyinpic.com",
    "bytedance.com",
)
ALLOWED_TRANSCRIPTION_HOST_SUFFIXES = ("api.siliconflow.cn",)
PROXY_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


def _validate_allowed_https_url(url: str, allowed_suffixes: tuple[str, ...],
                                *, resolve_host: bool = True) -> str:
    """Require HTTPS and a hostname controlled by an expected provider."""
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("仅允许有效的 HTTPS 链接")
    if parsed.username or parsed.password:
        raise ValueError("链接中不允许包含用户名或密码")

    host = parsed.hostname.rstrip(".").lower()
    if not _host_matches(host, allowed_suffixes):
        raise ValueError(f"拒绝未授权的网络域名: {host}")
    if not resolve_host:
        return url

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not literal_ip.is_global:
        raise ValueError(f"拒绝访问非公网地址: {literal_ip}")

    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise ValueError(f"无法解析链接域名: {host}") from exc

    if not addresses:
        raise ValueError(f"无法解析链接域名: {host}")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if ip.is_global:
            continue
        # Network proxy tools commonly map public hostnames into RFC 2544's
        # benchmarking range. Permit that DNS-only representation, while
        # still rejecting the same range when supplied as a literal IP.
        if literal_ip is None and ip in PROXY_FAKE_IP_NETWORK:
            continue
        raise ValueError(f"拒绝访问非公网地址: {address}")
    return url


def _safe_get(url: str, *, allowed_suffixes: tuple[str, ...], stream: bool = False):
    """GET an HTTPS public URL while validating every redirect target."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _validate_allowed_https_url(current, allowed_suffixes)
        response = requests.get(
            current,
            headers=HEADERS,
            stream=stream,
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("location")
            response.close()
            if not location:
                raise ValueError("重定向响应缺少 Location")
            current = urljoin(current, location)
            continue
        return response
    raise ValueError(f"重定向次数超过上限 {MAX_REDIRECTS}")


def _sanitize_terminal_text(value: str) -> str:
    """Remove terminal control sequences while preserving ordinary text."""
    return CONTROL_CHAR_RE.sub("", ANSI_ESCAPE_RE.sub("", str(value))).replace("\r", "")


def _sanitize_title(value: str) -> str:
    """Convert untrusted remote titles to a single printable line."""
    return re.sub(r"\s+", " ", _sanitize_terminal_text(value)).strip()


def _terminal_data_block(value: str) -> str:
    """Prefix every untrusted line so it cannot imitate program output."""
    lines = _sanitize_terminal_text(value).splitlines() or [""]
    return "\n".join(f"| {line}" for line in lines)


def _markdown_code_block(value: str) -> str:
    """Render untrusted text as inert Markdown code with a safe fence length."""
    text = _sanitize_terminal_text(value)
    longest = max((len(match) for match in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def _markdown_heading(value: str) -> str:
    text = _sanitize_terminal_text(value).replace("\r", " ").replace("\n", " ")
    return re.sub(r"([\\`*_{}\[\]()<>#+.!|-])", r"\\\1", text)


class DouyinProcessor:
    """抖音视频处理器"""

    def __init__(self, api_key: str = "", api_base_url: Optional[str] = None, model: Optional[str] = None):
        self.api_key = api_key
        self.api_base_url = api_base_url or DEFAULT_API_BASE_URL
        api_host = urlparse(self.api_base_url).hostname
        if not api_host:
            raise ValueError("语音识别 API 地址无效")
        # A custom endpoint is an explicit Python-API trust decision by the
        # caller. Pin validation to that exact configured host and continue to
        # reject redirects, private IPs, and non-HTTPS destinations.
        self.allowed_transcription_hosts = (
            (api_host.rstrip(".").lower(),)
            if api_base_url
            else ALLOWED_TRANSCRIPTION_HOST_SUFFIXES
        )
        self.model = model or DEFAULT_MODEL
        self.temp_dir = Path(tempfile.mkdtemp())

    def __del__(self):
        """清理临时目录"""
        if hasattr(self, 'temp_dir') and self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def parse_share_url(self, share_text: str) -> dict:
        """从分享文本中提取无水印视频链接"""
        # 提取分享链接
        urls = re.findall(r'http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\(\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+', share_text)
        if not urls:
            raise ValueError("未找到有效的分享链接")

        share_url = urls[0].rstrip(".,;!?，。；！？")
        share_response = _safe_get(share_url, allowed_suffixes=ALLOWED_DOUYIN_HOST_SUFFIXES)
        try:
            final_path = urlparse(share_response.url).path.rstrip("/")
            video_id = final_path.split("/")[-1]
        finally:
            share_response.close()
        if not re.fullmatch(r"\d{8,30}", video_id):
            raise ValueError("无法从抖音分享链接解析有效的视频 ID")
        share_url = f'https://www.iesdouyin.com/share/video/{video_id}'

        # 获取视频页面内容
        response = _safe_get(share_url, allowed_suffixes=ALLOWED_DOUYIN_HOST_SUFFIXES)
        try:
            response.raise_for_status()
            response_text = response.text
        finally:
            response.close()

        pattern = re.compile(
            pattern=r"window\._ROUTER_DATA\s*=\s*(.*?)</script>",
            flags=re.DOTALL,
        )
        find_res = pattern.search(response_text)

        if not find_res or not find_res.group(1):
            raise ValueError("从HTML中解析视频信息失败")

        # 解析JSON数据
        json_data = json.loads(find_res.group(1).strip())
        VIDEO_ID_PAGE_KEY = "video_(id)/page"
        NOTE_ID_PAGE_KEY = "note_(id)/page"

        if VIDEO_ID_PAGE_KEY in json_data["loaderData"]:
            original_video_info = json_data["loaderData"][VIDEO_ID_PAGE_KEY]["videoInfoRes"]
        elif NOTE_ID_PAGE_KEY in json_data["loaderData"]:
            original_video_info = json_data["loaderData"][NOTE_ID_PAGE_KEY]["videoInfoRes"]
        else:
            raise Exception("无法从JSON中解析视频或图集信息")

        data = original_video_info["item_list"][0]

        # 获取视频信息
        video_url = data["video"]["play_addr"]["url_list"][0].replace("playwm", "play")
        _validate_allowed_https_url(
            video_url,
            ALLOWED_MEDIA_HOST_SUFFIXES,
            resolve_host=False,
        )
        desc = _sanitize_title(data.get("desc", "")) or f"douyin_{video_id}"

        return {
            "url": video_url,
            "title": desc,
            "video_id": video_id
        }

    def download_video(self, video_info: dict, output_dir: Optional[Path] = None,
                       show_progress: bool = True,
                       max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES) -> Path:
        """下载视频"""
        if output_dir is None:
            output_dir = self.temp_dir
        else:
            output_dir = Path(output_dir)
            output_dir.mkdir(parents=True, exist_ok=True)

        video_id = str(video_info['video_id'])
        if not re.fullmatch(r"\d{8,30}", video_id):
            raise ValueError("视频 ID 格式无效")
        filename = f"{video_id}.mp4"
        filepath = output_dir / filename
        partial_path = filepath.with_suffix(".mp4.part")
        partial_path.unlink(missing_ok=True)

        if show_progress:
            print(f"正在下载视频: {_sanitize_title(video_info['title'])}")

        if max_download_bytes <= 0:
            raise ValueError("下载大小上限必须大于 0")
        response = None
        try:
            response = _safe_get(
                video_info['url'],
                stream=True,
                allowed_suffixes=ALLOWED_MEDIA_HOST_SUFFIXES,
            )
            response.raise_for_status()
            total_size = int(response.headers.get('content-length', 0))
            if total_size > max_download_bytes:
                raise ValueError(
                    f"视频大小 {total_size / 1024 / 1024:.1f}MB 超过上限 "
                    f"{max_download_bytes / 1024 / 1024:.1f}MB"
                )

            downloaded = 0
            try:
                with open(partial_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > max_download_bytes:
                            raise ValueError(
                                f"下载内容超过上限 {max_download_bytes / 1024 / 1024:.1f}MB"
                            )
                        f.write(chunk)
                        if show_progress and total_size > 0:
                            progress = downloaded / total_size * 100
                            print(f"\r下载进度: {progress:.1f}%", end="", flush=True)
                partial_path.replace(filepath)
            except BaseException:
                partial_path.unlink(missing_ok=True)
                raise
        finally:
            if response is not None:
                response.close()

        if show_progress:
            print(f"\n视频下载完成: {filepath}")
        return filepath

    def extract_audio(self, video_path: Path, show_progress: bool = True) -> Path:
        """从视频文件中提取音频"""
        audio_path = video_path.with_suffix('.mp3')

        if show_progress:
            print("正在提取音频...")
        try:
            (
                ffmpeg
                .input(str(video_path))
                .output(str(audio_path), acodec='libmp3lame', q=0)
                .run(capture_stdout=True, capture_stderr=True, overwrite_output=True)
            )
            if show_progress:
                print(f"音频提取完成: {audio_path}")
            return audio_path
        except Exception as e:
            raise Exception(f"提取音频时出错: {str(e)}")

    def get_audio_info(self, audio_path: Path) -> dict:
        """获取音频文件信息（时长和大小）"""
        try:
            probe = ffmpeg.probe(str(audio_path))
            duration = float(probe['format'].get('duration', 0))
            size = audio_path.stat().st_size
            return {'duration': duration, 'size': size}
        except Exception:
            return {'duration': 0, 'size': audio_path.stat().st_size}

    def split_audio(self, audio_path: Path, segment_duration: int = 600, show_progress: bool = True) -> list:
        """
        将音频分割成多个片段

        参数:
            audio_path: 音频文件路径
            segment_duration: 每段时长（秒），默认 10 分钟
            show_progress: 是否显示进度

        返回:
            分割后的音频文件路径列表
        """
        audio_info = self.get_audio_info(audio_path)
        duration = audio_info['duration']

        if duration <= segment_duration:
            return [audio_path]

        segments = []
        segment_index = 0
        current_time = 0

        if show_progress:
            total_segments = int(duration / segment_duration) + 1
            print(f"音频时长 {duration:.0f} 秒，将分割为 {total_segments} 段...")

        while current_time < duration:
            segment_path = self.temp_dir / f"segment_{segment_index}.mp3"

            try:
                (
                    ffmpeg
                    .input(str(audio_path), ss=current_time, t=segment_duration)
                    .output(str(segment_path), acodec='libmp3lame', q=0)
                    .run(capture_stdout=True, capture_stderr=True, overwrite_output=True)
                )
                segments.append(segment_path)

                if show_progress:
                    print(f"  分割片段 {segment_index + 1}: {current_time:.0f}s - {min(current_time + segment_duration, duration):.0f}s")

            except Exception as e:
                raise Exception(f"分割音频片段 {segment_index} 时出错: {str(e)}")

            current_time += segment_duration
            segment_index += 1

        return segments

    def transcribe_single_audio(self, audio_path: Path) -> str:
        """转录单个音频文件"""
        files = {
            'file': (audio_path.name, open(audio_path, 'rb'), 'audio/mpeg'),
            'model': (None, self.model)
        }

        headers = {
            "Authorization": f"Bearer {self.api_key}"
        }

        try:
            _validate_allowed_https_url(
                self.api_base_url,
                self.allowed_transcription_hosts,
            )
            response = requests.post(
                self.api_base_url,
                files=files,
                headers=headers,
                timeout=TRANSCRIPTION_TIMEOUT,
                allow_redirects=False,
            )
            try:
                if response.is_redirect or response.is_permanent_redirect:
                    raise ValueError("语音识别服务不允许重定向")
                response.raise_for_status()

                result = response.json()
                if 'text' in result:
                    return _sanitize_terminal_text(result['text'])
                return _sanitize_terminal_text(response.text)
            finally:
                response.close()

        except Exception as e:
            raise Exception(f"提取文字时出错: {str(e)}")
        finally:
            files['file'][1].close()

    def extract_text_from_audio(self, audio_path: Path, show_progress: bool = True) -> str:
        """从音频文件中提取文字（支持大文件自动分段）"""
        if not self.api_key:
            raise ValueError("未设置 API 密钥，请设置环境变量 API_KEY")

        # 检查文件大小和时长
        audio_info = self.get_audio_info(audio_path)
        max_duration = 3600  # 1 小时
        max_size = 50 * 1024 * 1024  # 50MB

        # 判断是否需要分段
        need_split = audio_info['duration'] > max_duration or audio_info['size'] > max_size

        if not need_split:
            # 文件在限制范围内，直接处理
            if show_progress:
                print("正在识别语音...")
            return self.transcribe_single_audio(audio_path)

        # 需要分段处理
        if show_progress:
            print(f"音频文件较大（时长: {audio_info['duration']:.0f}秒, 大小: {audio_info['size'] / 1024 / 1024:.1f}MB）")
            print("将自动分段处理...")

        # 分割音频
        segments = self.split_audio(audio_path, segment_duration=540, show_progress=show_progress)  # 9分钟一段，留余量

        # 逐段转录
        all_texts = []
        for i, segment_path in enumerate(segments):
            if show_progress:
                print(f"正在识别第 {i + 1}/{len(segments)} 段...")

            text = self.transcribe_single_audio(segment_path)
            all_texts.append(text)

            # 清理分段文件
            if segment_path != audio_path:
                self.cleanup_files(segment_path)

        # 合并文本
        merged_text = ''.join(all_texts)

        if show_progress:
            print(f"语音识别完成，共处理 {len(segments)} 个片段")

        return merged_text

    def cleanup_files(self, *file_paths: Path):
        """清理指定的文件"""
        for file_path in file_paths:
            if file_path.exists():
                file_path.unlink()


def get_video_info(share_link: str) -> dict:
    """获取视频信息和下载链接"""
    processor = DouyinProcessor()
    return processor.parse_share_url(share_link)


def download_video(share_link: str, output_dir: str = ".",
                   max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES) -> Path:
    """下载视频到指定目录"""
    processor = DouyinProcessor()
    video_info = processor.parse_share_url(share_link)
    return processor.download_video(
        video_info,
        Path(output_dir),
        max_download_bytes=max_download_bytes,
    )


def extract_text(share_link: str, api_key: Optional[str] = None, output_dir: Optional[str] = None,
                 save_video: bool = False, show_progress: bool = True,
                 max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES) -> dict:
    """
    从视频中提取文案并保存到文件

    返回:
        dict: 包含 video_info, text, output_path 的字典
    """
    api_key = api_key or os.getenv('API_KEY') or os.getenv('DOUYIN_API_KEY')
    if not api_key:
        raise ValueError("未设置环境变量 API_KEY，请先获取硅基流动 API 密钥")

    processor = DouyinProcessor(api_key)

    if show_progress:
        print("正在解析抖音分享链接...")
    video_info = processor.parse_share_url(share_link)

    if show_progress:
        print("正在下载视频...")
    video_path = processor.download_video(
        video_info,
        show_progress=show_progress,
        max_download_bytes=max_download_bytes,
    )

    if show_progress:
        print("正在提取音频...")
    audio_path = processor.extract_audio(video_path, show_progress=show_progress)

    if show_progress:
        print("正在从音频中提取文本...")
    text_content = processor.extract_text_from_audio(audio_path, show_progress=show_progress)

    result = {
        "video_info": video_info,
        "text": text_content,
        "output_path": None
    }

    # 保存到文件
    if output_dir:
        output_base = Path(output_dir)
        video_folder = output_base / video_info['video_id']
        video_folder.mkdir(parents=True, exist_ok=True)

        # 保存文案为 Markdown 格式
        transcript_path = video_folder / "transcript.md"
        with open(transcript_path, 'w', encoding='utf-8') as f:
            f.write(f"# {_markdown_heading(video_info['title'])}\n\n")
            f.write(f"| 属性 | 值 |\n")
            f.write(f"|------|----|\n")
            f.write(f"| 视频ID | `{video_info['video_id']}` |\n")
            f.write(f"| 提取时间 | {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} |\n")
            f.write(f"| 下载链接 | [点击下载]({video_info['url']}) |\n\n")
            f.write(f"---\n\n")
            f.write(f"## 文案内容\n\n")
            f.write(_markdown_code_block(text_content))

        result["output_path"] = str(video_folder)

        if show_progress:
            print(f"文案已保存到: {transcript_path}")

        # 保存视频 (可选)
        if save_video:
            saved_video_path = video_folder / f"{video_info['video_id']}.mp4"
            shutil.copy2(video_path, saved_video_path)
            if show_progress:
                print(f"视频已保存到: {saved_video_path}")

    # 清理临时文件
    if show_progress:
        print("正在清理临时文件...")
    processor.cleanup_files(video_path, audio_path)

    return result


def main():
    parser = argparse.ArgumentParser(
        description="抖音无水印视频下载和文案提取工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  # 获取视频信息和下载链接
  python3 scripts/douyin_downloader.py --link "抖音分享链接" --action info

  # 下载视频
  python3 scripts/douyin_downloader.py --link "抖音分享链接" --action download --output ./videos

  # 提取文案并保存到文件 (需要设置 API_KEY 环境变量)
  python3 scripts/douyin_downloader.py --link "抖音分享链接" --action extract --output ./output

  # 提取文案并同时保存视频
  python3 scripts/douyin_downloader.py --link "抖音分享链接" --action extract --output ./output --save-video
        """
    )

    parser.add_argument("--link", "-l", required=True, help="抖音分享链接或包含链接的文本")
    parser.add_argument("--action", "-a", choices=["info", "download", "extract"],
                        default="info", help="操作类型: info(获取信息), download(下载视频), extract(提取文案)")
    parser.add_argument("--output", "-o", default="./output", help="输出目录 (默认 ./output)")
    parser.add_argument("--api-key", "-k", help="硅基流动 API 密钥 (也可通过 API_KEY 环境变量设置)")
    parser.add_argument("--save-video", "-v", action="store_true", help="提取文案时同时保存视频")
    parser.add_argument("--quiet", "-q", action="store_true", help="安静模式，减少输出")
    parser.add_argument(
        "--max-download-mb",
        type=int,
        default=DEFAULT_MAX_DOWNLOAD_BYTES // 1024 // 1024,
        help="最大视频下载大小（MB，默认 500）",
    )

    args = parser.parse_args()

    try:
        if args.action == "info":
            info = get_video_info(args.link)
            print("\n" + "=" * 50)
            print("视频信息:")
            print("=" * 50)
            print(f"视频ID: {info['video_id']}")
            print(f"标题: {_sanitize_title(info['title'])}")
            print(f"下载链接: {info['url']}")
            print("=" * 50)

        elif args.action == "download":
            video_path = download_video(
                args.link,
                args.output,
                max_download_bytes=args.max_download_mb * 1024 * 1024,
            )
            print(f"\n视频已保存到: {video_path}")

        elif args.action == "extract":
            result = extract_text(
                args.link,
                args.api_key,
                output_dir=args.output,
                save_video=args.save_video,
                show_progress=not args.quiet,
                max_download_bytes=args.max_download_mb * 1024 * 1024,
            )

            if not args.quiet:
                print("\n" + "=" * 50)
                print("提取完成!")
                print("=" * 50)
                print(f"视频ID: {result['video_info']['video_id']}")
                print(f"标题: {_sanitize_terminal_text(result['video_info']['title'])}")
                if result['output_path']:
                    print(f"保存位置: {result['output_path']}")
                print("=" * 50)
                print("\n文案内容:\n")
                safe_text = _sanitize_terminal_text(result['text'])
                preview = safe_text[:500] + "..." if len(safe_text) > 500 else safe_text
                print(_terminal_data_block(preview))
                print("\n" + "=" * 50)

    except Exception as e:
        print(f"\n错误: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
