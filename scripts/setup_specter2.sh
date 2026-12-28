#!/bin/bash
# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
# 装本地 SPECTER2（lx rank 用）。会下载（PyPI 的 torch 等，Linux 上 torch 来自 download.pytorch.org，HF 模型约 440 MB）：跑之前要用户批准。
# 做的事：
#   1. 建独立的 venv，所有依赖都装在里面，不碰系统环境。
#      numpy<2：Intel Mac 上 torch 最高到 2.2.2，它不认 numpy 2。
#      Linux 上 torch 从 PyTorch 官方的 CPU 源装：向量只用 CPU 算，PyPI 的默认版会多下约 2.5 GB 用不到的 GPU 库。
#   2. 下载钉死版本的 specter2_base（配置、分词器取 main；权重取 HF 转好的 safetensors，main 只有 .bin）
#      和 allenai/specter2 的 proximity adapter，核 sha256。
#   3. adapter 只有 pytorch_adapter.bin。可信靠第 2 步的 sha256；再加一道辅助检查：先用 pickletools 静态检查只引用 _rebuild_tensor_v2、FloatStorage、OrderedDict，
#      再转存成 adapter.safetensors（torch<2.6 时新版 transformers 拒绝加载 .bin，CVE-2025-32434）。
#   4. adapter 检查：固定文本的向量对得上参考值、关掉 adapter 后明显不同。
# 环境变量：LX_SPECTER2_HOME 安装目录（默认 ~/.cache/lit-expand/specter2，在 skill 目录之外）；
#           LX_SPECTER2_BASE_PY 用来建 venv 的 Python（默认 PATH 里的 python3，要 3.9–3.12）。
# 重跑安全：venv 已有、Python 版本也没变就不重建；文件重新下载会命中 HF 缓存。
set -euo pipefail
HOME_DIR="${LX_SPECTER2_HOME:-$HOME/.cache/lit-expand/specter2}"
HOME_DIR="${HOME_DIR/#\~/$HOME}"  # 带引号写的 ~ 也展开，和两个 Python 脚本一致
BASE_PY="${LX_SPECTER2_BASE_PY:-python3}"
HERE="$(cd "$(dirname "$0")" && pwd)"

"$BASE_PY" -I -c 'import sys; sys.exit(not (3, 9) <= sys.version_info[:2] <= (3, 12))' || {
    echo "$BASE_PY 不能用，或版本不在 3.9–3.12；用 LX_SPECTER2_BASE_PY 指定别的 Python" >&2; exit 1; }
mkdir -p "$HOME_DIR"
# 已有 venv 的 Python 版本和这次指定的不同（例如换了 LX_SPECTER2_BASE_PY 重跑）就重建；
# 没有 pip 也重建：Debian、Ubuntu 没装 python3-venv 时，第一次会留下半个 venv
pyver() { "$1" -I -c 'import sys; print(sys.version_info[:2])' 2>/dev/null || true; }
if [ ! -x "$HOME_DIR/venv/bin/pip" ] || [ "$(pyver "$HOME_DIR/venv/bin/python")" != "$(pyver "$BASE_PY")" ]; then
    "$BASE_PY" -I -m venv --clear "$HOME_DIR/venv" || {
        echo "建不了 venv。Debian、Ubuntu 要先装系统包 python3-venv（sudo apt install python3-venv），再重跑" >&2; exit 1; }
fi
if [ "$(uname -s)" = Linux ]; then
    "$HOME_DIR/venv/bin/pip" install --only-binary=:all: --index-url https://download.pytorch.org/whl/cpu "torch>=2.2" "numpy<2"
fi
"$HOME_DIR/venv/bin/pip" install --only-binary=:all: "torch>=2.2" "numpy<2" "safetensors" "huggingface_hub<1" \
    "adapters==1.3.0" "transformers==4.57.6" "tokenizers==0.22.2"
"$HOME_DIR/venv/bin/python" "$HERE/specter2_embed.py" fetch "$HOME_DIR"
env -u LX_SPECTER2_BASE -u LX_SPECTER2_ADAPTER LX_SPECTER2_HOME="$HOME_DIR" "$HOME_DIR/venv/bin/python" "$HERE/specter2_embed.py" check
echo "SPECTER2 装好了：${HOME_DIR}（lx rank 默认用 $HOME_DIR/venv/bin/python；换位置时设 LX_SPECTER2_HOME 或 LX_SPECTER2_PY）"
