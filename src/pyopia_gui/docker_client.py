# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Nimmo Smith Technologies Limited

import asyncio
import codecs
import csv
import importlib  # noqa: F401 used by resolve_pipeline_class, exec()-ed from a string below - see its comment
import itertools
import json
import os
import platform
import re
import secrets
import subprocess
import tomllib
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.error import URLError

import tomli_w

# See docs/decisions/0008-2026-09-08-use-official-pyopia-image.md.
_OFFICIAL_REPO = "sintef/pyopia"
PYOPIA_IMAGE = os.environ.get("PYOPIA_GUI_DOCKER_IMAGE", f"ghcr.io/{_OFFICIAL_REPO}:latest")


def image_for_version(version: str | None) -> str:
    """The image reference to use for a specific PyOPIA `version`, or the default if None.

    Ignores `version` entirely when PYOPIA_GUI_DOCKER_IMAGE is set - a manual override
    already names a complete image:tag (possibly a different registry entirely), and
    shouldn't be second-guessed here.

    PyOPIA's own `__version__` (and the version this reads back from a project's stats
    file) is bare, e.g. "2.17.0", but its published image tags are "v"-prefixed to match
    its git tags - the "v" is added back on here.
    """
    override = os.environ.get("PYOPIA_GUI_DOCKER_IMAGE")
    if override is not None:
        return override
    if not version:
        return PYOPIA_IMAGE
    if version in NST_BUILDS:
        return NST_BUILDS[version]
    return f"ghcr.io/{_OFFICIAL_REPO}:v{version}"


# The pyopia-nst builds: PyOPIA plus changes of its own (for example to hologram focusing, so its
# hologram sizes and counts differ from the upstream releases). Each is pinned by tag and digest so
# a re-pushed tag can't change what runs; its four-part version is what a project's stats file
# records, which is how image_for_version finds the image again. The digests are of the
# multi-platform index, so Docker pulls the amd64 or arm64 image to suit the machine. Builds
# stay listed after they are superseded, so a project keeps the one that processed it;
# NST_VERSION is the one offered to new projects, and bumping it is a GUI release.
NST_BUILDS = {
    "2.20.0.6": (
        "ghcr.io/nimmo-smith-technologies/pyopia-nst:2.20.0.6"
        "@sha256:64a18d2d8af42f34cd3c916a81f29e75cbbf4a65ef9564a85abaed6eaf48c1e7"
    ),
    "2.20.0.7": (
        "ghcr.io/nimmo-smith-technologies/pyopia-nst:2.20.0.7"
        "@sha256:92f953071fe6d2d1351e62cfa4618fdb0ddbd6a2b302180e70a6e15da4fa87c7"
    ),
}
NST_VERSION = "2.20.0.7"
NST_IMAGE = NST_BUILDS[NST_VERSION]


# PyOPIA 2.18.0 added `process --progress-file`, `summary-stats`, `make-montage-scaled`, and
# `init-project --instrument holo --example-data` - older images don't have them.
MIN_RECENT_CLI_VERSION = "2.18.0"


def image_version(image: str) -> str | None:
    """The bare PyOPIA version an image reference pins (`...:v2.17.0` -> "2.17.0"), or None
    for a floating tag like `:latest`, or anything else that isn't a version."""
    tag = image.partition("@")[0].rpartition(":")[2]
    try:
        _version_tuple(tag)
    except ValueError:
        return None
    return tag.lstrip("vV")


def supports_recent_cli(version: str | None) -> bool:
    """Whether a PyOPIA `version` has the commands/options added in MIN_RECENT_CLI_VERSION.

    An unknown version (None - `:latest`, or a custom image) is assumed to be current, so
    only a version that's positively known to be older is treated as lacking them.
    """
    return version is None or _version_tuple(version) >= _version_tuple(MIN_RECENT_CLI_VERSION)


class DockerStatus(Enum):
    NOT_INSTALLED = "not_installed"
    NOT_RUNNING = "not_running"
    AVAILABLE = "available"


def _no_console_kwargs() -> dict:
    """Extra subprocess kwargs that stop a console window flashing on Windows.

    The packaged app (native_app.py) is windowed - it has no console of its own -
    so by default Windows allocates a brand new console window for every console
    subprocess (docker.exe) it spawns, flashing on screen for each invocation.
    CREATE_NO_WINDOW is Windows-only (doesn't exist in the subprocess module on
    other platforms), so this is only returned there.
    """
    if platform.system() == "Windows":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def check_docker() -> DockerStatus:
    """Check whether the `docker` CLI is installed and its daemon is reachable."""
    try:
        result = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            # Generous on purpose: a short timeout can misreport NOT_RUNNING on a
            # Windows machine with flaky WSL2 networking even while Docker Desktop
            # itself reports "Engine running".
            timeout=15,
            **_no_console_kwargs(),
        )
    except FileNotFoundError:
        return DockerStatus.NOT_INSTALLED
    except subprocess.TimeoutExpired:
        return DockerStatus.NOT_RUNNING
    return DockerStatus.AVAILABLE if result.returncode == 0 else DockerStatus.NOT_RUNNING


_LINUX_INSTALL_STEPS = """\
Docker isn't installed. Open a terminal and run:

```
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
```

Then run `newgrp docker` (or reboot - a plain log out/in doesn't always pick up the new
group membership), and click **Recheck**.\
"""

_MACOS_INSTALL_STEPS = """\
Docker isn't installed. Download and install Docker Desktop for Mac using the button
below, open it once, then click **Recheck**.\
"""

_WINDOWS_INSTALL_STEPS = """\
Docker isn't installed. Download and install Docker Desktop for Windows using the
button below - it will guide you through enabling WSL2 if needed - then click
**Recheck**.\
"""

_FALLBACK_INSTALL_STEPS = """\
Docker isn't installed. Use the button below for install instructions for your
platform, then click **Recheck**.\
"""

DOCKER_DESKTOP_URL = "https://www.docker.com/products/docker-desktop/"
DOCKER_GET_STARTED_URL = "https://docs.docker.com/get-docker/"

_LINUX_NOT_RUNNING_STEPS = """\
Docker is installed but isn't reachable. If you just installed it, your user's `docker`
group membership may not have taken effect yet - a plain log out/in doesn't always do it,
so run this in a terminal instead:

```
newgrp docker
```

(or just reboot). Otherwise, start Docker with:

```
sudo systemctl start docker
```

Then click **Recheck**.\
"""

_DESKTOP_NOT_RUNNING_STEPS = """\
Docker is installed but isn't running. Open Docker Desktop and wait for it to finish
starting, then click **Recheck**.\
"""


def setup_guidance(status: DockerStatus) -> str:
    """Plain-language, platform-specific markdown guidance for a non-AVAILABLE Docker status."""
    os_name = platform.system()  # 'Linux', 'Darwin', 'Windows'

    if status == DockerStatus.NOT_INSTALLED:
        if os_name == "Linux":
            return _LINUX_INSTALL_STEPS
        if os_name == "Darwin":
            return _MACOS_INSTALL_STEPS
        if os_name == "Windows":
            return _WINDOWS_INSTALL_STEPS
        return _FALLBACK_INSTALL_STEPS

    if status == DockerStatus.NOT_RUNNING:
        return _LINUX_NOT_RUNNING_STEPS if os_name == "Linux" else _DESKTOP_NOT_RUNNING_STEPS

    return ""


def setup_guidance_url(status: DockerStatus) -> str | None:
    """The install/download URL relevant to `status`, or None if there isn't one.

    Kept separate from `setup_guidance()`'s text rather than embedded as a markdown
    link: in the native (packaged) app, clicking a link navigates the app's own
    embedded window away to that page, with no back button to return from. The
    caller should instead wire this to opening the OS's actual default browser.
    """
    if status != DockerStatus.NOT_INSTALLED:
        return None
    os_name = platform.system()
    if os_name == "Linux":
        return None  # install is a terminal command here, not a webpage
    if os_name in ("Darwin", "Windows"):
        return DOCKER_DESKTOP_URL
    return DOCKER_GET_STARTED_URL


_CONTAINER_WORKDIR = "/workspace"


def _volume_args(directory: Path) -> list[str]:
    """Mount `directory` into the container at a fixed path, and set it as the working dir.

    The container side is always /workspace, regardless of host OS - not the host's
    own path. Containers are Linux regardless of host OS, so a Windows host path
    (e.g. C:\\Users\\...) isn't a valid path *inside* the container at all. A fixed
    path works identically on every host and keeps relative paths in config.toml
    (e.g. "images/*.silc") resolving correctly, since PyOPIA resolves them against
    its own working directory.
    """
    resolved = str(directory.resolve())
    return ["-v", f"{resolved}:{_CONTAINER_WORKDIR}", "-w", _CONTAINER_WORKDIR]


# PyOPIA's console logging (Rich) wraps every line to the terminal width, and a container with no
# terminal reports 80 columns - so each log record shows as three or four short lines. Tell it
# the log panel is wider.
_CONSOLE_COLUMNS = 140


def _console_args() -> list[str]:
    """Environment for a container whose output is shown in the log panel (see _CONSOLE_COLUMNS)."""
    return ["-e", f"COLUMNS={_CONSOLE_COLUMNS}"]


def _user_args() -> list[str]:
    """Match the container process to the host user, so output files aren't root-owned.

    os.getuid()/getgid() don't exist on Windows - Docker Desktop there has no
    equivalent host-UID concept, so there's nothing to pass.
    """
    if not hasattr(os, "getuid"):
        return []
    return ["--user", f"{os.getuid()}:{os.getgid()}"]


def init_project_command(
    parent_dir: Path, project_name: str, image: str = PYOPIA_IMAGE, instrument: str = "silcam"
) -> list[str]:
    """Build the command to create a new example PyOPIA project named `project_name` under `parent_dir`.

    `--instrument` is only passed for a non-silcam instrument (PyOPIA's own default), so the
    default silcam command is unchanged and still works against older images.
    """
    command = [
        "docker",
        "run",
        "--rm",
        *_volume_args(parent_dir),
        *_console_args(),
        image,
        "init-project",
        project_name,
        "--example-data",
    ]
    if instrument != "silcam":
        command += ["--instrument", instrument]
    return command


def generate_config_command(
    project_dir: Path,
    instrument: str,
    raw_files: str,
    model_path: str,
    outfolder: str,
    output_prefix: str,
    image: str = PYOPIA_IMAGE,
) -> list[str]:
    """Build the command to write a fresh default `<instrument>-config.toml` into `project_dir`.

    Writes alongside any existing config, not over it - the caller is responsible for
    replacing the project's real config file with this output, after confirming with the
    user (this drops any hand-added keys, e.g. `project_metadata_file`, that `init-project`
    layers on top of `generate-config`'s own bare output).
    """
    return [
        "docker",
        "run",
        "--rm",
        *_user_args(),
        *_volume_args(project_dir),
        *_console_args(),
        image,
        "generate-config",
        instrument,
        raw_files,
        model_path,
        outfolder,
        output_prefix,
    ]


