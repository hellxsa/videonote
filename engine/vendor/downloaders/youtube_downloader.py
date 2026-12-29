import logging
import os
import tempfile
import threading
from abc import ABC
from typing import List, Optional, Union

import yt_dlp

from engine.vendor.downloaders.base import Downloader, DownloadQuality
from engine.vendor.downloaders.common import ytdlp_cancel_hook, ytdlp_retry
from engine.vendor.downloaders.youtube_subtitle import YouTubeSubtitleFetcher
from engine.vendor.exceptions.task import check_cancel
from engine.vendor.models.notes_model import AudioDownloadResult
from engine.vendor.models.transcriber_model import TranscriptResult
from engine.vendor.utils.url_parser import extract_video_id
from engine.vendor.utils.url_safety import assert_public_http_url, sanitize_url

logger = logging.getLogger(__name__)

# SITE-FORK (WP-3 integration): yt-dlp >=2026.12 no longer downloads the EJS
# challenge-solver script by default ("remote components"). Without it, YouTube
# extraction logs "n challenge solving failed" and some formats go missing even
# when a JS runtime (deno, shipped in the worker image) is present. Enabling
# ejs:github lets yt-dlp fetch the solver from the official release channel.
_YDL_EJS_COMPONENTS = ["ejs:github"]


def _apply_proxy(ydl_opts: dict, proxy: Optional[str] = None) -> dict:
    """YouTube 在国内需要代理。NEUTRALIZED：上游读全局代理配置
    （ProxyConfigManager + HTTP_PROXY 等环境变量），站点显式传 proxy。"""
    if proxy:
        ydl_opts['proxy'] = proxy
        # 代理 URL 可能含 user:pass@（docs/05 第 16 轮 A4）：日志只留 host，不落凭据
        logger.info(f"yt-dlp 走代理: {sanitize_url(proxy)}")
    return ydl_opts


# 浏览器样请求头（2026-08-19）：YouTube 对非浏览器 UA 的请求更容易触发人机验证/反爬，
# 显式用 Chrome UA + 常规 Accept/Accept-Language 降低触发概率。UA 可用
# 构造参数 user_agent 覆盖（NEUTRALIZED：上游读 VIDEONOTE_YTDLP_UA 环境变量）。
_DEFAULT_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def _apply_browser_headers(ydl_opts: dict, user_agent: Optional[str] = None) -> dict:
    """给 yt-dlp 请求套浏览器样 headers，降低 YouTube 人机验证/反爬触发概率。"""
    ua = user_agent or _DEFAULT_HTTP_HEADERS["User-Agent"]
    headers = dict(_DEFAULT_HTTP_HEADERS)
    headers["User-Agent"] = ua
    # yt-dlp 已有 http_headers 时（如 extractor 注入）合并而不是覆盖
    ydl_opts['http_headers'] = {**ydl_opts.get('http_headers', {}), **headers}
    return ydl_opts


def _ejs_enabled_default() -> bool:
    """EJS 远程组件默认开（#142 A4）。

    yt-dlp 从 GitHub（yt-dlp/yt-dlp-ejs 发布资产）按需拉取 YouTube challenge solver
    脚本并交本地 node 执行——运行时外部代码拉取面：yt-dlp 对组件做 hash 白名单校验，
    风险已大幅缓解，但与「零外部代码」仍有差距（上游发布被攻破/供应链替换的残余面）。
    默认开启：2026+ 的 YouTube JS challenge 是硬性要求，关闭则此类视频直接失败
    （无 challenge 的视频不受影响）。网络侧建议只放行 github.com 等明确域名，
    或固定 Node/脚本版本后显式关闭本开关。NEUTRALIZED：上游读
    VIDEONOTE_YTDLP_EJS 环境变量，站点改为构造参数 ejs。
    """
    return True


