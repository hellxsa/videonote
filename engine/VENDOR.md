# VENDOR.md — engine/vendor 上游来源与移植说明

`engine/vendor/` 是从 **VideoNote-MCP** 仓库 `app/`（其自身又是 BiliNote 的 vendored
副本，见上游 `VENDOR.md`）**复制**而来，目的是让本站引擎自包含、可独立测试，不依赖
上游仓库。`engine/export/` 移植自上游 `videonote_mcp/export/`。

## 上游来源

- 上游仓库（本机参照）：`/Users/lovelves/Documents/tudou/VideoNote-MCP`
- 移植来源 commit：`6ce132a9edf7b1093881f976a8cddc35a6bc76a0`
- 移植日期：2026-12-29
- 来源路径：`VideoNote-MCP/app/`（52 个 .py 中移植 47 个）与 `videonote_mcp/export/`（5 个）
- 许可：上游 MIT（随上游仓库 LICENSE）

## 移植纪律

1. **保留上游目录结构**：`engine/vendor/<子包>/<文件>` 与上游 `app/<子包>/<文件>` 一一对应，
   便于日后 `diff -r` 同步。
2. **import 重命名**：所有 `app.*` → `engine.vendor.*`（含函数内延迟 import）。
   上游部分子包无 `__init__.py`（命名空间包）；本站统一补齐空 `__init__.py`：
   `vendor/__init__.py`、`vendor/utils/`、`vendor/enmus/`、`vendor/services/`、
   `vendor/gpt/provider/`（共 5 个新增文件，其余 47 个为上游原样复制后做下述外科手术）。
3. **全局状态中性化**：上游在 import 期/构造期读 `VIDEONOTE_*` 环境变量、写
   `NOTE_OUTPUT_DIR`/`config/`/`logs/` 目录、查 SQLite 的行为全部改为显式参数
   （docs/CONTRACTS.md 引擎规则 1/2）。逐文件清单见下。
4. 每处改动在源文件内留 `NEUTRALIZED` / `CUT` / `WORKAROUND` 注释标记。

## 移植清单（47 个上游文件 + 5 个新增 __init__）

| 子包 | 文件 | 用途 |
|------|------|------|
| `downloaders/` | base, common, partial, share_cache, bilibili_segment, bilibili_dm_patch, bilibili_downloader, bilibili_subtitle, youtube_downloader, youtube_subtitle, generic_downloader, local_downloader | 平台下载/字幕/通用兜底/本地转码（方案 §10） |
| `transcriber/` | base, whisper, groq, audio_preprocess, whisper_models | 双轨转写 + 模型名解析（§10） |
| `gpt/` | base, gpt_factory, universal_gpt, prompt, prompt_builder, request_chunker, provider/OpenAI_compatible_provider | LLM 调用与长文分块（WP-6/7 使用，§10） |
| `utils/` | logger, json_store, url_safety, url_parser, media_source, video_reader, env_checker, openai_client | 抽帧/URL 解析/SSRF 防护/JSON 安全读写/日志/能力探测/OpenAI 客户端构造 |
| `models/` | audio_model, gpt_model, model_config, notes_model, transcriber_model | 纯 dataclass 模型 |
| `enmus/` | note_enums | DownloadQuality |
| `exceptions/` | task | TaskCancelledError / check_cancel / TranscriberRetiredError |
| `decorators/` | timeit | 耗时日志装饰器 |
| `services/` | media_plan | 文字/音频/音视频取材决策（§10） |
| `engine/export/` | __init__, exporter, json, srt, vtt | SRT/VTT/JSON 确定性导出（§10） |

平台检测（facade 用）复用 `utils/media_source.detect_platform` +
`utils/url_parser`（§10「downloaders 子集 + 闭包」）。

## 逐文件外科手术（相对上游，全部服务于「去全局 env / 去 DB / 去 Web 外壳」）

### 中性化（env/全局配置 → 显式参数）