PROGRESS_FILENAME = ".pyopia_gui_progress.json"


def new_container_name() -> str:
    """A unique name for a container pyopia-gui starts, so it can be found (and stopped) later."""
    return f"pyopia-gui-{secrets.token_hex(4)}"


def container_is_running(name: str) -> bool:
    """Whether a Docker container called exactly `name` is running right now."""
    try:
        result = subprocess.run(
            ["docker", "ps", "--quiet", "--filter", f"name=^{name}$"],
            capture_output=True,
            text=True,
            timeout=15,
            **_no_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def container_name_in(command: list[str]) -> str | None:
    """The `--name` a `docker run` command gives its container, if any."""
    try:
        return command[command.index("--name") + 1]
    except (ValueError, IndexError):
        return None


def stop_container(name: str, grace_seconds: int = 2) -> bool:
    """Stop the running container called `name`, killing it after `grace_seconds`.

    Killing the `docker run` command alone does not stop its container - it carries on
    writing into the mounted folder. Returns whether Docker reported it stopped (False if
    it had already finished, or Docker couldn't be reached).
    """
    try:
        result = subprocess.run(
            ["docker", "stop", "--time", str(grace_seconds), name],
            capture_output=True,
            timeout=60,
            **_no_console_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


@dataclass(frozen=True)
class DockerLimits:
    """The CPUs and memory (in bytes) Docker itself reports it has - on Docker Desktop that's
    the virtual machine's allocation, not the whole computer's."""

    cpus: int
    memory_bytes: int


def docker_limits() -> DockerLimits | None:
    """What Docker reports for its CPUs and memory, or None if it can't be read."""
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}"],
            capture_output=True,
            timeout=15,
            text=True,
            **_no_console_kwargs(),
        )
        cpus, memory_bytes = result.stdout.split()
        limits = DockerLimits(int(cpus), int(memory_bytes))
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None
    return limits if result.returncode == 0 and limits.cpus > 0 and limits.memory_bytes > 0 else None


# A processing container may use this share of Docker's CPUs and memory, so a run that
# outgrows its allowance can't take the rest of the machine down with it.
_LIMIT_SHARE = 0.8
# Each processor is a separate worker process holding its own images in memory - about 5 GB
# measured on the holographic example data, rounded up for headroom.
_MEMORY_PER_PROCESSOR_BYTES = 6 * 1024**3


