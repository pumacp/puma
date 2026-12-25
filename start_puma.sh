#!/usr/bin/env bash
# start_puma.sh — provision and start PUMA on a clean machine.
# Requirements: docker, docker compose (v2), internet access.
# Usage: ./start_puma.sh [--profile auto|cpu-lite|cpu-standard|gpu-entry|gpu-mid|gpu-high]
#                        [--device auto|cpu|gpu]   # auto: the GPU if Docker can use it
#                        [--skip-models] [--skip-datasets] [--smoke-only]
#                        [--observability] [--verbose]
#                        [--native]   # macOS Mode B (Ollama with Metal, no Docker)
#
# --native is macOS-only and added in v2.6.0. It bootstraps a native Ollama
# server (Metal accelerated) and a Python venv with puma installed in
# editable mode, then exits without invoking docker. See docs/MACOS_NOTES.md.

set -euo pipefail

PROFILE="auto"
DEVICE="auto"
SKIP_MODELS=false
SKIP_DATASETS=false
SMOKE_ONLY=false
OBSERVABILITY=false
VERBOSE=false
NATIVE_MODE=false
START_TIME=$(date +%s)

while [[ $# -gt 0 ]]; do
    case "$1" in
        --profile)       PROFILE="$2"; shift 2 ;;
        --device)        DEVICE="${2:-}"; shift; [[ $# -gt 0 ]] && shift ;;
        --skip-models)   SKIP_MODELS=true; shift ;;
        --skip-datasets) SKIP_DATASETS=true; shift ;;
        --smoke-only)    SMOKE_ONLY=true; shift ;;
        --observability) OBSERVABILITY=true; shift ;;
        --verbose)       VERBOSE=true; set -x; shift ;;
        --native)        NATIVE_MODE=true; shift ;;
        *) echo "Unknown flag: $1"; exit 1 ;;
    esac
done

case "$DEVICE" in
    auto|cpu|gpu) ;;
    *) echo "[PUMA ERROR] --device must be auto, cpu or gpu."; exit 1 ;;
esac
if [[ "$NATIVE_MODE" == true && "$DEVICE" != "auto" ]]; then
    echo "[PUMA ERROR] --device only applies to Docker, not to --native."
    exit 1
fi

# ── Native macOS mode (Ollama + Metal, no Docker). Added in v2.6.0. ──
# Returns BEFORE the Docker-mode logic below. On Linux, exits with a
# clear error message. See docs/MACOS_NOTES.md for the operational
# differences between Mode A (Docker, CPU-only) and Mode B (native).
if [[ "$NATIVE_MODE" == true ]]; then
    if [[ "$(uname -s)" != "Darwin" ]]; then
        echo "[ERROR] --native mode is supported only on macOS in v2.6.0."
        echo "        On Linux, use the default Docker mode (no flag needed)."
        exit 1
    fi

    if [[ "$(uname -m)" != "arm64" ]]; then
        echo "[WARN] --native mode is designed for Apple Silicon (arm64)."
        echo "       Detected machine: $(uname -m). Continuing, but Metal"
        echo "       acceleration is not available on Intel Macs."
    fi

    echo "[INFO] Starting PUMA in macOS native mode (Ollama with Metal)"

    if ! command -v ollama >/dev/null 2>&1; then
        echo "[ERROR] Ollama is not installed natively."
        echo "        Install:   brew install ollama"
        echo "        Or visit:  https://ollama.com/download"
        exit 1
    fi

    if ! pgrep -f "ollama serve" >/dev/null 2>&1; then
        echo "[INFO] Starting Ollama server in background..."
        mkdir -p /tmp/puma_logs
        nohup ollama serve >/tmp/puma_logs/ollama_native.log 2>&1 &
        # Wait up to 30s for the server to accept connections
        for _i in $(seq 1 30); do
            if curl -sf http://localhost:11434/api/version >/dev/null 2>&1; then
                echo "[INFO] Ollama ready after ${_i}s"
                break
            fi
            sleep 1
        done
    else
        echo "[INFO] Ollama server already running"
    fi

    if ! curl -sf http://localhost:11434/api/version >/dev/null 2>&1; then
        echo "[ERROR] Ollama server did not respond at http://localhost:11434"
        echo "        Check log: /tmp/puma_logs/ollama_native.log"
        exit 1
    fi

    if [[ ! -d ".venv" ]]; then
        echo "[INFO] Creating Python venv at .venv ..."
        python3 -m venv .venv
    fi
    # shellcheck disable=SC1091
    source .venv/bin/activate

    if ! python -c "import puma" >/dev/null 2>&1; then
        echo "[INFO] Installing PUMA in editable mode (this may take a minute)..."
        pip install -q -e .
    fi

    export OLLAMA_HOST="http://localhost:11434"
    export PUMA_NATIVE_MODE=1

    echo ""
    echo "[OK] PUMA native mode ready."
    echo ""
    echo "  Verify detection:"
    echo "    puma preflight              # expects apple-silicon-* profile"
    echo "    puma list-ollama-models     # native Ollama models"
    echo ""
    echo "  Run a baseline:"
    echo "    puma run specs/runs/baseline_triage.yaml"
    echo "    puma validate-baseline"
    echo ""
    echo "  When done:"
    echo "    ./stop_puma_native.sh       # stops Ollama and prints next steps"
    echo ""
    exit 0
