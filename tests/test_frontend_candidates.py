"""Run the candidate-comparison regressions from the Python suite."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_frontend_candidates():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; run the frontend tests where it is")
    suite = Path(__file__).resolve().parent / "frontend" / "candidates.test.js"
    result = subprocess.run([node, "--test", str(suite)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "# fail 0" in result.stdout
