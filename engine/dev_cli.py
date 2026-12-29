"""Developer CLI — exercise the engine facades without the backend.

Builds an explicit ``JobConfig`` from CLI arguments (never from env) and
calls the facades; prints a JSON summary on stdout.

Usage::

    uv run python -m engine.dev_cli download   --url URL        --out-dir DIR [--proxy URL]
    uv run python -m engine.dev_cli transcribe --file MEDIA     --out-dir DIR
        [--transcriber faster-whisper|groq] [--whisper-model tiny] [--device auto|cpu|cuda]
        [--language zh] [--subtitle-json PATH] [--groq-api-key KEY] [--groq-model MODEL]
    uv run python -m engine.dev_cli frames     --file MEDIA     --out-dir DIR
        [--max-frames 30] [--interval 6]

``--out-dir`` is the job directory: ``raw/`` and ``gen/`` are created under
it (mirrors data/jobs/<job_id>/).
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from engine.config import GroqConfig, JobConfig
from engine.download import fetch_url
from engine.frames import extract
from engine.transcribe import transcribe


def _build_config(args) -> JobConfig:
    kwargs = {}
    if getattr(args, "proxy", None):
        kwargs["proxy_url"] = args.proxy
    if getattr(args, "model_dir", None):
        kwargs["model_dir"] = Path(args.model_dir)
    if getattr(args, "transcriber", None):
        kwargs["transcriber"] = args.transcriber
    if getattr(args, "whisper_model", None):
        kwargs["whisper_model"] = args.whisper_model
    if getattr(args, "device", None):
        kwargs["whisper_device"] = args.device
    if getattr(args, "language", None):
        kwargs["language"] = args.language
    if getattr(args, "max_frames", None) is not None:
        kwargs["max_frames"] = args.max_frames
    if getattr(args, "interval", None) is not None:
        kwargs["frame_interval_s"] = args.interval
    if getattr(args, "groq_api_key", None):
        kwargs["groq"] = GroqConfig(
            api_key=args.groq_api_key,
            model=getattr(args, "groq_model", None) or "whisper-large-v3",
        )
    return JobConfig(job_dir=Path(args.out_dir), **kwargs)


def cmd_download(args) -> int:
    cfg = _build_config(args)
    result = fetch_url(args.url, cfg)
    print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
    return 0


def cmd_transcribe(args) -> int:
    cfg = _build_config(args)
    if cfg.transcriber == "groq" and cfg.groq is None:
        print("error: --transcriber groq 需要 --groq-api-key", file=sys.stderr)
        return 2
    if args.subtitle_json:
        from engine.download import DownloadResult

        source = DownloadResult(
            file_path=args.file,
            platform="local",
            title=Path(args.file).stem,
            duration_s=None,
            subtitles_path=args.subtitle_json,
        )
    else:
        source = args.file
    result = transcribe(cfg, source)
    print(json.dumps({
        "language": result.language,
        "segments": len(result.segments),
        "full_text_preview": result.full_text[:200],
        "artifacts": {
            name: str(cfg.gen_dir / name)
            for name in ("transcript.json", "transcript.srt", "transcript.vtt")
        },
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_frames(args) -> int:
    cfg = _build_config(args)
    frames = extract(cfg, args.file)
    print(json.dumps({
        "count": len(frames),
        "frames": [str(p) for p in frames],
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="engine.dev_cli", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_dl = sub.add_parser("download", help="fetch a URL/local path into raw/")
    p_dl.add_argument("--url", required=True)
    p_dl.add_argument("--out-dir", required=True)
    p_dl.add_argument("--proxy", default=None)
    p_dl.set_defaults(func=cmd_download)

    p_tr = sub.add_parser("transcribe", help="transcribe a media file or sidecar")
    p_tr.add_argument("--file", required=True)
    p_tr.add_argument("--out-dir", required=True)
    p_tr.add_argument("--transcriber", choices=["faster-whisper", "groq"],
                      default="faster-whisper")
    p_tr.add_argument("--whisper-model", default="small")
    p_tr.add_argument("--device", default="auto", choices=["auto", "cpu", "cuda", "mps"])
    p_tr.add_argument("--language", default=None)
    p_tr.add_argument("--subtitle-json", default=None,
                      help="platform subtitle sidecar JSON (subtitle-first)")
    p_tr.add_argument("--groq-api-key", default=None)
    p_tr.add_argument("--groq-model", default=None)
    p_tr.add_argument("--proxy", default=None)
    p_tr.add_argument("--model-dir", default=None,
                      help="shared whisper model cache root (default: <out-dir>/models)")
    p_tr.set_defaults(func=cmd_transcribe)

    p_fr = sub.add_parser("frames", help="extract frames into gen/frames/")
    p_fr.add_argument("--file", required=True)
    p_fr.add_argument("--out-dir", required=True)
    p_fr.add_argument("--max-frames", type=int, default=30)
    p_fr.add_argument("--interval", type=int, default=6)
    p_fr.set_defaults(func=cmd_frames)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