fi

LOGDIR="logs"
mkdir -p "$LOGDIR"
LOGFILE="$LOGDIR/startup_$(date +%Y%m%d_%H%M%S).log"

log()  { echo "[PUMA] $*" | tee -a "$LOGFILE"; }
die()  { echo "[PUMA ERROR] $*" | tee -a "$LOGFILE"; exit 1; }
warn() { echo "[PUMA WARN] $*" | tee -a "$LOGFILE"; }

log "============================================================"
log " PUMA v2.0.0 — Local LLM Benchmark"
log "============================================================"

# ── Step 1: Docker, and whether it can use the GPU ────────────────

command -v docker &>/dev/null || die "Docker is not installed. See https://docs.docker.com/get-docker/"
docker compose version &>/dev/null || die "Docker Compose v2 is required."
log "Step 1/6 — Docker OK ($(docker --version | head -1))"

NVIDIA_FILE="docker-compose.nvidia.yml"
export PUMA_GPU_NAME="" PUMA_GPU_VRAM_GB="" PUMA_GPU_BACKEND="none"
export PUMA_GPU_DRIVER="" PUMA_GPU_DEVICE=""

# Compose files without the GPU one. A COMPOSE_FILE set by the user is kept.
# .env is not a shell script: a value with spaces, such as the GPU name, cannot be sourced.
export COMPOSE_FILE="${COMPOSE_FILE:-$(sed -n 's/^COMPOSE_FILE=//p' .env 2>/dev/null | tail -1)}"
COMPOSE_FILE="${COMPOSE_FILE//:$NVIDIA_FILE/}"
case "$COMPOSE_FILE" in
    ""|docker-compose.yml|docker-compose.yml:docker-compose.override.yml)
        COMPOSE_FILE="docker-compose.yml"
        # Compose only reads this file on its own when COMPOSE_FILE is not set.
        [[ -f docker-compose.override.yml ]] && COMPOSE_FILE+=":docker-compose.override.yml" ;;
esac

# Start a real container with the GPU: CDI first, then the NVIDIA runtime.
docker_can_use_gpu() {
    local option
    for option in "cdi nvidia.com/gpu=all" "nvidia all"; do
        PUMA_GPU_DRIVER="${option% *}" PUMA_GPU_DEVICE="${option#* }"
        if COMPOSE_FILE="$COMPOSE_FILE:$NVIDIA_FILE" docker compose run --rm --no-deps -T \
                --entrypoint nvidia-smi puma_ollama -L </dev/null >>"$LOGFILE" 2>&1; then
            return 0
        fi
    done
    PUMA_GPU_DRIVER="" PUMA_GPU_DEVICE=""
    return 1
}