def _apply_js_challenge(ydl_opts: dict, enabled: bool = True) -> dict:
    """YouTube 2026+ 的 JS challenge（签名/n 求解）硬性要求（2026-08-19 实测）：

    - EJS 远程组件：yt-dlp 默认**不下载** challenge solver 脚本，须显式允许
      `ejs:github`，否则报「The page needs to be reloaded」；
    - JS runtime：SITE-FORK（2026-12-29）——上游强制 `{'node': {}}`（uvx 隔离
      环境下 node 自动检测不可靠）；站点部署在 worker 容器内，镜像显式安装
      deno，容器内自动检测已实测有效（deno eval + 裸 yt-dlp 提取均通过），
      故改为不指定 js_runtimes、交给 yt-dlp 自动检测。本机无 runtime 时
      yt-dlp 告警并降级（部分格式缺失），不影响无 challenge 的视频。
    缺远程组件时，即使有登录 cookie + 代理也会失败。
    enabled=False 关闭远程组件拉取（#142 A4）。
    """
    if enabled:
        # 只允许 yt-dlp 内置的白名单组件名（远端来源与 hash 校验由 yt-dlp 负责）；
        # 不接受 env 拼进任意组件名——否则环境变量会成为注入外部代码的入口
        ydl_opts['remote_components'] = list(_YDL_EJS_COMPONENTS)
    else:
        logger.info("EJS 已关闭：不启用远程组件（带 JS challenge 的 YouTube 视频将失败）")
    return ydl_opts


def cookie_string_to_netscape(cookie: str) -> Optional[str]:
    """Cookie 字符串（name=value; ...）→ Netscape 格式临时文件路径（yt-dlp cookiefile 用）。

    CLI `videonote cookie set` / `login youtube` 的验证与下载器共用同一写入逻辑。
    """
    if not cookie:
        return None
    lines = ["# Netscape HTTP Cookie File\n"]
    for pair in cookie.split("; "):
        if "=" in pair:
            key, value = pair.split("=", 1)
            lines.append(f".youtube.com\tTRUE\t/\tFALSE\t0\t{key}\t{value}\n")
    tmp = tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False, encoding='utf-8')
    tmp.writelines(lines)
    tmp.close()
    try:
        os.chmod(tmp.name, 0o600)
    except OSError:
        pass
    return tmp.name