| 文件 | 改动 |
|------|------|
| `utils/logger.py` | **重写**：上游 `get_logger` 首调时读 `VIDEONOTE_DATA_DIR`（兜底 CWD）mkdir `logs/` 并挂 `RotatingFileHandler` 写 `app.log`——违反引擎纯净契约（import 不得建文件/读 env）。站点版只返回带 stderr handler 的标准 logger，无文件、无 env、无目录创建。日志归 backend/RQ worker 管。 |
| `utils/openai_client.py` | `build_openai_client` 新增 `proxy_url` 参数；删除 `ProxyConfigManager` 实例化（上游读 `VIDEONOTE_CONFIG_DIR/proxy.json` + `HTTP_PROXY` 等 env 兜底）。 |
| `transcriber/whisper_models.py` | `WhisperModelRegistry.__init__` 不再读 `VIDEONOTE_CONFIG_DIR`、不再 `mkdir config/`（上游 import 期即在 CWD 落目录）；`filepath=None` → 不读自定义模型文件，仅内置映射 + 直通。模块级单例因此无副作用。 |
| `transcriber/whisper.py` | ① 删除 `path_helper.get_model_dir("whisper")`（读 `VIDEONOTE_MODEL_DIR` + mkdir）；新增必填构造参数 `model_dir`，缺省 raise（facade 经 `JobConfig.whisper_model_dir` 传入）。② `transcript()` 内两处 `transcriber_provider` 延迟 import（退役实例转交 / GPU 空闲释放计时器）**整体裁剪**——站点无 provider 注册表，每任务独立实例；退役即抛 `TranscriberRetiredError`，`finally` 置 `pass`。③ 新增可选 `language` 参数透传给 `WhisperModel.transcribe`。④ **WORKAROUND**：新增 `_decode_audio_16k()`（ffmpeg → 16kHz mono float32 ndarray），`transcript()` 改传 ndarray——faster-whisper 1.2.1 的 `decode_audio` 调 `av.open(..., metadata_errors="ignore")`，本站锁定 PyAV 19.1.0 拒绝该 kwarg（上游锁 av==18）。ndarray 输入完全绕开 PyAV 解码路径。 |
| `transcriber/groq.py` | ① 删除 import 期 `load_dotenv()`（条件读 CWD `.env`）。② 删除 `ProviderService`（SQLite 查 groq api_key/base_url）——构造参数 `api_key/base_url/model/proxy_url` 显式传入；facade 经 `JobConfig.groq`。③ 删除 `os.getenv("GROQ_TRANSCRIBER_MODEL")` → 构造参数 `model`。④ 新增 `close()` 释放 HTTP 客户端。⑤ 新增可选 `language` 参数（仅非空时传给 Groq API）。 |
| `gpt/universal_gpt.py` | ① 删除 `env_int("OPENAI_MAX_REQUEST_BYTES"/"OPENAI_MAX_TOKENS_PER_CHUNK"/"OPENAI_RETRY_ATTEMPTS")` 与 `_env_float("OPENAI_RETRY_BACKOFF_SECONDS")` → 同名构造参数（默认值同上游）。② checkpoint 目录删除 `os.getenv("NOTE_OUTPUT_DIR")` + `get_data_dir()` 兜底与 import 期 `mkdir` → 构造参数 `checkpoint_dir`；`None` = 禁用 checkpoint（`_load/_save/_clear/_checkpoint_path` 全部加 guard）。 |
| `gpt/provider/OpenAI_compatible_provider.py` | 新增 `proxy_url` 透传（上游经 openai_client 读全局代理配置）。 |
| `downloaders/base.py` | 删除 `__init__` 的 `self.cache_data = get_data_dir()`（读 `VIDEONOTE_DATA_DIR` + mkdir）；子类 `download()/download_video()` 的 `get_data_dir()/cache_data` 兜底改为缺省 `raise ValueError`（必须显式 output_dir）。 |
| `downloaders/youtube_downloader.py` | ① 删除 `CookieConfigManager`（读 `VIDEONOTE_CONFIG_DIR/downloader.json`）与 `cookiesfrombrowser` 浏览器登录态路径（服务端无本机浏览器会话）→ 构造参数 `cookie/proxy/user_agent/ejs`。② `_apply_proxy` 删除 `ProxyConfigManager` → `proxy` 参数。③ `_apply_browser_headers` 删除 `VIDEONOTE_YTDLP_UA` env → `user_agent` 参数。④ `_ejs_enabled` 删除 `VIDEONOTE_YTDLP_EJS` env → `_apply_js_challenge(opts, enabled)` 参数（构造参数 `ejs`，默认开）。⑤ `download_subtitles` 把 `self._proxy` 传给 `YouTubeSubtitleFetcher`。⑥ SITE-FORK（2026-12-29，WP-3 集成）：`_apply_js_challenge` 移除强制 `js_runtimes={'node':{}}`——上游因 uvx 隔离环境 node 自动检测不可靠而强制 node；站点 worker 容器显式安装 deno，容器内 yt-dlp 自动检测已实测有效（裸提取 25 formats 无警告），改为不指定 runtime 交给自动检测；`remote_components` 收敛到 `_YDL_EJS_COMPONENTS` 常量（generic 导入复用）。 |
| `downloaders/youtube_subtitle.py` | `YouTubeSubtitleFetcher.__init__` 删除 `ProxyConfigManager` → `proxy` 参数。 |
| `downloaders/bilibili_subtitle.py` | `BilibiliSubtitleFetcher.__init__` 删除 `CookieConfigManager` → `cookie` 参数（MVP 公开视频可为空；AI 字幕需 SESSDATA，缺省降级 ASR）。 |
| `downloaders/bilibili_downloader.py` | ① 删除 `CookieConfigManager` → 构造参数 `cookie`。② `download_subtitles` 的 cookie 检查改读 `self._cookie`，`BilibiliSubtitleFetcher` 传 cookie。③ `download()/download_video()` 的 `get_data_dir()/cache_data` 兜底改 raise。④ SITE-FORK（2026-12-31）：`download_video` 的 ydl_opts `format` 由 `bv*[ext=mp4]/bestvideo+bestaudio/best` 改为 `bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best`——旧串第一候选 `bv*[ext=mp4]` 只匹配纯视频流并短路 `+bestaudio` 候选，B 站 DASH 下载因此无音轨，转写阶段 ffmpeg 报裸退出码 234（实证：job 5d9be84e / BV1cg2SzkEmT）。回归钉：`backend/tests/test_worker_download.py::test_bilibili_video_format_requests_audio`。 |
| `downloaders/common.py` | SITE-FORK（2026-12-31）：`run_ffmpeg_cancellable` 的 stderr 由 DEVNULL 改为捕获到临时文件，失败/超时错误信息携带 stderr 末尾片段（`_ffmpeg_stderr_tail`）。旧行为下 ffmpeg 的真实错误全部丢失——一次无声视频转换失败只剩裸退出码 234，无从排查。显式传入文件句柄/fd 的调用方不受影响；PIPE/DEVNULL/缺省一律捕获（文件捕获无管道死锁风险，函数仍从不读管道）。回归钉：`backend/tests/test_ffmpeg_stderr_capture.py`。 |
| `downloaders/generic_downloader.py` | 删除 `CookieConfigManager`（generic 槽位 cookie）与 `_get_cookie` 惰性读 → 构造参数 `cookie/proxy`；`get_data_dir()` 兜底改 raise。SITE-FORK（2026-12-29）：两处 ydl_opts 增加 `remote_components=_YDL_EJS_COMPONENTS`（自 youtube_downloader 导入）——yt-dlp >=2026.12 默认不下载 EJS challenge solver，不启用则即使镜像内有 deno 也会 "challenge solving failed"。 |
| `downloaders/local_downloader.py` | ① **CUT** `video_helper.save_cover_to_static`（封面拷全局 static 目录：读 `VIDEONOTE_DATA_DIR`/兜底 CWD，返回 Web 前端 `file://` URI）——站点无 static 约定：封面落 `output_dir/covers/`，`cover_url` 给本地路径。② `extract_cover/convert_to_mp3` 的 `get_data_dir()` 兜底改 raise（必须显式目录）。 |
| `downloaders/partial.py` | ① **CUT** `_short_media()`（xiaohongshu/douyin/kuaishou 登录受限平台分支，含对三个被排除下载器的延迟 import）。② `resolve_media` 删除 `ProxyConfigManager` 延迟 import → `proxy` 参数；删除 xhs/douyin/ks 平台分支。③ `import av` 保持延迟（站点未锁 PyAV 业务依赖；仅区间读取功能用到，见「缺失依赖」）。 |
| `export/exporter.py` | ① **CUT** `task_manifest.record_task_paths`（MCP 任务产物清单；站点由 backend worker 写 `data/jobs/<id>/manifest.json`）。② `out_dir=None` 经 `get_note_dir()`（读 `NOTE_OUTPUT_DIR`）的缺省路径删除 → 必须显式传。③ json 导出文件名保持上游 `transcript.export.json`（保护 `gen/transcript.json` 缓存，上游 #122 A2 同款）。 |

