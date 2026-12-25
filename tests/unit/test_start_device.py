"""``start_puma.sh --device`` starts PUMA with the GPU only when Docker can use it."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).parents[2]
NVIDIA = "docker-compose.nvidia.yml"

# Writes every call with its Compose files; "sees" the GPU with the driver in $GPU_DRIVER_OK.
DOCKER = """#!/bin/bash
echo "$COMPOSE_FILE|$PUMA_GPU_BACKEND|$*" >> "$CALLS"
if [[ "$*" == *nvidia-smi* ]]; then [[ "$PUMA_GPU_DRIVER" == "$GPU_DRIVER_OK" ]]; fi
"""
NVIDIA_SMI = """#!/bin/bash
[[ -n "$HOST_GPU" ]] && echo "$HOST_GPU"
"""


@pytest.fixture
def start(tmp_path: Path):
    """Run the script in ``tmp_path`` with a simulated Docker and graphics card."""
    for name in ("start_puma.sh", "docker-compose.yml", NVIDIA):
        shutil.copy(REPO / name, tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("docker", DOCKER), ("nvidia-smi", NVIDIA_SMI)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)

    def run(*options: str, gpu: str = "", driver_ok: str = "none"):
        calls = tmp_path / "calls.txt"
        calls.write_text("")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PUMA_", "COMPOSE_"))}
        env |= {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "CALLS": str(calls),
            "HOST_GPU": gpu,
            "GPU_DRIVER_OK": driver_ok,
        }
        result = subprocess.run(
            ["bash", "start_puma.sh", "--skip-models", "--skip-datasets", *options],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        up = [c.split("|") for c in calls.read_text().splitlines() if "|compose up" in c]
        env_file = tmp_path / ".env"
        lines = env_file.read_text().splitlines() if env_file.exists() else []
        return result, up, dict(line.split("=", 1) for line in lines if "=" in line)

    return run


GPU = "NVIDIA GeForce RTX 2060, 6144 MiB"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("option", "gpu", "driver_ok", "expected"),
    [
        ("auto", GPU, "cdi", "cdi"),
        ("auto", GPU, "nvidia", "nvidia"),
        ("auto", GPU, "none", None),
        ("auto", "", "none", None),
        ("gpu", GPU, "cdi", "cdi"),
        ("cpu", GPU, "cdi", None),
    ],
)
def test_device_that_is_used(start, option, gpu, driver_ok, expected) -> None:
    result, up, env = start("--device", option, gpu=gpu, driver_ok=driver_ok)
    assert result.returncode == 0, result.stdout + result.stderr
    ((files, backend, _),) = up
    if expected is None:
        assert (files, backend) == ("docker-compose.yml", "none")
        assert "COMPOSE_FILE" not in env
        assert (env["PUMA_GPU_NAME"], env["PUMA_GPU_BACKEND"]) == ("", "none")
        assert "Device: CPU" in result.stdout
    else:
        assert (files, backend) == (f"docker-compose.yml:{NVIDIA}", "nvidia")
        assert env["COMPOSE_FILE"] == f"docker-compose.yml:{NVIDIA}"
        assert env["PUMA_GPU_DRIVER"] == expected
        assert "Device: GPU: NVIDIA GeForce RTX 2060 (6.0 GB)" in result.stdout


@pytest.mark.unit
@pytest.mark.parametrize(("gpu", "reason"), [("", "No NVIDIA GPU"), (GPU, "Docker cannot use")])
def test_gpu_mode_does_not_start_without_a_gpu(start, gpu, reason) -> None:
    result, up, env = start("--device", "gpu", gpu=gpu)
    assert result.returncode == 1
    assert reason in result.stdout
    assert "--device auto" in result.stdout
    assert (up, env) == ([], {})


@pytest.mark.unit
def test_auto_says_why_it_uses_the_cpu(start) -> None:
    assert "Container Toolkit" in start(gpu=GPU)[0].stdout


@pytest.mark.unit
def test_changing_device_keeps_the_rest_of_env(start, tmp_path) -> None:
    (tmp_path / ".env").write_text(
        "LLM_MODEL=qwen2.5:3b\nCOMPOSE_FILE=docker-compose.yml:mine.yml\n"
    )
    for option in ("gpu", "gpu", "cpu"):
        _, up, env = start("--device", option, gpu=GPU, driver_ok="cdi")
        expected = "docker-compose.yml:mine.yml" + (f":{NVIDIA}" if option == "gpu" else "")
        assert up[0][0] == env["COMPOSE_FILE"] == expected
        assert env["LLM_MODEL"] == "qwen2.5:3b"


@pytest.mark.unit
def test_override_file_is_still_used(start, tmp_path) -> None:
    (tmp_path / "docker-compose.override.yml").write_text("services: {}\n")
    _, up, _ = start(gpu=GPU, driver_ok="cdi")
    assert up[0][0] == f"docker-compose.yml:docker-compose.override.yml:{NVIDIA}"
    (tmp_path / "docker-compose.override.yml").unlink()
    _, up, _ = start(gpu=GPU, driver_ok="cdi")
    assert up[0][0] == f"docker-compose.yml:{NVIDIA}"


@pytest.mark.unit
@pytest.mark.parametrize(
    "options", [("--device", "tpu"), ("--device",), ("--native", "--device", "cpu")]
)
def test_wrong_options_are_refused(start, options) -> None:
    result, up, env = start(*options)
    assert result.returncode == 1
    assert "--device" in result.stdout
    assert (up, env) == ([], {})


@pytest.mark.unit
def test_only_the_nvidia_file_asks_for_a_gpu() -> None:
    base = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]
    assert not [name for name, service in base.items() if "deploy" in service]
    assert set(yaml.safe_load((REPO / NVIDIA).read_text())["services"]) == {
        "puma_ollama",
        "puma_runner",
    }
