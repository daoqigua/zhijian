"""pix2tex 常驻进程: 从 stdin 读图片路径, 从 stdout 回一行 LaTeX。

单独成文件是因为 pix2tex 只装在 ocr venv 里, 主环境 import 不到;
用子进程 + 管道把重模型常驻起来, 免得每条公式都重新加载一次权重。
"""
import os
import sys

os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
os.environ.setdefault("no_cuda", "1")

import logging            # noqa: E402

logging.getLogger().setLevel(logging.FATAL)

from PIL import Image      # noqa: E402
from pix2tex.cli import LatexOCR   # noqa: E402

model = LatexOCR()

for line in sys.stdin:
    path = line.strip()
    if not path:
        continue
    if path == "!quit":
        break
    try:
        img = Image.open(path).convert("RGB")
        tex = model(img)
        sys.stdout.write((tex or "").strip() + "\n")
    except Exception:
        sys.stdout.write("!\n")
    sys.stdout.flush()