### 保持原样（无全局状态，仅 import 重命名）

`downloaders/share_cache.py`、
`downloaders/bilibili_dm_patch.py`（注意：import 期对 yt-dlp `BilibiliBaseIE`
打 dm_img  monkey-patch——纯内存操作，不触 env/文件/网络，保留上游行为）、
`downloaders/bilibili_segment.py`、`transcriber/base.py`、
`transcriber/audio_preprocess.py`、`gpt/base.py`、`gpt/prompt.py`、
`gpt/prompt_builder.py`、`gpt/request_chunker.py`、`gpt/gpt_factory.py`、
`utils/json_store.py`、`utils/url_safety.py`、`utils/url_parser.py`（内嵌的
douyin/xhs 解析函数为纯函数、不 import 被排除模块，保留原样以维持可 diff；
facade 的平台白名单使其不可达）、`utils/media_source.py`、
`utils/video_reader.py`、`utils/env_checker.py`（仅调用期硬件能力探测，
如 `CUDA_PATH` 读取只影响 GPU 探测、不影响配置；`env_int` 在移植集内已无调用方）、
`models/*`、`enmus/note_enums.py`、`exceptions/task.py`、
`decorators/timeit.py`、`services/media_plan.py`、
`export/__init__.py`、`export/json.py`、`export/srt.py`、`export/vtt.py`。

