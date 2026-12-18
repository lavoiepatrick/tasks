# project-tasks (`task`)

Cross-platform Python task runner (**Linux, macOS, Windows**) for CMake projects, binary staging, static analysis/coverage, and Docker container deployment.

## Requirements

- **Python >= 3.10**
- **PyPI Dependencies** (see [`pyproject.toml`](pyproject.toml)):
  - `psutil>=5.9` — cross-platform physical RAM detection for compile/link concurrency limits
  - `pyyaml>=6.0` — YAML parsing for `container` task definitions
  - `questionary>=2.0` — interactive arrow-key menus (automatically falls back to numbered `input()` if unavailable)

## Installation

### Option 1: Install as a package (Linux, macOS, Windows)

```bash
pip install -e /path/to/tasks
```

This installs the `task` CLI entrypoint globally (including `task.exe` on Windows) and works from any project directory. You can also run `python -m tasks` directly.

### Option 2: Symlink launcher (Linux / macOS)

```bash
ln -s /path/to/tasks/task ~/.local/bin/task
task --install-completion   # optional bash autocompletion
```

## Project Setup

1. Make `tasks` available in your project (e.g. `git submodule add https://github.com/lavoiepatrick/tasks.git tasks`, `pip install -e`, or symlinking `ln -s /path/to/tasks MyProject/tasks`).
2. Copy `tasks/_example.py` to `MyProject/tasks.py` (`chmod +x MyProject/tasks.py`) and customize only what differs from the defaults:

```python
#!/usr/bin/env python3
from pathlib import Path
import subprocess

# Auto-initialize the tasks submodule if the repo was cloned without --recursive
_root = Path(__file__).resolve().parent
if (_root / ".git").exists() and not (_root / "tasks" / "__init__.py").exists():
    subprocess.run(["git", "submodule", "update", "--init", "--", "tasks"], cwd=_root, check=True)

import tasks.cmake
import tasks.stage
import tasks.analysis
import tasks.container

project_name = "MyProject"
default_module = "cmake"
supported_variants = ["ibkr"]

def build_variant_ibkr():
    from tasks._core import ctx
    ctx.cmake_args = list(ctx.get("cmake_args", [])) + ["-DENABLE_TWSAPI=ON"]

# Allow running ./tasks.py directly as a CLI (e.g. ./tasks.py build --all)
if __name__ == "__main__":
    tasks.main()
```

You can then run tasks directly with `./tasks.py <command>` (or `task <command>` if installed globally / on `PATH`).

## Common Commands

```bash
task                              # interactive task/target picker
task --help                       # list all discovered tasks
task build                        # configure + build default target (or interactive picker)
task build --all                  # build all discovered targets
task build RelWithDebInfo --all   # build specific CMake build type
task build --jobs 8 --all         # override parallel compile jobs
task build-ibkr --all             # build a project-defined variant
task test                         # run CTest
task stage                        # stage binaries/scripts to staging_dir
task format                       # run clang-format
task coverage --no-browser        # generate code coverage report
task container build              # build Docker image from task-docker.yaml
task container deploy server prod # deploy Docker compose bundle over SSH
```

## Memory-Safe Parallel Builds

`tasks.cmake` uses `psutil` to cap default compile jobs (`min(cpu_count // 2, mem_gb // 10)`) and automatically configures Ninja link pools (`-DCMAKE_JOB_POOLS=link=<N>` and `-DCMAKE_JOB_POOL_LINK=link`, where `N` scales with physical RAM up to 3) to prevent out-of-memory spikes when linking large C++ binaries.

## License

MIT — see [LICENSE](LICENSE).
