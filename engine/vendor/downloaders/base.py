import threading
from abc import ABC, abstractmethod
from typing import Optional, Union

from engine.vendor.enmus.note_enums import DownloadQuality
from engine.vendor.models.notes_model import AudioDownloadResult
from engine.vendor.models.transcriber_model import TranscriptResult

QUALITY_MAP = {
    "fast": "32",
    "medium": "64",
    "slow": "128"
}


class Downloader(ABC):
    # NEUTRALIZED：上游 __init__ 经 path_helper.get_data_dir() 读
    # VIDEONOTE_DATA_DIR 并 mkdir（import/构造期全局副作用）。站点各下载器
    # 的 download()/download_video() 必须显式传 output_dir（缺省即报错），
    # 基类不再持有任何全局数据目录。

    @abstractmethod
    def download(self, video_url: str, output_dir: str = None,
                 quality: DownloadQuality = "fast", need_video: Optional[bool] = False,
                 skip_download: bool = False,
                 cancel_event: Optional[threading.Event] = None) -> AudioDownloadResult:
        '''

        :param need_video:
        :param video_url: 资源链接
        :param output_dir: 输出路径 默认根目录data
        :param quality: 音频质量 fast | medium | slow（bitrate 见 QUALITY_MAP）
        :param cancel_event: 可选取消事件（docs/05 第 16 轮 B1）：已 set 时下载中断
        :return:返回一个 AudioDownloadResult 类
        '''
        pass

    def download_video(self, video_url: str,
                       output_dir: Union[str, None] = None,
                       cancel_event: Optional[threading.Event] = None) -> str:
        pass

    def download_subtitles(self, video_url: str, output_dir: str = None,
                           langs: list = None,
                           cancel_event: Optional[threading.Event] = None) -> Optional[TranscriptResult]:
        '''
        尝试获取平台字幕（人工字幕或自动生成字幕）

        :param video_url: 视频链接
        :param output_dir: 输出路径
        :param langs: 优先语言列表，如 ['zh-Hans', 'zh', 'en']
        :param cancel_event: 可选取消事件
        :return: TranscriptResult 或 None（无字幕时）
        '''
        return None