## 裁剪的 import 路径（保留模块 → 被排除模块）

| 保留模块 | 被裁 import | 处理 |
|----------|-------------|------|
| `transcriber/whisper.py` | `transcriber_provider`（→ kuaishou/bcut/funasr/mlx） | 延迟 import 两处整体裁剪（退役转交/GPU 空闲释放），见上 |
| `transcriber/groq.py` | `services/provider`（→ db/*） | 删除，凭据改构造参数 |
| `downloaders/{youtube,bilibili,generic}_downloader.py`、`bilibili_subtitle.py` | `services/cookie_manager`（→ json_store 配置文件） | 删除，cookie 改构造参数 |
| `downloaders/{youtube,generic}_downloader.py`、`youtube_subtitle.py`、`utils/openai_client.py`、`downloaders/partial.py` | `services/proxy_config_manager`（→ 配置文件 + env） | 删除，proxy 改显式参数 |
| `downloaders/base.py`、`youtube/bilibili/generic/local_downloader.py`、`transcriber/whisper.py`、`gpt/universal_gpt.py` | `utils/path_helper`（→ `VIDEONOTE_DATA_DIR`/`VIDEONOTE_MODEL_DIR` env） | path_helper 整体不移植；调用点改显式参数或 raise |
| `downloaders/local_downloader.py` | `utils/video_helper`（→ static 目录 env/CWD） | import 与调用裁剪；video_helper 随之移出闭包 |
| `export/exporter.py` | `utils/task_manifest`（→ `NOTE_OUTPUT_DIR` env） | 裁剪（manifest 归 backend worker） |
| `downloaders/partial.py` | `xiaohongshu_downloader`、`douyin`（经 `_short_media`）、`kuaishou_downloader` | `_short_media` 整体裁剪 |

## 排除清单（及理由）

- **登录受限平台**（方案 §2 前提检验：服务端多用户场景不成立）：
  `douyin_*`、`xiaohongshu_*`、`kuaishou_*`（含 helper 子包）、`xiaoyuzhou_*`、
  `bilibili_comment.py`（评论需登录态 Cookie）、`transcriber/kuaishou.py`、
  `transcriber/bcut.py`（必剪上传需登录）。facade 平台白名单
  `{youtube, bilibili, local, generic}` 之外一律
  `PlatformUnsupportedError(code="platform_unsupported")`。
- **编排/任务外壳**：`services/note.py`（NoteGenerator——被 engine 三个 facade
  取代）、`services/pipeline.py`、`services/merge.py`、`services/diarization.py`、
  `services/segment_intent.py`、`services/segment_locator.py`、
  `services/video_analysis.py`、`services/inspect.py`、`services/note_cache.py`
  （闭包不需要：唯一调用方 note.py 已排除）、`services/constant.py`、
  `services/transcriber_config_manager.py`、`services/provider.py`（SQLite）、
  `utils/task_manifest.py`、`utils/note_helper.py`、`utils/screenshot_marker.py`、
  `utils/local_paths.py`、`utils/model_status.py`、`utils/path_helper.py`、
  `utils/video_helper.py`（调用点全部裁剪后移出闭包；`utils/env_checker.py`
   与 `utils/openai_client.py` 已移植，见上）。
- **DB 全家**：`db/`（engine/init_db/dao/models）——站点 DB 归 backend（WP-2），
  引擎纯函数不碰库。
- **其他转写器**：`transcriber/funasr_transcriber.py`、
  `transcriber/mlx_whisper_transcriber.py`、`transcriber/model_download_state.py`
  （闭包不需要：调用方 transcriber_provider/model_status/server/cli 均排除）、
  `transcriber/transcriber_provider.py`（全局注册表 + 空闲 GPU 回收，单用户假设）。
- **Web/CLI/MCP 外壳**：`videonote_mcp/`（server/cli/installer/setup/dashboard/
  templates/…）、`app/video_providers/`（Wemm 设备适配）、
  `enmus/exception.py`、`enmus/task_status_enums.py`、
  `exceptions/note.py`、`exceptions/provider.py`（闭包不需要）。
- **RAG/chat/vector_store**：上游已删（见上游 VENDOR.md），本站也不做。
- `export/templates.py`：LaTeX/Typst 创意模板（读取安装包模板目录），非 MVP 范围。

## 已知偏差与待办（给后续 WP / lead）

1. **PyAV 版本冲突（已修锁，2026-12-29 commit b1d741b）**：站点锁已改为
   `av>=16,<19`（实锁 18.1.1）。engine 的 ffmpeg 解码 workaround
   （`whisper._decode_audio_16k`）保留——它同样支持取消传播，且避免
   PyAV 大版本 API 漂移；上游同步时勿当冗余删除。
2. **`downloaders/partial.py` 的区间读取**依赖 `av`（PyAV）——延迟 import，
   模块加载不需要；WP-3 若启用该功能需把 `av>=12,<19` 加入依赖（与第 1 条同解）。
3. **MPS**：`JobConfig.whisper_device="mps"` 当前回退 CPU 并打 warning
   （上游 whisper.py 只认 cpu/cuda）。ctranslate2 4.9.5 已有实验性 MPS 后端
   （集成测试日志可见提示），后续可评估直通。
4. **YouTube Cookie/浏览器登录态**已裁剪：MVP 仅公开视频；年龄/地区限制视频
   会失败（错误来自 yt-dlp，非引擎吞掉）。
5. 上游 `app/` 是 BiliNote 的 fork 且已分叉（上游 VENDOR.md「冻结清单」）；
   本站同步时以 `6ce132a` 为基线 diff，逐文件人工合并本文件所列手术点。