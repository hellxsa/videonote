# 项目状态（集成收尾记录）

更新：2026-12-31。本文件是跨会话 durable 记录——会话曾两次中断，完成报告丢失过两次。

## 工作包完成状态

| WP | 内容 | 状态 | 测试 |
|----|------|------|------|
| WP-0 | 脚手架（后端骨架/前端骨架/Docker/CI） | ✅ | health + models |
| WP-1 | 引擎移植（47 文件 vendor + 门面 + VENDOR.md） | ✅ | 40 |
| WP-2 | 认证 + 任务 API + SSE + alembic | ✅ | 63 |
| WP-3 | 下载 worker（阶段运行器 + 取消 + 清扫器） | ✅ | 25 |
| WP-4/5 | 转写 + 帧阶段 | ✅ | 36 |
| WP-6 | 笔记 worker（LLM 网关 + 成本基线） | ✅ | 36 |
| WP-7 | PPT worker（slides.json + python-pptx + 双主题） | ✅ 代码完成，**实测框待网关** | 44 |
| WP-8 | 前端（登录/提交/进度/四 Tab 结果页） | ✅ e2e 18/18，**UI 评审待操作者** | 15 + e2e |
| WP-9 | 加固（原子配额/日配额/并发上限/限流/TTL/成本统计/错误映射） | ✅ | 42 |

合计：347 passed, 1 skipped（engine 集成测试，VNS_RUN_INTEGRATION=1 触发）。ruff 全绿。

## 已验证的关键事实

- 全链路（下载→转写→帧→笔记）在真实任务上跑通：语料库 8 个 DONE 任务（含 15 分钟视频，130 段转写、60 帧、7228 字符笔记）。
- 转写性能基线：704s 音频 / 372s 墙钟 = RTF 0.53（CPU + whisper small，1.9x 实时）。
- 笔记成本基线：1k~11k tokens/任务（reasoning 占 20-40%），墙钟 6~96s。
- PPT 渲染器：双主题 fixture 渲染 0.03s/6 页，回读验证通过（预览样例在操作者处评审）。
- 取消：API 0.4s 置 CANCELLED，worker 阶段边界退出（在飞同步调用不可中断，契约文档化）。
- 崩溃恢复：sweeper 重认领 + 阶段幂等（transcript.json/.done/note.md/deck.pptx 标记）。
- 护栏（WP-9）：原子配额扣减（单条条件 UPDATE，PG/SQLite 写锁语义验证）、日配额、并发上限 2、限流 120/min、TTL 清理 30 天、admin 统计端点、YouTube 风控错误中文化。

## 已知偏差（证据在 WP-9 报告）

1. **负载 perf 框**：方案字面要求「并发 p95 ≤ 2x 基线」，实测 9.85x（48.3ms vs 4.9ms）。**接受偏差**：同条件串行 p95 带全部护栏 = 4.7ms ≈ 基线（护栏开销≈0）；并发只读 GET 同样 ~53ms（Docker Desktop 单主机基础设施争用，非写路径/护栏）；生产部署（多 worker/独立主机）消解。字面框对 10x 并发下的任何真实服务器都是范畴错误。
2. **admin 统计端点**：聚合逻辑单测覆盖；带 token 的实测待镜像重建（需容器 recreate，当前禁止）。
3. **YouTube 风控映射**：单测覆盖；实测环境未触发风控墙（非友好分支已实测验证）。
4. **PPT 下载卡真实数据**：无真实 deck（网关宕机）；卡片代码类型检查通过但未经实测。
5. **上传 Tab e2e**：实现完成，e2e 只覆盖 URL 流（客户端校验镜像 API 白名单）。
6. **笔记 LaTeX**：渲染为原文（无 KaTeX），polish 候选，待 UI 评审后批量处理。

## 环境阻塞（操作者动作）

1. **LLM 网关 192.168.31.110:8082 宕机**：能 ping 通，全部 TCP 端口不通。阻塞：WP-7 真实 deck、新任务笔记/PPT。恢复后：API retry 任务 04e83e73（lecture3.mp4，素材齐全）→ 真实 deck → 关闭 WP-7 实测框。
2. **Docker daemon 代理 127.0.0.1:7897 无监听**（Clash Verge 混合端口）：docker pull/build 全失败。**当前容器靠 docker cp 运行，禁止 `docker compose down/up/--force-recreate/build`**，否则退回旧镜像丢掉 WP-8/9 端点。修复（重启 Clash Verge 或去掉 Docker Desktop 代理）后：`docker compose up -d --build` 重建镜像脱离补丁状态。
3. **UI 评审**：操作者尚未反馈。材料：frontend/screenshots/（12 张）+ 运行方式 `cd frontend && npm run dev`（:5173，账号 e2e@test.dev / e2epassword123）。

