import os
import shutil
import subprocess
from pathlib import Path


def test_supervised_obs_wrapper_exits_after_one_failure(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("dirname", "rm"):
        (bin_dir / name).symlink_to(shutil.which(name))
    runner = bin_dir / "xvfb-run"
    runner.write_text("#!/bin/sh\nexit 42\n")
    runner.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "PATH": str(bin_dir), "HOME": str(home)}
    script = Path(__file__).parents[1] / "bin" / "obs.sh"
    result = subprocess.run(
        ["/bin/bash", str(script), "--once"],
        env=env,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 42