def max_processors(limits: DockerLimits) -> int:
    """The most processors (see `process_command`'s `num_chunks`) `limits` can run at once:
    two CPUs are left free, and each processor needs `_MEMORY_PER_PROCESSOR_BYTES` of the
    memory share a processing container is allowed. Never less than 1."""
    by_memory = int(_LIMIT_SHARE * limits.memory_bytes // _MEMORY_PER_PROCESSOR_BYTES)
    return max(1, min(limits.cpus - 2, by_memory))


def max_chunks_for_files(file_count: int) -> int:
    """The most processors (chunks) PyOPIA's `process` accepts for `file_count` raw files - it
    refuses more than half the number of files. Never less than 1."""
    return max(1, file_count // 2)


def _limit_args(limits: DockerLimits | None) -> list[str]:
    """`docker run` flags capping a container at `_LIMIT_SHARE` of `limits`, with no swap so
    running out of memory ends the container rather than slowing the whole machine."""
    if limits is None:
        return []
    memory = str(int(_LIMIT_SHARE * limits.memory_bytes))
    return ["--cpus", str(max(1, int(_LIMIT_SHARE * limits.cpus))), "--memory", memory, "--memory-swap", memory]


def process_command(
    project_dir: Path,
    config_filename: str = "config.toml",
    image: str = PYOPIA_IMAGE,
    num_chunks: int = 1,
    strategy: str = "block",
    progress_file: str | None = None,
    container_name: str | None = None,
    limits: DockerLimits | None = None,
) -> list[str]:
    """Build the command to run PyOPIA processing against `config_filename` inside `project_dir`.

    `num_chunks`/`strategy` map directly to PyOPIA's own `process --num-chunks`/`--strategy`
    (split the dataset into that many chunks and process them in parallel via
    `multiprocessing` - unaffected by running inside Docker, since multiprocessing within
    one container works the same as on the host). Only appended when `num_chunks` asks for
    more than one chunk, so the default call is byte-for-byte what it always was.

    `progress_file` maps to `process --progress-file` (PyOPIA 2.18.0+, see
    `supports_recent_cli`): a path, relative to `project_dir`, PyOPIA keeps updated with how
    many images it has processed - read back via `read_progress`.

    `container_name` names the container (`docker run --name`) so a run can be recognised as
    still going, and stopped, from outside.

    `limits` (see `docker_limits`) caps the container's CPUs and memory - see `_limit_args`.
    """
    command = [
        "docker",
        "run",
        "--rm",
        *(["--name", container_name] if container_name else []),
        *_limit_args(limits),
        *_user_args(),
        *_volume_args(project_dir),
        *_console_args(),
        image,
        "process",
        config_filename,
    ]
    if num_chunks > 1:
        command += ["--num-chunks", str(num_chunks), "--strategy", strategy]
    if progress_file is not None:
        command += ["--progress-file", progress_file]
    return command


def _progress_paths(project_dir: Path, num_chunks: int) -> list[Path]:
    # With more than one chunk, PyOPIA writes one `<progress_file>.chunk<N>` per chunk
    # instead of a single shared file.
    if num_chunks <= 1:
        return [project_dir / PROGRESS_FILENAME]
    return [project_dir / f"{PROGRESS_FILENAME}.chunk{c}" for c in range(num_chunks)]


def read_progress(project_dir: Path, num_chunks: int = 1) -> tuple[int, int] | None:
    """(images processed, images in total) from PyOPIA's `--progress-file` output, summed
    across chunks, or None until every chunk has reported at least once (or if a file can't
    be read right now - it's rewritten after every image, so just try again shortly).
    """
    processed = total = 0
    for path in _progress_paths(project_dir, num_chunks):
        try:
            data = json.loads(path.read_text())
            processed += int(data["processed"])
            total += int(data["total"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return processed, total


def clear_progress_files(project_dir: Path, num_chunks: int = 1) -> None:
    """Remove any progress file(s) (and PyOPIA's in-flight `.tmp` copy of each) left by a
    previous run, so stale numbers are never mistaken for the current run's."""
    for path in _progress_paths(project_dir, num_chunks):
        path.unlink(missing_ok=True)
        path.with_name(path.name + ".tmp").unlink(missing_ok=True)


def progress_text(processed: int, total: int, elapsed_seconds: float, already_done: int = 0) -> str:
    """A status line like "Processing image 12 of 50 (24%) - about 3 min remaining".

    The estimate extrapolates the pace of the images done since timing began: `already_done`
    is how many were complete at that point and `elapsed_seconds` the time since (see
    `warmup_images` for where to start). It's only shown once a few images have been timed.
    """
    text = f"Processing image {processed} of {total} ({round(100 * processed / total) if total else 0}%)"
    timed = processed - already_done
    if timed >= 3 and processed < total:
        seconds = elapsed_seconds * (total - processed) / timed
        minutes = round(seconds / 60)
        if seconds < 60:
            remaining = f"{int(seconds)} sec"
        elif minutes < 60:
            remaining = f"{minutes} min"
        else:
            remaining = f"{minutes // 60} h {minutes % 60} min"
        text += f" - about {remaining} remaining"
    return text


def merge_mfdata_command(
    project_dir: Path, config_filename: str = "config.toml", image: str = PYOPIA_IMAGE
) -> list[str]:
    """Build the command to merge per-image STATS.nc files into the single combined file.

    `process` writes one -STATS.nc file per input image; make-montage needs the single
    combined file this produces. The folder to merge is the directory part of the
    project's own `steps.output.output_datafile`, so this works for any project's config,
    not just ones created via `init-project`.
    """
    path_to_data = os.path.dirname(_output_datafile(project_dir, config_filename)) or "."
    return [
        "docker",
        "run",
        "--rm",
        *_user_args(),
        *_volume_args(project_dir),
        *_console_args(),
        image,
        "merge-mfdata",
        path_to_data,
    ]


# Runs inside the project's PyOPIA image and does what `pyopia make-montage` does, but passes
# PyOPIA's montage functions the options the command doesn't offer (canvas size, particle count,
# contrast) - the same functions, with the same arguments, in every supported PyOPIA version.
# PyOPIA warns "N of M particles could not be placed" through `logging`, so logging is switched on
# for warnings, which puts that line in the log panel where `skipped_particles` reads it.
_MAKE_MONTAGE_SCRIPT = r"""
import json, logging, sys
import matplotlib.pyplot as plt
import pyopia.io, pyopia.plotting, pyopia.statistics

logging.basicConfig(level=logging.WARNING, format="%(message)s")
stats_path, output_path, options = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])

xstats = pyopia.io.load_stats(stats_path)
config = pyopia.io.steps_from_xstats(xstats)
if options["filter"]:
    name, low, high = options["filter"]
    xstats = xstats.where((xstats[name] <= high) & (xstats[name] >= low))
pixel_size = config["general"]["pixel_size"]
roidir = config["steps"]["statextract"]["export_outputpath"]
if options["scaled"]:
    montage = pyopia.statistics.make_montage_scaled(
        xstats.to_pandas(), pixel_size, roidir,
        msize=options["msize"], rel_scale=options["rel_scale"], eyecandy=options["enhance"],
    )
else:
    montage = pyopia.statistics.make_montage(
        xstats.to_pandas(), pixel_size, roidir,
        auto_scaler=options["particles"], msize=options["msize"], eyecandy=options["enhance"],
    )
pyopia.plotting.montage_plot(montage, pixel_size)
plt.savefig(output_path, dpi=300, bbox_inches="tight")
"""


def make_montage_command(
    project_dir: Path,
    stats_filename: str,
    image: str = PYOPIA_IMAGE,
    output_filename: str = "montage.png",
    *,
    scaled: bool = False,
    msize: int = 1024,
    particles: int = 500,
    rel_scale: float = 1.0,
    enhance: bool = False,
    filter_variable: tuple[str, float, float] | None = None,
) -> list[str]:
    """Build the command to create a montage from a processed STATS.nc file, written to
    `output_filename` inside `project_dir` (the container can only write within its mounted folder).

    By default particles are subsampled (`particles` of them) into a square canvas of `msize`
    pixels. With `scaled`, every particle is attempted, largest first, inside a circle: `rel_scale`
    (0-1) is the fraction of the canvas area it covers - set it proportional to relative sample
    size when comparing several montages, so packed density stays a fair comparison. `enhance`
    raises the contrast of the particles. `filter_variable` is an (aux-data column, min, max)
    restriction (see `aux_data_columns`), applied in memory with no separate filtered STATS.nc.
    """
    options = {
        "scaled": scaled,
        "msize": msize,
        "particles": particles,
        "rel_scale": rel_scale,
        "enhance": enhance,
        "filter": filter_variable,
    }
    return [
        "docker",
        "run",
        "--rm",
        *_user_args(),
        "--entrypoint",
        "python",
        *_volume_args(project_dir),
        *_console_args(),
        image,
        "-c",
        _MAKE_MONTAGE_SCRIPT,
        f"{_CONTAINER_WORKDIR}/{stats_filename}",
        output_filename,
        json.dumps(options),
    ]


_SKIPPED_PARTICLES = re.compile(r"(\d+) of (\d+) particles could not be placed")


def skipped_particles(output_lines: list[str]) -> tuple[int, int] | None:
    """(skipped, total) from PyOPIA's warning, when building a scaled montage, that some particles didn't fit
    in the canvas, or None if it didn't give one (PyOPIA only warns when some were skipped)."""
    # Whitespace is collapsed so the match still works if the console wrapped the line.
    match = _SKIPPED_PARTICLES.search(" ".join(" ".join(output_lines).split()))
    return (int(match.group(1)), int(match.group(2))) if match else None


def export_to_ecotaxa_command(
    project_dir: Path,
    stats_filename: str,
    export_filename: str,
    image: str = PYOPIA_IMAGE,
    filter_variable: tuple[str, float, float] | None = None,
) -> list[str]:
    """Build the command to bundle particle ROI images and stats into an
    EcoTaxa-compatible zip (see PyOPIA's own `export-to-ecotaxa`), for import into
    https://ecotaxa.obs-vlfr.fr/. `export_filename` is written inside `project_dir`
    (the container can only write within its mounted volume). `filter_variable`
    restricts the export the same way `make_montage_command`'s own filter does.
    """
    command = [
        "docker",
        "run",
        "--rm",
        *_user_args(),
        *_volume_args(project_dir),
        *_console_args(),
        image,
        "export-to-ecotaxa",
        stats_filename,
        export_filename,
    ]
    if filter_variable is not None:
        name, low, high = filter_variable
        command += ["--filter-variable", name, str(low), str(high)]
    return command


def _load_config(project_dir: Path, config_filename: str) -> dict:
    """Parse the project's config file. A file PyOPIA itself couldn't read (a byte-order mark,
    or an encoding other than UTF-8) raises `tomllib.TOMLDecodeError` with an explanation, like
    any other unreadable config, so every caller's existing handling covers it.
    """
    raw = (project_dir / config_filename).read_bytes()
    if raw.startswith(codecs.BOM_UTF8):
        raise tomllib.TOMLDecodeError(
            "the file starts with a byte-order mark (some Windows editors add one), which PyOPIA can't read - "
            "re-save it as UTF-8 without BOM"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise tomllib.TOMLDecodeError(
            "the file isn't saved as UTF-8 (an accented character from a Windows editor is the usual cause) - "
            "re-save it as UTF-8"
        ) from None
    return tomllib.loads(text)


def load_config(project_dir: Path, config_filename: str = "config.toml") -> dict:
    """The project's parsed config.toml as a plain dict - the public counterpart to `write_config`."""
    return _load_config(project_dir, config_filename)


def write_config(project_dir: Path, config: dict, config_filename: str = "config.toml") -> None:
    """Write `config` back to the project's config file, overwriting whatever's there.

    Serialised first and swapped in with `os.replace`, so a value TOML can't hold, a full
    disk or a crash leaves the existing file untouched rather than empty.
    """
    path = project_dir / config_filename
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(tomli_w.dumps(config), encoding="utf-8", newline="\n")
    os.replace(temp_path, path)


def write_size_distribution_csv(csv_path: str, dias, number_distribution) -> None:
    """Write the Results tab's size-distribution bins/counts to a CSV file."""
    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["diameter_um", "particle_count"])
        writer.writerows(zip(dias, number_distribution, strict=True))


def set_step_enabled(config: dict, step_name: str, *, enabled: bool) -> dict:
    """Move `step_name` between config's `steps` and `steps_disabled` tables.

    PyOPIA's `Pipeline` only ever reads `config["steps"]`, so a step under
    `steps_disabled` is invisible to a real run while still being kept around
    for the Configuration tab to show and re-enable later.

    Returns a new dict (doesn't mutate `config`). A no-op copy if `step_name`
    isn't present in the table it would be moved from.
    """
    new_config = json.loads(json.dumps(config))
    source_key = "steps_disabled" if enabled else "steps"
    dest_key = "steps" if enabled else "steps_disabled"
    source = new_config.get(source_key)
    if not isinstance(source, dict) or step_name not in source:
        return new_config
    new_config.setdefault(dest_key, {})[step_name] = source.pop(step_name)
    return new_config


def _output_datafile(project_dir: Path, config_filename: str) -> str:
    """The `steps.output.output_datafile` prefix from the project's config, e.g. "processed/demo"."""
    return _load_config(project_dir, config_filename)["steps"]["output"]["output_datafile"]


def pixel_size(project_dir: Path, config_filename: str = "config.toml") -> float:
    """The `general.pixel_size` (microns per pixel) from the project's config.

    Needed to convert the raw pixel measurements in a project's stats file into real-world
    units (see `summarize_stats`) - the same config key PyOPIA's own CLI reads for montage
    and plotting (`config["general"]["pixel_size"]` in pyopia/cli.py).
    """
    return _load_config(project_dir, config_filename)["general"]["pixel_size"]


def stats_filename(project_dir: Path, config_filename: str = "config.toml") -> str:
    """The path to the merged STATS.nc file `merge-mfdata` will produce, relative to the project dir."""
    return f"{_output_datafile(project_dir, config_filename)}-STATS.nc"


def output_directory(project_dir: Path, config_filename: str = "config.toml") -> Path:
    """The real folder `steps.output.output_datafile` writes into, e.g. `processed/`
    for `output_datafile = "processed/demo"` - the same directory `merge_mfdata_command`
    already computes (`os.path.dirname`), exposed here as a real `Path` for callers that
    need to act on the folder itself (e.g. clearing stale output before a fresh run).
    """
    return project_dir / (os.path.dirname(_output_datafile(project_dir, config_filename)) or ".")


def aux_data_columns(project_dir: Path, config_filename: str = "config.toml") -> list[str]:
    """The aux-data variable names (e.g. `["depth", "temperature"]`) declared in this
    project's own `steps.output.auxillary_data_file`, if configured - PyOPIA
    interpolates these onto each detected particle's timestamp and writes them as
    extra columns in the stats file (see `pyopia.auxillarydata.AuxillaryData`'s own
    format: two comment lines, then units/descriptions/names, one column per line -
    the names row is what's read here, "time" excluded since that's the join key,
    not a filterable variable).

    Returns [] if no aux-data file is configured, or its header can't be read.
    """
    try:
        config = _load_config(project_dir, config_filename)
        aux_path = config["steps"]["output"]["auxillary_data_file"]
    except (KeyError, TypeError, OSError, tomllib.TOMLDecodeError):
        return []
    try:
        with (project_dir / aux_path).open() as f:
            names_line = next(itertools.islice(f, 4, 5))
    except (OSError, StopIteration):
        return []
    return [name.strip() for name in names_line.strip().split(",") if name.strip() and name.strip() != "time"]


def output_uses_append(project_dir: Path, config_filename: str = "config.toml") -> bool:
    """Whether the project's output step writes directly into one combined -STATS.nc
    file (`append = true`, `pyopia.io.StatsToDisc`'s own default) rather than one file
    per raw image (`append = false`).

    `merge-mfdata` is only meaningful in the `append = false` case - with
    `append = true` there's nothing to merge, and PyOPIA's own `merge-mfdata`
    raises `ZeroDivisionError` on a folder with no per-image files. Callers
    should skip the merge step entirely when this returns True.
    Defaults to True (matching `StatsToDisc.__init__`) if the `append` key
    isn't set, or the config/step can't be read at all.
    """
    try:
        output_step = _load_config(project_dir, config_filename)["steps"]["output"]
    except (KeyError, TypeError, OSError, tomllib.TOMLDecodeError):
        return True
    return bool(output_step.get("append", True))


def classifier_problem(config: dict) -> str | None:
    """A plain-language explanation if an enabled classifier step has no `model_path`, else None.

    `pyopia.classify.Classify` loads its model when it's constructed, so without a path every
    processing worker fails at start-up.
    """
    steps = config.get("steps")
    if not isinstance(steps, dict):
        return None
    for name, step in steps.items():
        if isinstance(step, dict) and step.get("pipeline_class") == "pyopia.classify.Classify":
            if not step.get("model_path"):
                return (
                    f"The {name} step has no model_path. Set it on the Configuration tab, or switch the "
                    "step off there if you don't want particles classified."
                )
    return None


_CENTRED_BACKGROUND_CLASS = "pyopia.background.CorrectBackgroundCentred"


def centred_background_problem(config: dict, num_chunks: int) -> str | None:
    """A plain-language explanation if the centred-background step is enabled and more than one
    processor is chosen, else None.

    With `--num-chunks N` each chunk gets extra background files, so that step would write
    statistics for them again in every chunk.
    """
    steps = config.get("steps")
    if num_chunks <= 1 or not isinstance(steps, dict):
        return None
    for name, step in steps.items():
        if isinstance(step, dict) and step.get("pipeline_class") == _CENTRED_BACKGROUND_CLASS:
            return (
                f"The {name} step (centred background) only works with one processor. Set processors to 1, "
                "or switch the step off on the Configuration tab."
            )
    return None


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.lstrip("vV").split("."))


# Read the Docs only builds `latest` and `stable` (the newest release), not one per version.
PYOPIA_DOCS_URL = "https://pyopia.readthedocs.io/en/stable"


def docs_url(pipeline_class: str) -> str | None:
    """The documentation page for a PyOPIA pipeline class, or None for a class that isn't
    part of PyOPIA (e.g. one a user wrote themselves), which has no page there."""
    if not pipeline_class.startswith("pyopia."):
        return None
    return f"{PYOPIA_DOCS_URL}/api.html#{pipeline_class}"


def docs_version_note(pinned: str | None, newest: str | None) -> str | None:
    """A warning that the documentation (see `docs_url`) describes the newest release when a
    project is pinned to an older one, or None if they match or either isn't known."""
    if not pinned or not newest or _version_tuple(pinned) >= _version_tuple(newest):
        return None
    return (
        f"The documentation describes the latest PyOPIA release (v{newest}); this project uses "
        f"v{pinned}, so some options may differ."
    )


def nearest_available_version(pinned: str, available: list[str]) -> str:
    """The smallest of `available` that's at least `pinned`, or the newest if none qualify.

    Used when a project's pinned version is no longer published (e.g. it only ever
    existed on a mirror image that's since been retired) - picks the closest real
    replacement rather than jumping straight to the newest unrelated release.
    `available` is assumed non-empty and newest-first, as returned by
    `list_available_versions()`.
    """
    pinned_tuple = _version_tuple(pinned)
    candidates = [v for v in available if _version_tuple(v) >= pinned_tuple]
    return min(candidates, key=_version_tuple) if candidates else available[0]


def list_available_versions(timeout: float = 5.0) -> list[str]:
    """Published PyOPIA versions on the official image, newest first (e.g. ["2.17.0", "2.0.3"]).

    Returned bare (no "v" prefix), matching PyOPIA's own `__version__` - the registry's
    tags are "v"-prefixed (e.g. "v2.17.0"); see `image_for_version()`.

    Best-effort only: any failure (offline, registry error, unexpected response) returns an
    empty list rather than raising, so callers can fall back to the default image instead.
    Uses the registry's anonymous token flow directly (the same one `docker pull` itself
    uses for a public image) rather than the `docker` CLI, since there's no `docker
    images ls-remote` equivalent - listing what's on a registry needs the registry API.
    """
    try:
        token_request = urllib.request.Request(f"https://ghcr.io/token?scope=repository:{_OFFICIAL_REPO}:pull")
        with urllib.request.urlopen(token_request, timeout=timeout) as response:  # noqa: S310 fixed https:// URL above
            token = json.load(response)["token"]
        tags_request = urllib.request.Request(
            f"https://ghcr.io/v2/{_OFFICIAL_REPO}/tags/list", headers={"Authorization": f"Bearer {token}"}
        )
        with urllib.request.urlopen(tags_request, timeout=timeout) as response:  # noqa: S310 fixed https:// URL above
            tags = json.load(response)["tags"]
    except (URLError, OSError, ValueError, KeyError):
        return []
    versions = []
    for tag in tags:
        try:
            version_tuple = _version_tuple(tag)
        except ValueError:
            continue  # not a version tag (e.g. "latest", "main") - skip it
        versions.append((version_tuple, tag.lstrip("vV")))
    versions.sort(reverse=True)
    return [tag for _, tag in versions]


@dataclass
class StatsSummary:
    particle_count: int
    images_with_particles: int
    d50_microns: float
    dias: Sequence[float]
    number_distribution: Sequence[float]


class StatsSummaryError(Exception):
    """Summary statistics couldn't be computed - the message says why, in plain language."""


# Runs inside the image, using PyOPIA's own `summary_from_stats` (the function behind its
# `summary-stats` command) rather than a local copy of it. Run as a script instead of that
# CLI command so an aux-data filter can be applied first, which the command can't do yet.
_SUMMARIZE_STATS_SCRIPT = """
import json, sys
import pyopia.io
import pyopia.statistics

stats_path, pixel_size, aux_filter = sys.argv[1], float(sys.argv[2]), json.loads(sys.argv[3])
stats = pyopia.io.load_stats(stats_path).to_pandas()
if aux_filter is not None:
    column, low, high = aux_filter
    stats = stats[stats[column].between(low, high)]
print(json.dumps(pyopia.statistics.summary_from_stats(stats, pixel_size)))
"""


def summarize_stats(
    project_dir: Path,
    stats_filename: str,
    pixel_size: float,
    aux_filter: tuple[str, float, float] | None = None,
    image: str = PYOPIA_IMAGE,
) -> StatsSummary:
    """The Results tab's summary statistics (particle count, d50, size distribution) for the
    project's `-STATS.nc` file, computed by PyOPIA itself inside `image` (2.18.0+, see
    `supports_recent_cli`).

    `aux_filter` is an optional (aux column name, min, max) restriction, as for
    `make_montage_command`'s `filter_variable`. Raises `StatsSummaryError` if the container
    can't be run or the file can't be summarised.
    """
    command = [
        "docker",
        "run",
        "--rm",
        "--entrypoint",
        "python",
        *_volume_args(project_dir),
        image,
        "-c",
        _SUMMARIZE_STATS_SCRIPT,
        f"{_CONTAINER_WORKDIR}/{stats_filename}",
        str(pixel_size),
        json.dumps(aux_filter),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=120, text=True, **_no_console_kwargs())
    except (subprocess.TimeoutExpired, OSError) as e:
        raise StatsSummaryError(str(e)) from e
    if result.returncode != 0:
        error_lines = [line for line in result.stderr.splitlines() if line.strip()]
        raise StatsSummaryError(error_lines[-1].strip() if error_lines else "PyOPIA exited with an error")
    try:
        payload = json.loads([line for line in result.stdout.splitlines() if line.startswith("{")][-1])
        return StatsSummary(
            particle_count=payload["particle_count"],
            images_with_particles=payload["images_with_particles"],
            d50_microns=payload["d50_microns"],
            dias=payload["dias"],
            number_distribution=payload["number_distribution"],
        )
    except (IndexError, ValueError, KeyError) as e:
        raise StatsSummaryError("PyOPIA returned output pyopia-gui couldn't read") from e


def read_pinned_version(project_dir: Path, config_filename: str = "config.toml") -> str | None:
    """The PyOPIA version already recorded in this project's own stats file, if any exists.

    PyOPIA writes its own version into every stats file it produces
    (`xstats.attrs["PyOPIA_version"]` in pyopia/io.py) - reading it back from there, rather
    than pyopia-gui keeping its own separate record, ties a project's pinned version to what
    actually produced its real output data. Returns None if there's no stats file yet (a new
    or not-yet-processed project) or if it can't be read for any reason.
    """
    try:
        relative_stats_path = stats_filename(project_dir, config_filename)
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError):
        return None
    if not (project_dir / relative_stats_path).is_file():
        return None
    command = [
        "docker",
        "run",
        "--rm",
        # The image's own ENTRYPOINT is ["pyopia"] - override it for this one call, since
        # we need to run python directly, not pass "python" to pyopia as a subcommand name.
        "--entrypoint",
        "python",
        *_volume_args(project_dir),
        PYOPIA_IMAGE,
        "-c",
        "import sys, xarray; print(xarray.open_dataset(sys.argv[1]).attrs['PyOPIA_version'])",
        f"{_CONTAINER_WORKDIR}/{relative_stats_path}",
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=30, text=True, **_no_console_kwargs())
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


# resolve_pipeline_class, parse_numpydoc_params, and docstring_summary are defined from
# literal source strings below, not as plain `def` + `inspect.getsource()` to embed them
# into the Docker-side scripts further down - inspect.getsource() can't read a function's
# source from inside a PyInstaller-frozen executable (no real .py text ships inside a
# compiled build), confirmed by a real frozen build crashing on startup with "OSError:
# could not get source code" the instant this module was imported. exec()-ing the string
# here still gives a real, directly unit-testable function - what's tested is exactly
# what gets shipped into the container.
_RESOLVE_PIPELINE_CLASS_SRC = r'''
def resolve_pipeline_class(pipeline_class: str):
    """Import and return the class a `pipeline_class` dotted path (e.g.
    'pyopia.process.Segment') names.

    Same resolution PyOPIA's own `pipeline.py` uses internally to load a step's class.
    """
    classname = pipeline_class.rsplit(".", 1)[-1]
    modulename = pipeline_class.rsplit(".", 1)[0]
    return getattr(importlib.import_module(modulename), classname)
'''
exec(_RESOLVE_PIPELINE_CLASS_SRC)  # noqa: S102 - see comment above


_PARSE_NUMPYDOC_PARAMS_SRC = r'''
def parse_numpydoc_params(doc):
    """Pull {param_name: description} out of a numpydoc-style docstring's "Parameters" section.

    numpydoc sections look like "Heading\n----...\n" - find every such heading, then take
    the lines between the "Parameters" heading and whichever heading comes next (usually
    "Returns").
    """
    if not doc:
        return {}
    lines = doc.splitlines()
    headers = [
        (lines[i].strip(), i)
        for i in range(len(lines) - 1)
        if lines[i].strip() and lines[i + 1].strip() and set(lines[i + 1].strip()) == {"-"}
    ]
    start = end = None
    for idx, (name, i) in enumerate(headers):
        if name == "Parameters":
            start = i + 2
            end = headers[idx + 1][1] if idx + 1 < len(headers) else len(lines)
            break
    if start is None:
        return {}
    params = {}
    current = None
    desc = []
    for line in lines[start:end]:
        if line.strip() and not line[:1].isspace():
            if current:
                params[current] = " ".join(desc).strip()
            current, desc = line.strip().split(":", 1)[0].split()[0], []
        elif current and line.strip():
            desc.append(line.strip())
    if current:
        params[current] = " ".join(desc).strip()
    return params
'''
exec(_PARSE_NUMPYDOC_PARAMS_SRC)  # noqa: S102 - see comment above


_DOCSTRING_SUMMARY_SRC = r'''
def docstring_summary(doc):
    """The introductory paragraph of a numpydoc-style docstring, before any
    "Parameters"/"Returns" section. Strips Sphinx cross-reference markup
    (`:class:`x``, `:func:`x``) down to the bare name, since that's meant for
    rendered docs, not a plain label in the Configuration tab.
    """
    if not doc:
        return ""
    paragraph = []
    for line in doc.splitlines():
        if not line.strip():
            break
        paragraph.append(line.strip())
    return re.sub(r":\w+:`([^`]+)`", r"\1", " ".join(paragraph))
'''
exec(_DOCSTRING_SUMMARY_SRC)  # noqa: S102 - see comment above


# Runs inside the project's own pinned PyOPIA image, so the parameter schema it reports
# always matches the exact version actually processing this project - no local copy of
# PyOPIA's step classes to keep in sync.
# Everything below `parse_numpydoc_params` has to be stdlib-only: this only has whatever's
# already installed in PyOPIA's own image to work with, not pyopia-gui's own dependencies.
# The only step the Configuration tab lets you switch to another class: PyOPIA's background
# correction has real alternatives in one module (accurate / centred / none). Other steps are
# consecutive stages of one pipeline, so the classes next to each other in a module aren't
# interchangeable - there's no way to tell which are from PyOPIA itself.
SWITCHABLE_STEPS = ("correctbackground",)

_INTROSPECT_STEPS_SCRIPT = f"""
import importlib, inspect, json, re, sys, tomllib

{_RESOLVE_PIPELINE_CLASS_SRC}

{_PARSE_NUMPYDOC_PARAMS_SRC}

{_DOCSTRING_SUMMARY_SRC}

def jsonable(value):
    try:
        json.dumps(value)
    except TypeError:
        return str(value)
    return value

def introspect_step(pipeline_class, step):
    try:
        cls = resolve_pipeline_class(pipeline_class)
        doc = inspect.getdoc(cls)
        descriptions = parse_numpydoc_params(doc)
        summary = docstring_summary(doc)
        fields = []
        for name, param in inspect.signature(cls.__init__).parameters.items():
            if name == "self" or param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            has_default = param.default is not inspect.Parameter.empty
            fields.append({{
                "name": name,
                "current_value": jsonable(step.get(name)),
                "has_default": has_default,
                "default": jsonable(param.default) if has_default else None,
                "description": descriptions.get(name, ""),
            }})
        return {{"pipeline_class": pipeline_class, "summary": summary, "fields": fields}}
    except Exception as e:
        return {{"pipeline_class": pipeline_class, "error": f"{{type(e).__name__}}: {{e}}"}}

with open(sys.argv[1], "rb") as f:
    config = tomllib.load(f)

def introspect_table(table):
    table_result = {{}}
    for step_name, step in (table or {{}}).items():
        pipeline_class = step.get("pipeline_class") if isinstance(step, dict) else None
        if pipeline_class:
            table_result[step_name] = introspect_step(pipeline_class, step)
    return table_result

# The step classes a switchable step could be swapped for: the classes of its current
# class's module that are pipeline steps (their __call__ takes `data`), with their own
# parameters and defaults.
def alternatives_for(table):
    result = {{}}
    for step_name in {list(SWITCHABLE_STEPS)!r}:
        step = (table or {{}}).get(step_name)
        if not isinstance(step, dict) or not step.get("pipeline_class"):
            continue
        modulename = step["pipeline_class"].rsplit(".", 1)[0]
        try:
            module = importlib.import_module(modulename)
        except Exception:
            continue
        found = {{}}
        for name, cls in inspect.getmembers(module, inspect.isclass):
            call = cls.__dict__.get("__call__")
            if cls.__module__ != modulename or call is None:
                continue
            if list(inspect.signature(call).parameters)[:2] == ["self", "data"]:
                found[f"{{modulename}}.{{name}}"] = introspect_step(f"{{modulename}}.{{name}}", {{}})
        result[step_name] = found
    return result

result = {{
    "steps": introspect_table(config.get("steps")),
    "steps_disabled": introspect_table(config.get("steps_disabled")),
    "alternatives": alternatives_for(config.get("steps")),
}}

print(json.dumps(result))
"""


def introspect_config_steps(project_dir: Path, config_filename: str = "config.toml", image: str = PYOPIA_IMAGE) -> dict:
    """Per-step parameter schema for `config_filename`, introspected from the pinned PyOPIA image.

    Returns {"steps": {step_name: {...}}, "steps_disabled": {step_name: {...}}} - both
    tables (see `set_step_enabled`) are introspected the same way, so a disabled step's
    fields can still be shown/edited before it's re-enabled. Returns {} on any failure
    (Docker error, timeout, unparseable output) - callers should treat a missing
    "steps"/"steps_disabled" key as {} via `.get(..., {})`.

    One `docker run` for the whole config: each step's `pipeline_class` is imported and
    inspected (`inspect.signature` + its own docstring) inside the container, so the
    fields/descriptions shown always match the exact PyOPIA version this project uses. A
    step whose class can't be imported gets {"error": ...} instead of {"fields": ...} -
    callers should fall back to bare key/value editing for that step alone.
    """
    command = [
        "docker",
        "run",
        "--rm",
        "--entrypoint",
        "python",
        *_volume_args(project_dir),
        image,
        "-c",
        _INTROSPECT_STEPS_SCRIPT,
        f"{_CONTAINER_WORKDIR}/{config_filename}",
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=60, text=True, **_no_console_kwargs())
    except (subprocess.TimeoutExpired, OSError):
        return {}
    if result.returncode != 0:
        return {}
    try:
        return json.loads(result.stdout)
    except ValueError:
        return {}


# has_default=True/default=None looks identical from inspect.signature() alone whether
# a PyOPIA class treats that as "genuinely optional" (e.g. StatsToDisc's
# project_metadata_file, guarded internally with `is not None` before use) or "a
# required value with no real default" (e.g. Classify's model_path, used
# unconditionally and crashing on None) - only actually attempting construction can
# tell the two apart. Runs inside the pinned image for the same reason
# _INTROSPECT_STEPS_SCRIPT does: PyOPIA's own classes aren't installed locally.
_VERIFY_STEP_CONSTRUCTS_SCRIPT = f"""
import importlib, json, sys

{_RESOLVE_PIPELINE_CLASS_SRC}

pipeline_class, kwargs = json.loads(sys.argv[1])
try:
    resolve_pipeline_class(pipeline_class)(**kwargs)
except Exception as e:
    print(json.dumps({{"error": f"{{type(e).__name__}}: {{e}}"}}))
else:
    print(json.dumps({{"error": None}}))
"""


def verify_step_constructs(
    project_dir: Path, pipeline_class: str, step_kwargs: dict, image: str = PYOPIA_IMAGE
) -> str | None:
    """Actually attempt to construct `pipeline_class` with `step_kwargs` (a step's
    resolved config, with any blank/omitted fields already left out) inside the
    pinned PyOPIA image. Returns None if construction succeeds, or a
    "ClassName: message" error string if it raises - see
    `_VERIFY_STEP_CONSTRUCTS_SCRIPT`'s comment for why this can't be determined from
    introspection alone.

    Only worth calling when a step has at least one blank field whose own default is
    None (see `main.py`'s `build_config_from_widgets`) - a real Docker call, so it's
    skipped whenever there's nothing actually ambiguous to check.
    """
    command = [
        "docker",
        "run",
        "--rm",
        "--entrypoint",
        "python",
        *_volume_args(project_dir),
        image,
        "-c",
        _VERIFY_STEP_CONSTRUCTS_SCRIPT,
        json.dumps([pipeline_class, step_kwargs]),
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=60, text=True, **_no_console_kwargs())
    except (subprocess.TimeoutExpired, OSError) as e:
        return f"Couldn't verify: {e}"
    if result.returncode != 0:
        return result.stderr.strip() or "Couldn't verify (unknown error)"
    try:
        return json.loads(result.stdout)["error"]
    except (ValueError, KeyError):
        return "Couldn't verify (unexpected output)"


THUMBNAIL_DIR_NAME = ".pyopia_gui_thumbnails"
_BROWSER_VIEWABLE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp"}


def raw_files_problem(project_dir: Path, raw_files_pattern: str) -> str | None:
    """A plain-language explanation if `raw_files_pattern` points outside `project_dir`, else None.

    PyOPIA runs in Docker, which only sees the project folder (see `_volume_args`), so
    an absolute or `..` pattern can't work there - and `list_raw_files` can't expand an
    absolute glob at all.
    """
    parts = raw_files_pattern.replace("\\", "/").split("/")
    absolute = (
        PurePosixPath(raw_files_pattern).is_absolute()
        or PureWindowsPath(raw_files_pattern).is_absolute()
        or raw_files_pattern.startswith("~")
    )
    if not absolute and ".." not in parts:
        return None
    return (
        f"general.raw_files is '{raw_files_pattern}', which is outside the project folder. PyOPIA runs in "
        f"Docker, which can only see {project_dir} - put (or link) the raw images inside it and use a "
        "path relative to it, such as 'raw/*.silc'."
    )


def list_raw_files(project_dir: Path, raw_files_pattern: str) -> list[Path]:
    """The project's raw files matching `raw_files_pattern` (config.toml's own
    `general.raw_files`), sorted - the same listing the Raw data explorer's thumbnail
    grid uses for itself, factored out here so Preview's background-correction context
    (see `preview_pipeline`'s `context_raw_paths`) can find a sample's preceding files
    without duplicating this.

    A `.txt`-suffixed pattern is an explicit file list rather than a glob - PyOPIA's own
    `FilesToProcess` reads it the same way (one path per line, order preserved as
    written, not re-sorted) - see `apply_raw_files_subset` below, which is the only
    thing that writes one.

    A pattern outside the project folder (see `raw_files_problem`) lists nothing.
    """
    if raw_files_problem(project_dir, raw_files_pattern):
        return []
    if raw_files_pattern.endswith(".txt"):
        list_path = project_dir / raw_files_pattern
        if not list_path.is_file():
            return []
        lines = [line.strip() for line in list_path.read_text().splitlines() if line.strip()]
        return [project_dir / line for line in lines]
    return sorted(project_dir.glob(raw_files_pattern))


# Written by apply_raw_files_subset() below, at the project root (a real path
# PyOPIA's own FilesToProcess reads directly, not app-internal bookkeeping).
RAW_FILES_SUBSET_FILENAME = "raw_files_subset.txt"

# App-internal bookkeeping only, never read by PyOPIA - the general.raw_files pattern
# a subset replaced, so Explorer's "Clear subset" can restore the real original rather
# than whatever the most recent subset happened to be.
_RAW_FILES_ORIGINAL_PATTERN_FILENAME = ".raw_files_original_pattern"


def raw_files_original_pattern(project_dir: Path) -> str | None:
    """The `general.raw_files` pattern a subset replaced, if one is currently active - see
    `apply_raw_files_subset`. None if no subset was ever applied (or it's since been cleared).
    """
    path = project_dir / _RAW_FILES_ORIGINAL_PATTERN_FILENAME
    return path.read_text().strip() if path.is_file() else None


def apply_raw_files_subset(project_dir: Path, config: dict, selected_paths: list[Path]) -> dict:
    """Narrow the project to just `selected_paths` (already ordered to match their
    original raw-files order - chunk/background-correction steps depend on chronological
    order, not click order) by writing them to RAW_FILES_SUBSET_FILENAME and pointing
    `general.raw_files` at it.

    Stashes whatever pattern this replaces (once, the first time) so a later subset -
    picked from what's already a filtered view - can still be cleared back to the real
    original pattern, not the previous subset file.

    Returns a new config dict (doesn't mutate `config`), for the caller to write back.
    """
    current_pattern = (config.get("general") or {}).get("raw_files")
    if current_pattern and current_pattern != RAW_FILES_SUBSET_FILENAME:
        (project_dir / _RAW_FILES_ORIGINAL_PATTERN_FILENAME).write_text(current_pattern)
    # Always forward slashes, regardless of host OS - this file is read by PyOPIA
    # running inside a Linux container (see _volume_args), not by the host directly,
    # so a Windows host's native backslash separators would produce paths PyOPIA
    # can't find.
    lines = [p.relative_to(project_dir).as_posix() for p in selected_paths]
    (project_dir / RAW_FILES_SUBSET_FILENAME).write_text("\n".join(lines) + "\n")
    new_config = json.loads(json.dumps(config))
    new_config.setdefault("general", {})["raw_files"] = RAW_FILES_SUBSET_FILENAME
    return new_config


def clear_raw_files_subset(project_dir: Path, config: dict) -> dict | None:
    """Restore `general.raw_files` to the pattern a subset (see `apply_raw_files_subset`)
    replaced, and remove the subset file and bookkeeping alongside it.

    Returns a new config dict, or None if there's no stashed original pattern to restore
    (config unchanged in that case) - e.g. `raw_files` was never actually narrowed via a
    subset, so there's nothing to revert.
    """
    original = raw_files_original_pattern(project_dir)
    if original is None:
        return None
    new_config = json.loads(json.dumps(config))
    new_config.setdefault("general", {})["raw_files"] = original
    (project_dir / RAW_FILES_SUBSET_FILENAME).unlink(missing_ok=True)
    (project_dir / _RAW_FILES_ORIGINAL_PATTERN_FILENAME).unlink(missing_ok=True)
    return new_config


def select_background_context(raw_paths: list[Path], sample: Path, required: int) -> list[Path]:
    """Pick `required` real raw files from `raw_paths` to seed a background-correction
    step before running `sample` through it - preferring the files immediately
    preceding `sample` (matching what a real sequential run would have accumulated by
    then), and only reaching for files after it to fill the remainder when there
    aren't enough preceding ones (e.g. a sample near the start of the file list).
    Not always symmetric: `CorrectBackgroundAccurate`'s moving-average stack only
    needs this many distinct images seeding it, not any particular order.

    Returns `[]` if `sample` isn't in `raw_paths`, or fewer than `required` other
    files exist to draw from at all - the caller falls back to substituting the
    background step away in that case.
    """
    if required <= 0 or sample not in raw_paths:
        return []
    sample_index = raw_paths.index(sample)
    preceding = raw_paths[:sample_index]
    following = raw_paths[sample_index + 1 :]
    if len(preceding) >= required:
        return preceding[-required:]
    context = preceding + following[: required - len(preceding)]
    return context if len(context) == required else []


def thumbnail_path(project_dir: Path, raw_path: Path) -> Path:
    """Where the preview for `raw_path` (a raw file under `project_dir`) lives.

    Already browser-viewable raw files (e.g. UVP's own .png images) are served directly
    from their real path, no conversion needed. Everything else (silcam .silc, holo
    .pgm, ...) gets a cached thumbnail under THUMBNAIL_DIR_NAME, generated on demand by
    `generate_thumbnails` - deliberately not PyOPIA's own `images_converted/` name,
    which is a different output folder produced by `convert-raw-images`.
    """
    if raw_path.suffix.lower() in _BROWSER_VIEWABLE_EXTENSIONS:
        return raw_path
    return project_dir / THUMBNAIL_DIR_NAME / _thumbnail_filename(project_dir, raw_path)


def _thumbnail_filename(project_dir: Path, raw_path: Path) -> str:
    """The cached preview's file name: the raw file's path under `project_dir` with its folder
    separators turned into "__", so same-named files in different folders (`day1/0001.pgm`,
    `day2/0001.pgm`) each get their own preview."""
    return "__".join(raw_path.relative_to(project_dir).with_suffix(".png").parts)


# Runs inside the project's own pinned PyOPIA image - loads each raw file the same way
# PyOPIA's own `convert-raw-images` CLI command does (steps.load.pipeline_class, called
# once per file) and lets matplotlib's imsave() handle the per-instrument-type array
# normalization (uint8 RGB for silcam, float grayscale for holo, ...) rather than
# hand-rolling that per format. One Docker call converts a whole batch, not one call per
# image, since container startup - not the actual conversion - dominates a single call's
# cost. Prints a result line after *each* image (not just a
# running count, and not just a final summary at the end) so the caller can update that
# one image's own preview as soon as it's ready, rather than only once the whole batch
# finishes.
_GENERATE_THUMBNAILS_SCRIPT = f"""
import importlib, json, os, sys, tomllib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from PIL import Image

{_RESOLVE_PIPELINE_CLASS_SRC}

with open(sys.argv[1], "rb") as f:
    config = tomllib.load(f)
load_step = config["steps"]["load"]
cls = resolve_pipeline_class(load_step["pipeline_class"])
loader = cls(**{{k: v for k, v in load_step.items() if k != "pipeline_class"}})

requests = json.loads(sys.argv[2])
for i, (raw_path, out_path) in enumerate(requests):
    # Write matplotlib's full-res output to a separate temp path, then read *that* and
    # save the resized thumbnail to out_path - reading and writing the same path in one
    # step risks corrupt/truncated PNGs on some filesystems (e.g. a Docker bind mount),
    # since PIL's Image.open() keeps a lazy reference to the file it's still open on
    # when the save() back to that same path happens.
    tmp_path = out_path + ".tmp"
    error = None
    try:
        data = {{"filename": raw_path}}
        loader(data)
        # format="png" explicitly - imsave otherwise infers the format from tmp_path's
        # own extension (".tmp"), which isn't a format it recognises.
        plt.imsave(tmp_path, data["imraw"], format="png")
        with Image.open(tmp_path) as img:
            img.thumbnail((320, 320))
            img.convert("RGB").save(out_path)
    except Exception as e:
        error = f"{{type(e).__name__}}: {{e}}"
        # Never leave a broken/partial file at out_path on failure - the caller's own
        # cache check is just "does a file exist here", so a stale leftover would
        # otherwise be silently treated as a valid cached thumbnail forever after.
        if os.path.exists(out_path):
            os.remove(out_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    print(
        "THUMBNAIL_DONE "
        + json.dumps({{"done": i + 1, "total": len(requests), "raw_path": raw_path, "error": error}}),
        flush=True,
    )
"""


async def generate_thumbnails(
    project_dir: Path,
    raw_paths: list[Path],
    config_filename: str = "config.toml",
    image: str = PYOPIA_IMAGE,
    on_progress: Callable[[int, int], None] | None = None,
    on_image_done: Callable[[Path, str | None], None] | None = None,
) -> dict[str, str]:
    """Generate cached preview thumbnails for `raw_paths` (paths under `project_dir`).

    One Docker call for the whole batch, not one per image (container startup
    dominates the cost of a single call). Raw files already browser-viewable are
    skipped (see `thumbnail_path`). Streamed via `run_streamed`: `on_progress(done,
    total)` and `on_image_done(raw_path, error)` are both called as each image
    finishes, so the caller can update the overall progress bar and that image's own
    preview immediately, not only once the whole batch completes.

    Returns {str(raw_path): error_message} for any image that failed to convert - a
    missing entry means it succeeded and `thumbnail_path(project_dir, raw_path)` now
    exists on disk.
    """
    to_convert = [p for p in raw_paths if p.suffix.lower() not in _BROWSER_VIEWABLE_EXTENSIONS]
    if not to_convert:
        return {}
    thumb_dir = project_dir / THUMBNAIL_DIR_NAME
    thumb_dir.mkdir(exist_ok=True)
    requests = [
        (
            # .as_posix(), not str() - on Windows, relative_to() returns backslash-separated
            # components, which would otherwise land in a Linux container path unchanged
            # and never match the real /workspace/... path the container itself reports back.
            f"{_CONTAINER_WORKDIR}/{p.relative_to(project_dir).as_posix()}",
            f"{_CONTAINER_WORKDIR}/{THUMBNAIL_DIR_NAME}/{_thumbnail_filename(project_dir, p)}",
        )
        for p in to_convert
    ]
    command = [
        "docker",
        "run",
        "--rm",
        *_user_args(),
        "--entrypoint",
        "python",
        *_volume_args(project_dir),
        image,
        "-c",
        _GENERATE_THUMBNAILS_SCRIPT,
        f"{_CONTAINER_WORKDIR}/{config_filename}",
        json.dumps(requests),
    ]

    container_to_host = {container_path: p for (container_path, _), p in zip(requests, to_convert, strict=True)}
    errors: dict[str, str] = {}

    def on_line(line: str) -> None:
        if not line.startswith("THUMBNAIL_DONE "):
            return
        payload = json.loads(line.removeprefix("THUMBNAIL_DONE "))
        if on_progress:
            on_progress(payload["done"], payload["total"])
        host_path = container_to_host.get(payload["raw_path"])
        if host_path is None:
            return  # not one of ours - shouldn't happen, but don't crash the callback on it
        if payload["error"]:
            errors[str(host_path)] = payload["error"]
        if on_image_done:
            on_image_done(host_path, payload["error"])

    exit_code = await run_streamed(command, on_line)
    if exit_code != 0:
        return {str(p): errors.get(str(p), "Docker call failed - see the log for details") for p in to_convert}
    return errors


def validate_project(project_dir: Path, config_filename: str = "config.toml") -> str | None:
    """Check that `project_dir` looks like a usable PyOPIA project.

    Returns a plain-language error message, or None if the project looks OK.
    """
    if not (project_dir / config_filename).is_file():
        return f"No {config_filename} found in {project_dir}"
    try:
        config = _load_config(project_dir, config_filename)
    except tomllib.TOMLDecodeError as e:
        return f"{config_filename} isn't valid TOML: {e}"
    try:
        config["steps"]["output"]["output_datafile"]
    except (KeyError, TypeError):
        return f"{config_filename} is missing steps.output.output_datafile"
    return None


_IMAGE_PULL_FAILURE_MARKERS = (
    "pull access denied",
    "error from registry: denied",
    "manifest unknown",
    "requested access to the resource is denied",
)

_DAEMON_UNREACHABLE_MARKERS = ("cannot connect to the docker daemon",)
_STALL_MARKERS = ("no output received for",)
# `export-to-ecotaxa` crashing in `create_bundle` with this numpy error means the stats have no
# classifier (`probability_*`) columns, which PyOPIA's export looks for but EcoTaxa doesn't need.
_ECOTAXA_NO_CLASSIFIER_MARKERS = ("create_bundle", "zero-size array to reduction operation minimum")


def interpret_failure(
    output_lines: list[str], image: str = PYOPIA_IMAGE, *, during_processing: bool = False
) -> str | None:
    """Give a plain-language explanation for a recognised Docker failure in `output_lines`.

    `image` should be whichever image the failing command actually used, so a pull
    failure names the real culprit rather than always naming the default image.

    `during_processing` is for the processing run itself, where going quiet means a worker
    has most likely run out of memory rather than that a download has stalled.

    Returns None if nothing recognisable was found, so the caller can fall back to a
    generic "see the log" message.
    """
    combined = "\n".join(output_lines).lower()
    if any(marker in combined for marker in _IMAGE_PULL_FAILURE_MARKERS):
        return (
            f"Couldn't pull the PyOPIA image ({image}) - it may be private, "
            "renamed, or removed, or you may not have network access. See the README "
            "for how to build it locally instead."
        )
    if any(marker in combined for marker in _DAEMON_UNREACHABLE_MARKERS):
        return "Lost contact with Docker partway through - check it's still running, then try again."
    if during_processing and any(marker in combined for marker in _STALL_MARKERS):
        return (
            "Processing went quiet for a long time - a worker has probably run out of memory. "
            "Try again with fewer processors."
        )
    if any(marker in combined for marker in _STALL_MARKERS):
        return (
            "This stalled with no progress for a while - usually a network problem (a stuck "
            "download, either of the Docker image or of the example data, is the most common "
            "cause, especially over VPN or on Windows/WSL2). Check your connection, then try again."
        )
    if all(marker in combined for marker in _ECOTAXA_NO_CLASSIFIER_MARKERS):
        return "PyOPIA's EcoTaxa export doesn't work yet on results processed without a classifier"
    return None


_THUMBNAIL_LOAD_MISMATCH_MARKERS = ("could not find a backend",)


def interpret_thumbnail_error(error: str) -> str | None:
    """Give a plain-language explanation for a recognised `generate_thumbnails` failure.

    Returns None if nothing recognisable was found, so the caller can fall back to the
    raw error. The one pattern recognised so far: the project's
    `steps.load.pipeline_class` not matching its raw files' actual format (e.g. a holo
    loader pointed at silcam .silc files) surfaces as an image-library "no backend"
    error that means nothing to a non-expert user.
    """
    if any(marker in error.lower() for marker in _THUMBNAIL_LOAD_MISMATCH_MARKERS):
        return (
            "Couldn't read this file with the project's current load settings - this "
            "usually means the Configuration tab's load step doesn't match this "
            "project's actual raw file format. Check steps.load.pipeline_class there."
        )
    return None


PREVIEW_DIR_NAME = ".pyopia_gui_preview"


def required_background_context(config: dict) -> int:
    """How many preceding raw files a background-correction step in `config` needs
    before it can produce a corrected image - the `average_window` of any step whose
    `pipeline_class` is under `pyopia.background.*`, or 0 if no such step is
    configured. Defaults to 1 (matching `CorrectBackgroundAccurate.__init__`) if
    `average_window` itself isn't set.

    Used by the Preview tab to gather that many preceding raw files as
    `preview_pipeline`'s `context_raw_paths`, so background correction can run for
    real instead of always being substituted away.
    """
    steps = config.get("steps")
    if not isinstance(steps, dict):
        return 0
    for step in steps.values():
        if isinstance(step, dict) and str(step.get("pipeline_class", "")).startswith("pyopia.background."):
            return int(step.get("average_window", 1))
    return 0


def warmup_images(config: dict, num_chunks: int = 1) -> int:
    """How many images a run gets through before its pace is representative, for `config`.

    The first `required_background_context` images only build the background (they finish
    almost at once and yield no statistics), and the first image analysed after them carries
    one-off costs (loading the models), so timing should start only after those. Each chunk
    of a multi-processor run does this separately.
    """
    return (required_background_context(config) + 1) * max(num_chunks, 1)


# See the comment above _RESOLVE_PIPELINE_CLASS_SRC for why these are exec()-ed from a
# literal string rather than plain `def` + `inspect.getsource()`.
_SUBSTITUTE_BACKGROUND_STEPS_SRC = r'''
def _substitute_background_steps(config: dict) -> tuple[dict, bool]:
    """Replace any step whose `pipeline_class` is under `pyopia.background.*` with
    `CorrectBackgroundNone` (PyOPIA's own documented no-op substitute) - the fallback
    preview path, used only when there aren't enough preceding raw files to seed the
    real background step (see `required_background_context`). A background step
    needs several images (`average_window`) before it produces anything at all, so a
    lone preview image can never satisfy it on its own.

    Matched by `pipeline_class` module prefix, not dict key name - a project's
    background step can be named anything, or be absent entirely. Doesn't mutate
    `config`. Returns `(new_config, any_step_was_replaced)` so the caller can show a
    caveat only when it's actually relevant.
    """
    new_config = json.loads(json.dumps(config))
    steps = new_config.get("steps")
    if not isinstance(steps, dict):
        return new_config, False
    replaced = False
    for name, step in steps.items():
        if isinstance(step, dict) and str(step.get("pipeline_class", "")).startswith("pyopia.background."):
            steps[name] = {"pipeline_class": "pyopia.background.CorrectBackgroundNone"}
            replaced = True
    return new_config, replaced
'''
exec(_SUBSTITUTE_BACKGROUND_STEPS_SRC)  # noqa: S102 - see comment above


_REMOVE_OUTPUT_STEPS_SRC = r'''
def _remove_output_steps(config: dict) -> dict:
    """Drop any step whose `pipeline_class` is under `pyopia.io.*` (e.g. `StatsToDisc`)
    entirely, for single-image preview purposes only.

    Left in place, an output step would write a real STATS.nc file as an unwanted side
    effect of a mere preview (or overwrite the project's real accumulated output), or
    fail outright since preview never runs the CLI's own "prepare folders" step.
    Preview only needs `pipeline.data` in memory, so the step is dropped outright
    rather than substituted with a no-op class. Matched by `pipeline_class` module
    prefix, not step name, same as `_substitute_background_steps`. Doesn't mutate
    `config`.
    """
    new_config = json.loads(json.dumps(config))
    steps = new_config.get("steps")
    if not isinstance(steps, dict):
        return new_config
    new_config["steps"] = {
        name: step
        for name, step in steps.items()
        if not (isinstance(step, dict) and str(step.get("pipeline_class", "")).startswith("pyopia.io."))
    }
    return new_config
'''
exec(_REMOVE_OUTPUT_STEPS_SRC)  # noqa: S102 - see comment above


# Runs inside the project's own pinned PyOPIA image, against exactly one raw file (plus,
# when available, real preceding raw files to seed background correction - see
# context_paths below). `config` travels in as a JSON argv string, not a file - it may be
# the Configuration tab's current *unsaved* widget values, not what's on disk in
# config.toml, and a background-substituted version should never be written into the
# user's own project folder. For a holo project, every slice of the reconstructed depth
# stack (`data['im_stack']`) is saved too - `Reconstruct` keeps the whole stack in memory
# and `Focus` never discards it, so this is a real, zero-recompute depth-slider dataset
# once this one Docker call finishes, not something that needs recomputing per slider
# position.
_PREVIEW_PIPELINE_SCRIPT = f"""
import json, logging, os, sys, uuid
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from PIL import Image
import pyopia.pipeline

{_SUBSTITUTE_BACKGROUND_STEPS_SRC}

{_REMOVE_OUTPUT_STEPS_SRC}

# PyOPIA's own Pipeline already logs a real, meaningful progress trail via the
# stdlib root logger - "Initialising pipeline", "Running pipeline step: X" for
# each step in turn, etc. (pyopia/pipeline.py) - forwarding it as-is, prefixed so
# the host side can tell it apart from the one final JSON result line, gives real
# per-step progress on a run that can otherwise take 30+ seconds with no
# indication of what's happening, with no changes needed inside PyOPIA itself.
class _ProgressHandler(logging.Handler):
    def emit(self, record):
        print("PREVIEW_PROGRESS " + record.getMessage(), flush=True)

logging.getLogger().addHandler(_ProgressHandler())
logging.getLogger().setLevel(logging.INFO)

config = json.loads(sys.argv[1])
sample_path = sys.argv[2]
context_paths = json.loads(sys.argv[3])

if context_paths:
    # Enough real preceding raw files were found to seed the actual configured
    # background step for real - see required_background_context()/preview_pipeline's
    # context_raw_paths. Nothing to substitute; the step runs as genuinely configured.
    background_step_skipped = False
else:
    config, background_step_skipped = _substitute_background_steps(config)
config = _remove_output_steps(config)

run_id = uuid.uuid4().hex[:8]
run_dir = os.path.join("{PREVIEW_DIR_NAME}", run_id)
os.makedirs(run_dir, exist_ok=True)

try:
    pipeline = pyopia.pipeline.Pipeline(config)
    for context_path in context_paths:
        # Seeds the background step's moving-average stack, same as a real batch
        # run processing these files in order would - each of these calls is
        # expected to return early (Data.skip_next_steps) once it reaches the
        # background step, since the stack isn't full yet; only the *last*
        # (sample_path) call below should actually complete it.
        pipeline.run(context_path)
    pipeline.run(sample_path)
except Exception as e:
    print(json.dumps({{"ok": False, "error": f"{{type(e).__name__}}: {{e}}"}}))
    sys.exit(0)

data = pipeline.data

if context_paths and data.get("im_corrected") is None:
    # The real background step still didn't produce a corrected image despite
    # being given what should have been enough context - the caller's count of
    # preceding files didn't actually match what this step needed (e.g. config
    # changed between gathering context and this call). Report it plainly rather
    # than silently continuing with an im_corrected that was never produced.
    print(json.dumps({{
        "ok": False,
        "error": "Background correction did not complete with the preceding raw files given - "
                 "try a different sample image.",
    }}))
    sys.exit(0)

stats = data.get("stats")
image_stats = data.get("image_stats")

particle_count = None
d50_microns = None
saturation = None
if image_stats is not None and len(image_stats) > 0:
    row = image_stats.iloc[0]
    if "particle_count" in row and row["particle_count"] == row["particle_count"]:
        particle_count = int(row["particle_count"])
    if "d50" in row and row["d50"] == row["d50"]:
        d50_microns = float(row["d50"])
    if "saturation" in row and row["saturation"] == row["saturation"]:
        saturation = float(row["saturation"])
if particle_count is None:
    # image_stats was empty/missing, but stats (per-particle rows) still tells us how
    # many particles were found - "zero particles found" is a normal outcome here, not
    # an error, so this still reports a real count rather than falling through to None.
    particle_count = int(len(stats)) if stats is not None else 0

# For holo, im_focussed (each detected particle pasted in at its own best-focus
# crop, everything else blank) is what actually shows "detected particles" -
# im_corrected there is still just the raw, unfocused interference pattern, not
# a meaningful particle image. Falls back to im_corrected for silcam/uvp, where
# there's no im_focussed and im_corrected already *is* the real particle image.
overlay_source = data.get("im_focussed")
if overlay_source is None:
    overlay_source = data.get("im_corrected")
overlay_filename = None
if overlay_source is not None:
    fig, ax = plt.subplots()
    ax.imshow(np.asarray(overlay_source), cmap="gray")
    if stats is not None:
        for _, row in stats.iterrows():
            if all(k in row.index for k in ("minr", "minc", "maxr", "maxc")):
                ax.add_patch(Rectangle(
                    (row["minc"], row["minr"]),
                    row["maxc"] - row["minc"],
                    row["maxr"] - row["minr"],
                    fill=False, edgecolor="red", linewidth=1,
                ))
    ax.axis("off")
    overlay_filename = "overlay.png"
    # A single, non-interleaved savefig straight to this run's own fresh, unique path -
    # nothing ever reads it before this script has finished and printed its result, so
    # there's no partial-file window to guard against here (unlike generate_thumbnails,
    # where a cached thumbnail is read back by a later, independent request).
    fig.savefig(os.path.join(run_dir, overlay_filename), bbox_inches="tight", pad_inches=0)
    plt.close(fig)

slice_filenames = None
z_values = None
im_stack = data.get("im_stack")
plane_axis = None
candidate_z_values = None
if im_stack is not None:
    recon_params = data.get("holo_recon_params")
    if recon_params is not None:
        try:
            # Same formula PyOPIA's own MergeStats uses for stats['z'] (pyopia/instrument/holo.py)
            # - real mm, not the internal FFT kernel's metres-with-refractive-index version.
            candidate_z_values = list(
                np.arange(recon_params["minZ"], recon_params["maxZ"] + recon_params["stepZ"], recon_params["stepZ"])
            )
        except (KeyError, TypeError):
            candidate_z_values = None
    # Older PyOPIA stores im_stack as (rows, columns, planes), newer as (planes, rows,
    # columns). The plane count from the config says which axis holds the planes. Floating-point
    # np.arange can disagree by one element with the one create_kernel() used to size the stack,
    # so the axis is picked within one plane of that count. If neither or both ends match, the
    # layout is unknown and showing no slices is safer than showing misread ones.
    if candidate_z_values is not None and im_stack.ndim == 3:
        near = [axis for axis in (0, 2) if abs(im_stack.shape[axis] - len(candidate_z_values)) <= 1]
        if len(near) == 1:
            plane_axis = near[0]

if im_stack is not None and plane_axis is not None:
    slice_filenames = []
    n_slices = im_stack.shape[plane_axis]
    for i in range(n_slices):
        if i % 10 == 0 or i == n_slices - 1:
            print(f"PREVIEW_PROGRESS Rendering depth slice {{i + 1}} of {{n_slices}}", flush=True)
        # Normalized per-slice (each slice's own min/max), not against the whole
        # stack's range - matches how a depth-stack viewer conventionally shows each
        # slice at its own best contrast, since a single global range would make most
        # slices look nearly blank next to whichever one happens to have the widest range.
        arr = np.asarray(im_stack[i] if plane_axis == 0 else im_stack[:, :, i], dtype=np.float64)
        arr_min, arr_max = float(arr.min()), float(arr.max())
        normalized = (arr - arr_min) / (arr_max - arr_min) * 255 if arr_max > arr_min else np.zeros_like(arr)
        # Inverted - im_stack's own raw convention is high value = particle, but
        # PyOPIA itself displays/interprets reconstructions the other way round
        # (holo.py's Focus step explicitly does `1 - im_focussed` before storing
        # it) - dark particles on a bright background, matching what a user
        # would see from any of PyOPIA's own real output, not the raw inverse.
        normalized = 255 - normalized
        slice_filename = f"slice-{{i:04d}}.png"
        Image.fromarray(normalized.astype("uint8")).save(os.path.join(run_dir, slice_filename))
        slice_filenames.append(slice_filename)
    # Depth labels only when the count matches exactly; otherwise mislabeling is worse than none.
    if len(candidate_z_values) == n_slices:
        z_values = candidate_z_values

print(json.dumps({{
    "ok": True,
    "particle_count": particle_count,
    "d50_microns": d50_microns,
    "saturation": saturation,
    "background_step_skipped": background_step_skipped,
    "run_id": run_id,
    "overlay_filename": overlay_filename,
    "slice_filenames": slice_filenames,
    "z_values": z_values,
}}))
"""


async def preview_pipeline(
    project_dir: Path,
    config: dict,
    sample_raw_path: Path,
    image: str = PYOPIA_IMAGE,
    on_progress: Callable[[str], None] | None = None,
    context_raw_paths: list[Path] | None = None,
) -> dict:
    """Run the pipeline described by `config` against exactly one raw file, and return
    its single-image results - particle count/d50/saturation, an overlay image with
    detected particles outlined, and (for a holo project) every depth slice of the
    reconstructed stack, for a zero-recompute depth slider in the UI.

    `config` may be the Configuration tab's current unsaved widget values, not
    necessarily what's on disk - it travels into the container as a JSON argv string,
    not a temp .toml file, since a background-correction-substituted config (see
    `_substitute_background_steps`) shouldn't be written into the user's project folder.

    `context_raw_paths`, if given, are real preceding raw files used to seed a real
    configured background-correction step before running `sample_raw_path` - see
    `required_background_context()` for how many to gather. When there aren't enough
    (or none given), the background step is substituted away instead and
    `background_step_skipped` comes back True in the result.

    A real run can take 30+ seconds (holo reconstruction, many depth slices) -
    `on_progress(message)` is called, if given, for each progress line the container
    reports (PyOPIA's own Pipeline step logging, plus this module's own depth-slice
    render progress), streamed via `run_streamed`.

    Returns one of:
        {"ok": True, "particle_count": int, "d50_microns": float | None,
         "saturation": float | None, "background_step_skipped": bool,
         "overlay_path": Path | None, "slice_paths": list[Path] | None,
         "z_values": list[float] | None}
        {"ok": False, "error": str}
    `error` is the raw "ExceptionType: message" text - callers should run it through
    `interpret_preview_error()` for a friendlier message, falling back to the raw text.
    """
    preview_dir = project_dir / PREVIEW_DIR_NAME
    preview_dir.mkdir(exist_ok=True)
    # .as_posix(), not str() - same Windows-backslash fix already applied in
    # generate_thumbnails, for the same reason.
    context_container_paths = [
        f"{_CONTAINER_WORKDIR}/{p.relative_to(project_dir).as_posix()}" for p in (context_raw_paths or [])
    ]
    command = [
        "docker",
        "run",
        "--rm",
        *_user_args(),
        "--entrypoint",
        "python",
        *_volume_args(project_dir),
        image,
        "-c",
        _PREVIEW_PIPELINE_SCRIPT,
        json.dumps(config),
        f"{_CONTAINER_WORKDIR}/{sample_raw_path.relative_to(project_dir).as_posix()}",
        json.dumps(context_container_paths),
    ]

    result_line: str | None = None

    def on_line(line: str) -> None:
        nonlocal result_line
        if line.startswith("PREVIEW_PROGRESS "):
            if on_progress:
                on_progress(line.removeprefix("PREVIEW_PROGRESS "))
            return
        if line.startswith("{"):
            # The one line that's the final JSON result - matched by shape, not
            # just "not progress-prefixed", since stderr noise (a numpy/matplotlib
            # warning, stdout+stderr are combined by run_streamed) is also
            # unprefixed and shouldn't be mistaken for it.
            result_line = line

    exit_code = await run_streamed(command, on_line)
    if exit_code != 0 or result_line is None:
        return {"ok": False, "error": "Docker call failed - see the log for details"}
    try:
        payload = json.loads(result_line)
    except ValueError:
        return {"ok": False, "error": "Docker call failed - see the log for details"}
    if not payload.get("ok"):
        return {"ok": False, "error": payload.get("error", "Unknown error")}

    run_dir = preview_dir / payload["run_id"]
    overlay_path = run_dir / payload["overlay_filename"] if payload.get("overlay_filename") else None
    slice_paths = [run_dir / name for name in payload["slice_filenames"]] if payload.get("slice_filenames") else None
    return {
        "ok": True,
        "particle_count": payload["particle_count"],
        "d50_microns": payload["d50_microns"],
        "saturation": payload["saturation"],
        "background_step_skipped": payload["background_step_skipped"],
        "overlay_path": overlay_path,
        "slice_paths": slice_paths,
        "z_values": payload["z_values"],
    }


def interpret_preview_error(error: str) -> str | None:
    """Give a plain-language explanation for a recognised `preview_pipeline` failure.

    Returns None (falling back to the raw error) if nothing recognisable was found.
    No patterns are recognised yet - an empty hook, same shape as
    `interpret_thumbnail_error`/`interpret_failure`.
    """
    return None


_PYOPIA_VERSION_PATTERN = re.compile(r"PYOPIA VERSION (\S+)")


def extract_pyopia_version(output_lines: list[str]) -> str | None:
    """Read the PyOPIA version out of `pyopia process`'s own output, if present.

    `process` prints "PYOPIA VERSION x.y.z" as its first line - reading it from the
    actual run's output ties the reported version to what really processed the data,
    rather than a separate (and potentially stale) version check.
    """
    for line in output_lines:
        match = _PYOPIA_VERSION_PATTERN.search(line)
        if match:
            return match.group(1)
    return None


# PyOPIA's own "download example data" step (urllib.request.urlretrieve, a ~44MB zip)
# prints no progress at all while it runs, so this must be generous enough not to kill
# a real, still-succeeding download on an ordinary connection.
INACTIVITY_TIMEOUT_SECONDS = 600


async def run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
    """Run `command`, calling `on_line` for each combined stdout/stderr line as it arrives.

    Returns the process's exit code. If no output arrives for
    `INACTIVITY_TIMEOUT_SECONDS`, the process is killed and this returns -1 instead of
    hanging forever on a stalled network operation (e.g. a stuck Docker image pull)
    with no way to recover short of restarting the app.
    """
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **_no_console_kwargs(),
    )
    assert process.stdout is not None
    while True:
        try:
            raw_line = await asyncio.wait_for(process.stdout.readline(), timeout=INACTIVITY_TIMEOUT_SECONDS)
        except TimeoutError:
            container_name = container_name_in(command)
            if container_name:
                await asyncio.to_thread(stop_container, container_name)
            process.kill()
            await process.wait()
            on_line(
                f"No output received for {INACTIVITY_TIMEOUT_SECONDS}s - this usually means a network "
                "operation (like pulling the Docker image or downloading example data) has stalled. Stopping."
            )
            return -1
        if not raw_line:
            break
        on_line(raw_line.decode(errors="replace").rstrip("\r\n"))
    return await process.wait()