class YoutubeDownloader(Downloader, ABC):
    def __init__(
        self,
        cookie: Optional[str] = None,
        proxy: Optional[str] = None,
        user_agent: Optional[str] = None,
        ejs: bool = True,
    ):
        # NEUTRALIZED：上游 __init__ 实例化 CookieConfigManager（读
        # VIDEONOTE_CONFIG_DIR/downloader.json）与 ProxyConfigManager，并支持
        # cookiesfrombrowser 读本机浏览器登录态（服务端多用户场景不成立）。
        # 站点：cookie/proxy 显式传入（JobConfig），浏览器登录态路径裁剪。
        super().__init__()
        self._cookie = cookie
        self._browser = None  # 浏览器登录态已裁剪（服务端无本机浏览器会话）
        self._proxy = proxy
        self._user_agent = user_agent
        self._ejs = ejs
        self._cookiefile = cookie_string_to_netscape(self._cookie)

    def _cleanup_cookie_file(self) -> None:
        path = getattr(self, "_cookiefile", None)
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass
        self._cookiefile = None

    def __del__(self):
        self._cleanup_cookie_file()

    def download(
        self,
        video_url: str,
        output_dir: Union[str, None] = None,
        quality: DownloadQuality = "fast",
        need_video: Optional[bool] = False,
        skip_download: bool = False,
        cancel_event: Optional[threading.Event] = None,
    ) -> AudioDownloadResult:
        # SSRF 防护（docs/05 第 16 轮 A1）：YouTube URL 也经 yt-dlp 抓取
        assert_public_http_url(video_url)
        # NEUTRALIZED：上游缺省落 get_data_dir()（全局数据目录）。站点必须显式传。
        if not output_dir:
            raise ValueError("YoutubeDownloader.download 需要显式 output_dir（JobConfig.raw_dir）")
        os.makedirs(output_dir, exist_ok=True)

        output_path = os.path.join(output_dir, "%(id)s.%(ext)s")

        ydl_opts = {
            'format': 'bestaudio[ext=m4a]/bestaudio/best',
            'outtmpl': output_path,
            'noplaylist': True,
            'quiet': False,
            'progress_hooks': [ytdlp_cancel_hook(cancel_event)],
        }
        if self._browser:
            # cookiesfrombrowser 优先：直接读浏览器登录态（`videonote cookie from-browser`），
            # 无需手动导出 cookie 字符串；读取失败由 yt-dlp 报错并降级
            ydl_opts['cookiesfrombrowser'] = (self._browser,)
        elif self._cookiefile:
            ydl_opts['cookiefile'] = self._cookiefile

        if skip_download:
            ydl_opts['skip_download'] = True

        _apply_proxy(ydl_opts, self._proxy)
        _apply_browser_headers(ydl_opts, self._user_agent)
        _apply_js_challenge(ydl_opts, self._ejs)
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ytdlp_retry(
                ydl.extract_info,
                video_url,
                download=not skip_download,
                cancel_event=cancel_event,
            )
            check_cancel(cancel_event)
            video_id = info.get("id")
            title = info.get("title")
            duration = info.get("duration", 0)
            cover_url = info.get("thumbnail")
            ext = info.get("ext", "m4a")
            audio_path = os.path.join(output_dir, f"{video_id}.{ext}")

        return AudioDownloadResult(
            file_path=audio_path,
            title=title,
            duration=duration,
            cover_url=cover_url,
            platform="youtube",
            video_id=video_id,
            raw_info={'tags': info.get('tags')},
            video_path=None,
        )

    def download_video(
        self,
        video_url: str,
        output_dir: Union[str, None] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> str:
        """
        下载视频，返回视频文件路径
        """
        # SSRF 防护（docs/05 第 16 轮 A1）
        assert_public_http_url(video_url)
        if not output_dir:
            raise ValueError("YoutubeDownloader.download_video 需要显式 output_dir（JobConfig.raw_dir）")
        video_id = extract_video_id(video_url, "youtube")
        if not video_id:
            raise ValueError(f"无法从链接提取 YouTube 视频 ID: {sanitize_url(video_url)}")
        video_path = os.path.join(output_dir, f"{video_id}.mp4")
        if os.path.exists(video_path) and os.path.getsize(video_path) > 0:
            return video_path
        # 0 字节/半截残留（上次中断，docs/05 第 16 轮 B11）：删掉重下，
        # 否则抽帧拿到损坏视频报泛化错误；kuaishou mp3 已有同款守卫（#124 B1）
        if os.path.exists(video_path):
            try:
                os.unlink(video_path)
            except OSError:
                pass
        os.makedirs(output_dir, exist_ok=True)
        output_path = os.path.join(output_dir, "%(id)s.%(ext)s")

        ydl_opts = {
            'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]',
            'outtmpl': output_path,
            'noplaylist': True,
            'quiet': False,
            'merge_output_format': 'mp4',  # 确保合并成 mp4
            'progress_hooks': [ytdlp_cancel_hook(cancel_event)],
        }
        if self._browser:
            # cookiesfrombrowser 优先：直接读浏览器登录态（`videonote cookie from-browser`），
            # 无需手动导出 cookie 字符串；读取失败由 yt-dlp 报错并降级
            ydl_opts['cookiesfrombrowser'] = (self._browser,)
        elif self._cookiefile:
            ydl_opts['cookiefile'] = self._cookiefile

        _apply_proxy(ydl_opts, self._proxy)
        _apply_browser_headers(ydl_opts, self._user_agent)
        _apply_js_challenge(ydl_opts, self._ejs)
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ytdlp_retry(
                ydl.extract_info,
                video_url,
                download=True,
                cancel_event=cancel_event,
            )
            check_cancel(cancel_event)
            video_id = info.get("id")
            video_path = os.path.join(output_dir, f"{video_id}.mp4")

        if not os.path.exists(video_path):
            raise FileNotFoundError(f"视频文件未找到: {video_path}")

        return video_path

    def download_subtitles(self, video_url: str, output_dir: str = None,
                           langs: List[str] = None,
                           cancel_event: Optional[threading.Event] = None) -> Optional[TranscriptResult]:
        """
        通过 YouTube InnerTube API 直接获取字幕（优先人工字幕，其次自动生成）。
        比 yt_dlp 方式更轻量，无需写临时文件到磁盘。

        :param video_url: 视频链接
        :param output_dir: 未使用（保留接口兼容）
        :param langs: 优先语言列表
        :return: TranscriptResult 或 None
        """
        if langs is None:
            langs = ['zh-Hans', 'zh', 'zh-CN', 'zh-TW', 'en', 'en-US', 'ja']
        check_cancel(cancel_event)

        video_id = extract_video_id(video_url, "youtube")
        fetcher = YouTubeSubtitleFetcher(proxy=self._proxy)
        logger.info("尝试获取字幕，video_id=%s, langs=%s", video_id, langs)
        try:
            if cancel_event is None:
                result = fetcher.fetch_subtitles(video_id, langs)
            else:
                result = fetcher.fetch_subtitles(
                    video_id, langs, cancel_event=cancel_event
                )
            check_cancel(cancel_event)
            return result
        finally:
            # 显式释放代理 Session（#125 B16 定义了 close 但唯一生产调用路径
            # 直接 return 没调——MCP 长驻进程 GC 不保证及时，连接池泄漏仍在，#126 B2）
            fetcher.close()
