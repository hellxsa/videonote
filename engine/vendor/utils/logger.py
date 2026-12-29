"""Logger factory — NEUTRALIZED for the site engine.

Upstream (VideoNote-MCP app/utils/logger.py) resolved a log directory from
VIDEONOTE_DATA_DIR (or CWD) at first get_logger() call, created it, and
attached a RotatingFileHandler writing app.log. That violates the engine
contract (docs/CONTRACTS.md: importing engine.* must not create files or
read global env config). The site's backend owns logging (RQ worker captures
stdout/stderr), so the vendored factory now returns a plain stdlib logger
with a stderr console handler only — no env reads, no file handlers, no
directory creation, no module-level mutable state beyond the handler object.

Everything else (formatter, propagate=False, INFO level) matches upstream.
"""
import logging
import sys

# 日志格式（与上游一致）
formatter = logging.Formatter(
    fmt="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)

# 控制台输出走 stderr：stdout 留给业务结果/JSON-RPC，绝不能被日志污染。
console_handler = logging.StreamHandler(sys.stderr)
console_handler.setFormatter(formatter)


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        logger.addHandler(console_handler)
        logger.propagate = False
    return logger