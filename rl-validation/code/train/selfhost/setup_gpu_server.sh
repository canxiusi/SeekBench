#!/usr/bin/env bash
# 自建 GPU 机初始化：Ubuntu 22.04 + 已装 NVIDIA 驱动。幂等，可重复跑。
#
#   bash setup_gpu_server.sh                       # 默认模型 Qwen/Qwen3.6-35B-A3B，工作目录 ~/rl-verify
#   MODEL=Qwen/Qwen3.5-9B WORKDIR=$HOME/rl bash setup_gpu_server.sh
#   HF_ENDPOINT=https://hf-mirror.com bash setup_gpu_server.sh   # 国内下载模型走镜像
#
# 做的事：
#   1. 检查系统、GPU 型号/显存/数量、驱动支持的 CUDA 版本、磁盘
#   2. 装 uv
#   3. venv-art：openpipe-art[backend]==0.5.23（训练框架；LocalBackend 会自己拉起 vLLM）
#      安装命令照 ART 文档 docs/getting-started/installation-setup.mdx：
#        pip install --extra-index-url https://download.pytorch.org/whl/cu128 "openpipe-art[backend]"
#      CUDA 13 驱动用 [backend-cu130] + cu130 索引（同一文档）
#   4. venv-vllm：独立的 vLLM 0.25.1（与 ART 内置 vLLM runtime 同版本，见 ART vllm_runtime/pyproject.toml），
#      摸底阶段直接 `vllm serve` 基座模型用
#   5. 下载模型权重（hf download）
set -euo pipefail

MODEL="${MODEL:-Qwen/Qwen3.6-35B-A3B}"
WORKDIR="${WORKDIR:-$HOME/rl-verify}"
ART_VERSION="${ART_VERSION:-0.5.23}"
VLLM_VERSION="${VLLM_VERSION:-0.25.1}"
MIN_GPU_MEM_MIB="${MIN_GPU_MEM_MIB:-79000}"   # 80GB 卡 nvidia-smi 报 81559 MiB 左右
MIN_DISK_GB="${MIN_DISK_GB:-250}"             # 35B bf16 权重约 70GB + vLLM/torch 缓存 + LoRA 存档

say() { printf '\n==== %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

say "1/5 系统与 GPU 检查"
. /etc/os-release
echo "OS: $PRETTY_NAME"
[[ "$VERSION_ID" == "22.04" ]] || echo "WARN: 本脚本按 Ubuntu 22.04 写的，当前 $VERSION_ID，继续但请留意报错"
command -v nvidia-smi >/dev/null || die "没有 nvidia-smi：先装 NVIDIA 驱动"
nvidia-smi --query-gpu=index,name,memory.total,driver_version --format=csv,noheader
NGPU=$(nvidia-smi --query-gpu=index --format=csv,noheader | wc -l)
NBIG=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | awk -v m="$MIN_GPU_MEM_MIB" '$1>=m' | wc -l)
CUDA_DRV=$(nvidia-smi | sed -n 's/.*CUDA Version: \([0-9.]*\).*/\1/p' | head -1)
echo "GPU 数: $NGPU，其中显存 >= ${MIN_GPU_MEM_MIB}MiB 的: $NBIG；驱动支持 CUDA $CUDA_DRV"
(( NBIG >= 1 )) || die "没有 80GB 级别的卡"
CUDA_MAJOR=${CUDA_DRV%%.*}; CUDA_MINOR=${CUDA_DRV#*.}; CUDA_MINOR=${CUDA_MINOR%%.*}
if (( CUDA_MAJOR >= 13 )); then
  ART_EXTRA="backend-cu130"; TORCH_INDEX="https://download.pytorch.org/whl/cu130"
elif (( CUDA_MAJOR == 12 && CUDA_MINOR >= 8 )); then
  ART_EXTRA="backend"; TORCH_INDEX="https://download.pytorch.org/whl/cu128"
else
  die "驱动只支持 CUDA $CUDA_DRV；ART 的 torch 2.11 需要 cu128 及以上，先升级驱动（>= 570）"
fi
mkdir -p "$WORKDIR"
FREE_GB=$(df -BG --output=avail "$WORKDIR" | tail -1 | tr -dc 0-9)
echo "工作目录 $WORKDIR 剩余 ${FREE_GB}GB"
(( FREE_GB >= MIN_DISK_GB )) || die "磁盘不足 ${MIN_DISK_GB}GB"
for c in rsync ssh git; do command -v $c >/dev/null || { sudo apt-get update -y && sudo apt-get install -y rsync openssh-client git; break; }; done

say "2/5 安装 uv"
if ! command -v uv >/dev/null; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
uv --version

say "3/5 训练框架：openpipe-art[$ART_EXTRA]==$ART_VERSION"
cd "$WORKDIR"
[[ -d venv-art ]] || uv venv -p 3.12 venv-art
VIRTUAL_ENV="$WORKDIR/venv-art" uv pip install --extra-index-url "$TORCH_INDEX" \
  "openpipe-art[$ART_EXTRA]==$ART_VERSION" matplotlib
"$WORKDIR/venv-art/bin/python" -c "import art, torch; print('art ok; torch', torch.__version__, 'cuda', torch.cuda.is_available(), torch.cuda.device_count())"
# ART 的 vLLM 跑在它自己的运行时环境里（vllm_runtime/，首次启动时物化到 /tmp/art-cache）。
# 提前准备、避免第一步训练时卡在下载编译。TODO(开卡确认)：文档把这条写在 Megatron 小节，LocalBackend 是否同样适用待实测。
"$WORKDIR/venv-art/bin/art" runtime prepare || echo "WARN: art runtime prepare 失败/不适用，首次 register 时 ART 会自行准备"

say "4/5 独立 vLLM $VLLM_VERSION（摸底用）"
[[ -d venv-vllm ]] || uv venv -p 3.12 venv-vllm
VIRTUAL_ENV="$WORKDIR/venv-vllm" uv pip install "vllm==$VLLM_VERSION" --torch-backend=auto
"$WORKDIR/venv-vllm/bin/vllm" --version

say "5/5 下载模型 $MODEL"
export HF_HOME="${HF_HOME:-$WORKDIR/hf-cache}"
VIRTUAL_ENV="$WORKDIR/venv-art" uv pip install -q "huggingface_hub[cli]"
"$WORKDIR/venv-art/bin/hf" download "$MODEL" --exclude "*.pth" "original/*"
du -sh "$HF_HOME" || true

cat <<EOF

完成。接下来（详见 rl-validation/code/README.md「自建 GPU：ART」）：
  export HF_HOME=$HF_HOME
  # 摸底：起基座模型（参数照 Qwen3.6 模型卡；TP = 卡数）
  $WORKDIR/venv-vllm/bin/vllm serve $MODEL --port 8000 --tensor-parallel-size $NBIG --max-model-len 262144 \\
      --reasoning-parser qwen3 --enable-auto-tool-choice --tool-call-parser qwen3_coder
  # 训练：
  $WORKDIR/venv-art/bin/python train/selfhost/train_art.py --run-dir runs/art-lite ...
EOF
