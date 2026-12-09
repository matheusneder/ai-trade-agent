"""The lab's pinned Freqtrade image and candles for the lab tests, which skip without them."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LAB = ROOT / "lab" / "freqtrade"


def pinned_image() -> str:
    match = re.search(r"image:\s*(\S+)", (LAB / "docker-compose.yml").read_text(encoding="utf-8"))
    assert match is not None
    return match.group(1)


def data_dir() -> Path:
    return Path(os.environ.get("LAB_DATA_DIR", LAB / "user_data" / "data" / "binance"))


def docker() -> str:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker is not available")
    return docker


def require_image() -> None:
    image = subprocess.run(  # noqa: S603 - fixed arguments, the image comes from the repository
        [docker(), "image", "inspect", pinned_image()], capture_output=True, check=False
    )
    if image.returncode != 0:
        pytest.skip("the pinned Freqtrade image is not pulled")
