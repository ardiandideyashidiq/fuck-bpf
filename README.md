# Fuck-BPF

![Patches](https://img.shields.io/badge/Patches-78-brightgreen?logo=git)
![Kernel](https://img.shields.io/badge/Kernel-4.4%20|%204.9%20|%204.14%20|%204.19-green.svg)
![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)

`git am` patch series that relaxes Android 16/17 BPF and cgroup v2 requirements so devices on legacy kernels (`<= 4.19`) can boot.

## Install / Run

Clone this repo into the root of your AOSP tree, then run from the AOSP root with **`uv run`** or install globally with **`uv tool install`**:

```bash
# Run directly with uv
uv run --project fuck-bpf fuck-bpf --mb

# Or install as a CLI tool (run from AOSP root)
uv tool install ./fuck-bpf
fuck-bpf --mb
```

## Usage

| Command | Description |
|---|---|
| `fuck-bpf --mb` | Apply all patch series (skips already-applied diffs, resilient fallback strategies) |
| `fuck-bpf --dry-run` | Preview apply/skip/regeneration status without mutating repos |
| `fuck-bpf --verify` | Check target repos for clean worktrees and unfinished `git am` state |
| `fuck-bpf --cleanup` | **Destructive:** abort `git am`, reset patched repos to recorded base, clean untracked files |
| `fuck-bpf --log-format json` | Emit structured JSON logs for CI (`-v` verbose, `-q` warnings only) |

With `uv run`, replace `fuck-bpf` with `uv run --project fuck-bpf fuck-bpf`.

### Manual Application

```bash
cd <aosp-component>
git am <fuck-bpf>/<aosp-component>/*.patch
```

### Validation & Development

```bash
# Replay all series in temporary worktrees against a synced AOSP checkout
FUCK_BPF_SOURCE_ROOT=/path/to/aosp uv run python scripts/validate.py

# Tests & lint
uv run pytest
uv run ruff check
uv run ruff format --check
```

## Credits & License

- Derived from [techyminati/fuck-bpf](https://github.com/techyminati/fuck-bpf), [cawilliamson/treble_restlessos](https://github.com/cawilliamson/treble_restlessos), and original patch authors.
- Licensed under Apache License 2.0. Use at your own risk.
