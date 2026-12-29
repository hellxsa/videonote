import os
import threading
from abc import ABC

from engine.vendor.decorators.timeit import timeit
from engine.vendor.downloaders.common import run_ffmpeg_cancellable
from engine.vendor.exceptions.task import TaskCancelledError, check_cancel
from engine.vendor.models.transcriber_model import TranscriptResult, TranscriptSegment
from engine.vendor.transcriber.base import Transcriber
from engine.vendor.utils.logger import get_logger
from engine.vendor.utils.openai_client import build_openai_client

logger = get_logger(__name__)
import tempfile

import ffmpeg

# NEUTRALIZED：上游在 import 期条件执行 load_dotenv()（读 CWD .env，全局副作用），
# 并经 ProviderService 从 SQLite 查 groq 供应商的 api_key/base_url，模型名读
# GROQ_TRANSCRIBER_MODEL 环境变量。站点三条路径全部中性化：API 凭据与模型名
# 经构造参数显式传入（JobConfig.groq），不读 env、不碰 DB、不加载 .env。
MAX_SIZE_MB = 18
MAX_SIZE_BYTES = MAX_SIZE_MB * 1024 * 1024
def compress_audio(
    input_path: str,
    target_bitrate='64k',
    cancel_event: threading.Event = None,
) -> str:
    check_cancel(cancel_event)
    output_fd, output_path = tempfile.mkstemp(suffix=".mp3")  # 临时输出文件
    os.close(output_fd)  # 关闭文件描述符，ffmpeg 会用路径操作
    try:
        if cancel_event is None:
            ffmpeg.input(input_path).output(output_path, audio_bitrate=target_bitrate).run(
                quiet=True, overwrite_output=True, timeout=600
            )
        else:
            run_ffmpeg_cancellable(
                ["ffmpeg", "-y", "-i", input_path, "-vn", "-b:a", target_bitrate, output_path],
                cancel_event=cancel_event,
                timeout=600,
                output_path=output_path,
                require_nonzero=True,
            )
        check_cancel(cancel_event)
    except TaskCancelledError:
        try:
            os.remove(output_path)
        except OSError:
            pass
        raise
    except Exception:
        # mkstemp 已落盘、ffmpeg 失败 → 不清理就残留临时 mp3（调用方拿不到
        # temp_file，finally 无从删起）（#121 B7）
        try:
            os.remove(output_path)
        except OSError:
            pass
        raise
    return output_path

class GroqTranscriber(Transcriber, ABC):

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.groq.com/openai/v1",
        model: str = "whisper-large-v3",
        proxy_url: str | None = None,
    ):
        # build_openai_client 会校验 api_key 非空（空 key 会抛天书般的
        # `Illegal header value b'Bearer '`）；proxy_url 显式注入（上游读全局代理配置）。
        self._client = build_openai_client(
            api_key=api_key,
            base_url=base_url,
            key_label="Groq 转写引擎的 API Key",
            proxy_url=proxy_url,
        )
        self._model = model

    def close(self) -> None:
        """释放底层 HTTP 客户端（连接池/fd）。幂等。"""
        client = getattr(self, "_client", None)
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 —— 释放失败不影响转写结果
                pass

    @timeit
    def transcript(
        self,
        file_path: str,
        cancel_event: threading.Event = None,
        language: str = None,
    ) -> TranscriptResult:
        check_cancel(cancel_event)
        file_size = os.path.getsize(file_path)
        temp_file = None  # 压缩产生的临时 mp3，结束后清理
        if file_size > MAX_SIZE_BYTES:
            logger.info(f"文件超过 {MAX_SIZE_MB}MB，开始压缩（当前 {round(file_size / (1024 * 1024), 2)}MB）...")
            file_path = compress_audio(file_path, cancel_event=cancel_event)
            temp_file = file_path
            logger.info(f"压缩完成，临时路径：{file_path}")
        check_cancel(cancel_event)
        # NEUTRALIZED/CUT：上游在此经 ProviderService（SQLite）按名称/id 查
        # groq 供应商取 api_key/base_url。站点改为构造参数显式传入（见 __init__）。
        client = self._client
        filename = file_path
        model = self._model
        try:
            with open(filename, "rb") as file:
                kwargs = {
                    "file": (filename, file.read()),
                    "model": model,
                    "response_format": "verbose_json",
                }
                if language:
                    # site addition: JobConfig.language passthrough (ISO-639-1)
                    kwargs["language"] = language
                transcription = client.audio.transcriptions.create(**kwargs)
            check_cancel(cancel_event)
            segments = []

            for seg in transcription.segments:
                check_cancel(cancel_event)
                text = seg.text.strip()
                segments.append(TranscriptSegment(
                    start=seg.start,
                    end=seg.end,
                    text=text
                ))

            result = TranscriptResult(
                language=transcription.language,
full_text=" ".join(seg.text for seg in segments).strip(),
                segments=segments,
                raw=transcription.to_dict()
            )
            return result
        finally:
            # 清理压缩临时文件（成功/失败都不残留）
            if temp_file:
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