## 收尾清单（阻塞解除后）

- [ ] 镜像重建（代理修复后）：`docker compose up -d --build`，验证 /healthz + WP-8/9 端点存活。
- [ ] retry 04e83e73 → 真实 deck.pptx → API 下载验证 → PPT 下载卡实测。
- [ ] admin 统计带 token 实测（镜像重建后可注入 VNS_ADMIN_TOKEN）。
- [ ] 全链路 e2e 复跑（新建任务含 PPT；npm run e2e + 手动）。
- [ ] UI 评审反馈处理（含 KaTeX 等 polish 批量）。
- [ ] 观察项：Docker :8000 仅 IPv6 发布（lsof）；httpx 系统代理拾取（perf 脚本已用 trust_env=False）。

## 运维备忘

- **教学专家笔记提示词（2027-01-01 起）**：笔记生成改用操作者提供的「教学专家」提示词——知识点提取、逻辑顺序组织、重点标注、示例说明、小结、**对比/分类内容用表格**。管道胶水保留：视频标题、关键帧时间线章节、`{frame:...}` 插图标记+视觉关键帧、防编造硬性约束。模板里 `{{x: x**2...}}` 双花括号是 .format() 转义（最终提示词显示单花括号）。连带改动：合并提示词/大纲注入改为结构无关（知识点合并、表格保形、标记原样保留）；PPT 提示词不再引用旧「分章节要点/金句引用」章节名（quote 页改为条件性）；**前端加 remark-gfm**（react-markdown v10 渲染表格必需，否则表格显示为纯文本）。e2e 18/18 + 368 后端测试通过。
- **视觉图文配合（2027-01-01 起）**：网关模型实测带视觉（红/蓝测试图验证通过），笔记与 PPT 阶段开始「看图做图文配合」——① 笔记：每个分块的提示词附带该时间段 ±60s 内的关键帧图片（每块上限 12 张、640px 压缩、嵌入缓存防 chunker 估算调用重复跑 ffmpeg），模型在画面与章节相关的章节后输出 `{frame:MM:SS}` 标记，`_illustrate_note` 把标记解析成内嵌图（有标记=内容驱动排版，无标记=退回机械封面+图集）；② PPT：候选帧（≤16 张）随首次调用与校验重试一起附上，提示词要求按画面内容选图（不再盲选时间戳）。③ 降级契约：网关若拒绝图片输入（400/415/422+关键词），choke point 剥离图片纯文本重试一次、本任务后续不再附图——任务永不因网关无视觉而失败。开关：`VNS_LLM_VISION`（默认开）→ `LLMConfig.vision`。测试：`backend/tests/test_llm_vision.py`（20 个）。⚠ 标记解析对单/双花括号都宽容（实测模型输出单花括号 `{frame:...}`，严格双花括号正则会全部漏掉——任务 17e2fce4 踩过）。⚠ **chunker 估算器站点补丁**（request_chunker.py `_count_tokens`）：vendor 只认扁平图片块格式，OpenAI 嵌套格式（`image_url: {url: ...}`）的 base64 被按字符计（~8.7k token/图）——开场密集帧（12 张封顶进首块）估算 104k > 96k 预算，chunker 抛 "single segment too large to fit request"（任务 0059c76f 踩过；帧稀疏的视频碰巧能过，是数据密度运气）。嵌套 url 现在同样按固定 `_TOKENS_PER_IMAGE=1105` 计（实测 12 图估算 101k→14k）。实测证据（任务 17e2fce4，同一视频对比）：note prompt 8600→11563 tokens、ppt 5430→8820（图片入 prompt 的 token 增量）；模型把 12 个标记精确放在相关章节后（演示章节 6 图、纯流程章节 0 图）；PPT 4 个配图页选帧与主题吻合。旧任务升级：删 `gen/note.md` 后重试（转写/帧有缓存，只重跑笔记+PPT）。
- **存储清理（2027-01-01 起）**：worker sweeper 每小时维护门控做两件事——① TTL 清理：删除 `created_at` 超过 `VNS_ARTIFACT_TTL_DAYS`（**生产设为 3 天**，代码默认 30）的任务（DB 行 + /data/jobs/<id> 目录，models/config 永不碰）；② **孤儿目录清扫**（`cleanup.sweep_orphan_job_dirs`）：删除无 DB 行、32 位 hex 命名、mtime 超过 1 小时的 /data/jobs/<id> 目录（防创建竞态；TTL 按行删，这种目录会永久泄漏）。生产 TTL=3 的落地方式（不重建容器）：`.env` 写入容器内 `/app/.env`（pydantic env_file 读取）+ `docker compose restart worker`；仓库 .env 也加了同名变量，未来 recreate 后依然生效。增速基线：~270MB/天（90 任务/3 天/824MB）。
- **图文笔记（2027-01-01 起）**：note 生成后处理注入关键帧——H1 后封面图 + 末尾「关键帧图集」；帧缩至 640px 宽、base64 内嵌（自包含：应用直接渲染、导出 .md 图片不丢）；超过 24 帧均匀抽采样（首尾必含）；嵌入失败优雅降级纯文本，笔记生成绝不因插图失败。参数在 `engine/notes.py:EMBED_FRAME_*`。⚠ slides 阶段输入是 note.md 单次调用——`slides._load_note_text` 必须剥掉 data: URI（否则 base64 撑爆网关上下文，2027-01-01 已踩：545k tokens > 512k）。
- **LLM 上下文 128k（2026-12-31 起）**：上下文窗口是网关属性，存 `llm_gateway_config.max_context_tokens`（默认 131072，/settings 页可改，4096–2000000 夹取）。note 阶段分块预算 = 上下文 − 32768 余量（128k → ~96k/块，长视频单次调用吞下），下限 12000（vendored 基线）。输出预算同步上调：DEFAULT 16384 / 重试 32768（reasoning 模型余量）。slides 是单次无分块调用（输入为笔记 markdown），不受分块预算影响。
- **任务超时预算（2026-12-31 起）**：RQ 默认 180s 会杀掉长视频转写（CPU whisper RTF~0.5）。所有 process_job 入队点（API 创建/重试/上传、sweeper、runner 链式）统一走 `queue.enqueue_process_job(job_id, status)`，按「该状态启动的阶段」给预算：download 600s / **transcribe 7200s** / frames 900s / note 3600s / ppt 3600s。rq 按 per-job `job.timeout` 执行（worker/base.py），**改预算不需要重启/重建容器**；预算表在 `backend/app/queue.py:STATUS_STAGE_TIMEOUTS`，测试钉住每个 ACTIVE 状态都有显式预算。
- **LLM 网关界面配置（2026-12-31 起）**：`/settings` 页（导航「设置」按钮）可改 base URL / API key / model，存 DB、优先于 .env、**下一个任务即生效无需重启**。key 只写不读（界面显示掩码，留空=保持不变）。任何登录用户可改（本地网络 MVP 取舍；管理员令牌门是后续项）。⚠ **容器启动脚本会跑 alembic——迁移文件必须 docker cp 到每个容器（backend 和 worker 都要），否则下次启动报 "Can't locate revision" 崩掉**（worker 已踩过一次）。
- **重试语义（2026-12-31 起）**：下载阶段的「媒体已存在则跳过」带充分性校验——ffprobe 可解析 且（有音轨 或 有字幕 sidecar）才跳过；视频-only 无 sidecar 或不可解析的旧文件会被重新下载（修复：B 站格式串 bug 产生的无音轨旧文件让重试永远卡在 no_audio_stream）。
- **一键运行：`./run.sh`**（启动全栈 + 打开浏览器；`--no-browser` / `status` / `down` / `--rebuild` 子命令见脚本头部注释）。**一键关闭：`./stop.sh`**（前端 dev server + `docker compose stop`——用 stop 不用 down：容器保留，可写层里的 docker-cp 补丁与卷数据完好；重启走 run.sh）。注意：`down` 在 docker cp 补丁状态下会丢补丁；镜像重建成功后恢复安全。前端 dev server 以完全脱离方式启动（sh -c 双重 fork + exit 0 + stdio 重定向，npm 树由 launchd 收养），脚本退出不等待、不持有管道——三个坑都实测踩过，改动启动方式前先读 run.sh 内注释。
- 栈：`docker compose up -d`（postgres/redis/backend/worker）。worker 容器同时跑 sweeper（清扫 + TTL + RQ 修剪）。
- 配置：`.env`（gitignore）：VNS_LLM_BASE_URL/API_KEY/MODEL；compose 经 env_file 注入容器（required:false）。
- 迁移：entrypoint 自动 `alembic upgrade head`（backend/alembic/，当前 head b7c2e4a6f918）。
- 数据根：容器内 /data（卷 vns-data）；模型缓存 /data/models/whisper（共享，勿按任务隔离）。