NO_GPU=""
if [[ "$DEVICE" != "cpu" ]]; then
    _GPU_LINE=$(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null | head -1 || true)
    if [[ -z "$_GPU_LINE" ]]; then
        NO_GPU="No NVIDIA GPU was found (nvidia-smi gives no answer)."
    else
        # The image is needed anyway; downloading it here keeps a network error
        # from being taken for a GPU that does not work.
        docker image inspect "$(docker compose config --images puma_ollama)" &>/dev/null \
            || docker compose pull puma_ollama 2>&1 | tee -a "$LOGFILE" \
            || die "The Ollama image could not be downloaded."
        if docker_can_use_gpu; then
            PUMA_GPU_NAME=$(echo "$_GPU_LINE" | cut -d',' -f1 | xargs)
            _VRAM_MIB=$(echo "$_GPU_LINE" | cut -d',' -f2 | tr -dc '0-9.')
            PUMA_GPU_VRAM_GB=$(python3 -c "print(round($_VRAM_MIB/1024, 1))" 2>/dev/null || echo "")
            PUMA_GPU_BACKEND="nvidia"
            COMPOSE_FILE+=":$NVIDIA_FILE"
        else
            NO_GPU="Docker cannot use the NVIDIA GPU of this computer. Install the NVIDIA Container Toolkit: https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html"
        fi
    fi
fi
if [[ "$DEVICE" == "gpu" && -n "$NO_GPU" ]]; then
    die "$NO_GPU Use --device auto to start with the CPU."
fi

# Kept in .env so that every later `docker compose` command uses the same device.
{
    grep -vE "^(PUMA_GPU_|COMPOSE_FILE=)" .env 2>/dev/null || true
    [[ "$COMPOSE_FILE" == "docker-compose.yml" ]] || echo "COMPOSE_FILE=$COMPOSE_FILE"
    echo "PUMA_GPU_NAME=$PUMA_GPU_NAME"
    echo "PUMA_GPU_VRAM_GB=$PUMA_GPU_VRAM_GB"
    echo "PUMA_GPU_BACKEND=$PUMA_GPU_BACKEND"
    echo "PUMA_GPU_DRIVER=$PUMA_GPU_DRIVER"
    echo "PUMA_GPU_DEVICE=$PUMA_GPU_DEVICE"
} > .env.tmp && mv .env.tmp .env

if [[ "$PUMA_GPU_BACKEND" == "nvidia" ]]; then
    DEVICE_USED="GPU: $PUMA_GPU_NAME ($PUMA_GPU_VRAM_GB GB)"
else
    DEVICE_USED="CPU"
    [[ -n "$NO_GPU" ]] && warn "$NO_GPU"
    [[ "$(uname -s)" == "Darwin" ]] && log "  Docker cannot use the GPU of a Mac; --native can."
fi
log "  Device: $DEVICE_USED"

# ── Step 2: Build image ───────────────────────────────────────────

log "Step 2/6 — Building puma_runner image..."
docker compose build puma_runner 2>&1 | tee -a "$LOGFILE"

# ── Step 3: Preflight ────────────────────────────────────────────

log "Step 3/6 — Preflight: hardware detection"
docker compose run --rm --no-deps puma_runner \
    puma preflight --profile "$PROFILE" 2>&1 | tee -a "$LOGFILE" || warn "Preflight reported warnings"

SELECTED_PROFILE="cpu-standard"
if [[ -f config/runtime_profile.yaml ]]; then
    SELECTED_PROFILE=$(python3 -c \
        "import yaml; d=yaml.safe_load(open('config/runtime_profile.yaml')); print(d.get('profile','cpu-standard'))" \
        2>/dev/null || echo "cpu-standard")
fi
log "  Selected profile: $SELECTED_PROFILE"

# ── Step 4: Start services ────────────────────────────────────────

log "Step 4/6 — Starting services (Ollama + dashboard)..."
docker compose up -d puma_ollama puma_dashboard 2>&1 | tee -a "$LOGFILE"

log "  Waiting for Ollama to be ready..."
for i in $(seq 1 30); do
    if docker compose exec puma_ollama ollama list &>/dev/null 2>&1; then
        log "  Ollama ready."
        break
    fi
    sleep 2
    [[ $i -eq 30 ]] && warn "Ollama did not respond after 60s — continuing."
done

# ── Step 5: Models ───────────────────────────────────────────────

if [[ "$SKIP_MODELS" == false ]]; then
    log "Step 5/6 — Pulling models for profile: $SELECTED_PROFILE"

    # Read models from catalog for selected profile
    MODELS=$(python3 -c "
import yaml, sys
try:
    d = yaml.safe_load(open('config/models_catalog.yaml'))
    models = [m['ollama_tag'] for m in d['models']
              if '$SELECTED_PROFILE' in m.get('profiles_compatible', [])]
    # Limit to 2 smallest models for cpu profiles
    print(' '.join(models[:2]))
except Exception as e:
    print('qwen2.5:3b', file=sys.stderr)
    print('qwen2.5:3b')
" 2>/dev/null || echo "qwen2.5:3b")

    for MODEL in $MODELS; do
        log "  Pulling $MODEL..."
        docker compose exec puma_ollama ollama pull "$MODEL" 2>&1 | tee -a "$LOGFILE" \
            || warn "Failed to pull $MODEL — skipping."
    done
else
    log "Step 5/6 — Skipping model downloads (--skip-models)"
fi

# ── Step 6: Datasets + DB schema ─────────────────────────────────

if [[ "$SKIP_DATASETS" == false ]]; then
    log "Step 6/6 — Verifying / downloading datasets..."
    if ! docker compose run --rm --no-deps puma_runner puma datasets verify \
            2>&1 | tee -a "$LOGFILE"; then
        log "  Dataset missing — preparing it from the local dump..."
        docker compose run --rm --no-deps puma_runner \
            python scripts/prepare_datasets.py 2>&1 | tee -a "$LOGFILE" \
            || warn "Dataset preparation failed — see data/README.md."
    fi
else
    log "Step 6/6 — Skipping dataset verification (--skip-datasets)"
fi

log "  Applying database schema..."
docker compose run --rm --no-deps puma_runner puma db migrate 2>&1 | tee -a "$LOGFILE"

# ── Optional smoke-only run ───────────────────────────────────────

if [[ "$SMOKE_ONLY" == true ]]; then
    log "Running dry-run smoke test..."
    docker compose run --rm --no-deps puma_runner \
        puma run specs/runs/smoke_triage.yaml --dry-run 2>&1 | tee -a "$LOGFILE" \
        && log "Smoke test PASSED" || die "Smoke test FAILED"
fi

# ── Optional observability overlay ────────────────────────────────

if [[ "$OBSERVABILITY" == true ]]; then
    if [[ -f docker/docker-compose.observability.yml ]]; then
        log "Starting observability services (Grafana)..."
        COMPOSE_FILE="$COMPOSE_FILE:docker/docker-compose.observability.yml" \
            docker compose up -d 2>&1 | tee -a "$LOGFILE"
    else
        warn "Observability overlay not found at docker/docker-compose.observability.yml"
    fi
fi

# ── Summary ──────────────────────────────────────────────────────

END_TIME=$(date +%s)
ELAPSED=$(( END_TIME - START_TIME ))

log ""
log "============================================================"
log " PUMA is ready (${ELAPSED}s elapsed)"
log "  Device    : $DEVICE_USED"
log "  Profile   : $SELECTED_PROFILE"
log "  Dashboard : http://localhost:8501"
log "  Ollama    : http://localhost:11434"
log ""
log "  Quick start:"
log "    docker compose run --rm puma_runner puma run specs/runs/smoke_triage.yaml"
log "    docker compose run --rm puma_runner puma report <run_id>"
log "    docker compose run --rm puma_runner puma compare <id1> <id2>"
log "  Log: $LOGFILE"
log "============================================================"
