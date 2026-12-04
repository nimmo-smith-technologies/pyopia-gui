# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Nimmo Smith Technologies Limited

import asyncio
import inspect
import io
import json
import platform
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.error import URLError

import pytest

from pyopia_gui import docker_client


def test_generate_config_command_mounts_project_dir_and_passes_args(tmp_path: Path) -> None:
    command = docker_client.generate_config_command(
        tmp_path, "silcam", "images/*.silc", "model.keras", "processed", "demo"
    )

    assert command[:3] == ["docker", "run", "--rm"]
    assert f"{tmp_path}:/workspace" in command
    assert command[-6:] == ["generate-config", "silcam", "images/*.silc", "model.keras", "processed", "demo"]


def test_init_project_command_mounts_parent_dir_and_passes_example_flag(tmp_path: Path) -> None:
    command = docker_client.init_project_command(tmp_path, "demo")

    assert command[:3] == ["docker", "run", "--rm"]
    assert f"{tmp_path}:/workspace" in command
    assert "-w" in command
    assert command[command.index("-w") + 1] == "/workspace"
    assert command[-3:] == ["init-project", "demo", "--example-data"]


def test_init_project_command_passes_a_non_default_instrument(tmp_path: Path) -> None:
    command = docker_client.init_project_command(tmp_path, "demo", instrument="holo")

    assert command[-5:] == ["init-project", "demo", "--example-data", "--instrument", "holo"]


def _fake_summary_run(monkeypatch: pytest.MonkeyPatch, *, stdout: str = "", stderr: str = "", returncode: int = 0):
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(command)
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(docker_client.subprocess, "run", fake_run)
    return calls


_SUMMARY_JSON = (
    '{"particle_count": 3, "images_with_particles": 2, "d50_microns": 41.5, '
    '"dias": [2.72, 3.21], "number_distribution": [1.0, 2.0]}'
)


def test_summarize_stats_runs_pyopias_summary_in_the_image_and_reads_its_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # TensorFlow-style startup noise on stdout must not be mistaken for the result.
    calls = _fake_summary_run(monkeypatch, stdout=f"some startup noise\n{_SUMMARY_JSON}\n")

    summary = docker_client.summarize_stats(
        tmp_path, "processed/demo-STATS.nc", 24.0, ("depth", 5.0, 9.0), "img:v2.18.0"
    )

    assert summary == docker_client.StatsSummary(3, 2, 41.5, [2.72, 3.21], [1.0, 2.0])
    command = calls[0]
    assert command[command.index("--entrypoint") + 1] == "python"
    assert "img:v2.18.0" in command
    assert command[-3:] == ["/workspace/processed/demo-STATS.nc", "24.0", '["depth", 5.0, 9.0]']


def test_summarize_stats_passes_no_filter_as_json_null(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_summary_run(monkeypatch, stdout=_SUMMARY_JSON)

    docker_client.summarize_stats(tmp_path, "processed/demo-STATS.nc", 24.0)

    assert calls[0][-1] == "null"


def test_summarize_stats_reports_the_containers_last_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_summary_run(
        monkeypatch, returncode=1, stderr="Traceback (most recent call last):\n  ...\nKeyError: 'depth'\n"
    )

    with pytest.raises(docker_client.StatsSummaryError, match="KeyError: 'depth'"):
        docker_client.summarize_stats(tmp_path, "processed/demo-STATS.nc", 24.0)


def test_summarize_stats_reports_unreadable_output_and_a_missing_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_summary_run(monkeypatch, stdout="no json here")

    with pytest.raises(docker_client.StatsSummaryError):
        docker_client.summarize_stats(tmp_path, "processed/demo-STATS.nc", 24.0)

    def no_docker(command: list[str], **kwargs: object) -> None:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(docker_client.subprocess, "run", no_docker)

    with pytest.raises(docker_client.StatsSummaryError):
        docker_client.summarize_stats(tmp_path, "processed/demo-STATS.nc", 24.0)


def test_process_command_adds_the_progress_file_only_when_asked(tmp_path: Path) -> None:
    assert "--progress-file" not in docker_client.process_command(tmp_path)

    command = docker_client.process_command(tmp_path, progress_file=".progress.json")

    assert command[-2:] == ["--progress-file", ".progress.json"]


def test_read_progress_reads_a_single_file(tmp_path: Path) -> None:
    (tmp_path / docker_client.PROGRESS_FILENAME).write_text('{"processed": 3, "total": 10}')

    assert docker_client.read_progress(tmp_path) == (3, 10)


def test_read_progress_is_none_before_any_file_exists_or_if_it_is_unreadable(tmp_path: Path) -> None:
    assert docker_client.read_progress(tmp_path) is None

    (tmp_path / docker_client.PROGRESS_FILENAME).write_text('{"processed": 3')  # caught mid-write

    assert docker_client.read_progress(tmp_path) is None


def test_read_progress_sums_chunks_and_waits_for_all_of_them(tmp_path: Path) -> None:
    (tmp_path / f"{docker_client.PROGRESS_FILENAME}.chunk0").write_text('{"processed": 2, "total": 5}')

    assert docker_client.read_progress(tmp_path, num_chunks=2) is None

    (tmp_path / f"{docker_client.PROGRESS_FILENAME}.chunk1").write_text('{"processed": 1, "total": 5}')

    assert docker_client.read_progress(tmp_path, num_chunks=2) == (3, 10)


def test_clear_progress_files_removes_the_files_and_their_tmp_copies(tmp_path: Path) -> None:
    for name in (f"{docker_client.PROGRESS_FILENAME}.chunk0", f"{docker_client.PROGRESS_FILENAME}.chunk0.tmp"):
        (tmp_path / name).write_text("{}")

    docker_client.clear_progress_files(tmp_path, num_chunks=2)  # also fine when chunk1's files don't exist

    assert list(tmp_path.iterdir()) == []


def test_progress_text_shows_a_remaining_time_estimate_only_after_a_few_images() -> None:
    assert docker_client.progress_text(1, 50, 40) == "Processing image 1 of 50 (2%)"
    assert docker_client.progress_text(10, 50, 100) == "Processing image 10 of 50 (20%) - about 7 min remaining"
    assert docker_client.progress_text(40, 50, 40) == "Processing image 40 of 50 (80%) - about 10 sec remaining"
    assert docker_client.progress_text(50, 50, 500) == "Processing image 50 of 50 (100%)"
    assert docker_client.progress_text(4, 400, 400) == "Processing image 4 of 400 (1%) - about 11 h 0 min remaining"


def test_warmup_images_skips_the_background_building_images_and_the_first_one_analysed() -> None:
    holo = {
        "steps": {
            "correctbackground": {"pipeline_class": "pyopia.background.CorrectBackgroundAccurate", "average_window": 10}
        }
    }

    assert docker_client.warmup_images(holo) == 11
    assert docker_client.warmup_images(holo, num_chunks=2) == 22
    # No background step: only the first image's one-off costs.
    assert docker_client.warmup_images({"steps": {}}) == 1
    assert docker_client.warmup_images({}) == 1


def test_progress_text_times_the_pace_from_when_timing_began() -> None:
    # 9 images in the 90 s since the first report (which already had 1 done): 10 s/image, 40 left.
    assert docker_client.progress_text(10, 50, 90, already_done=1) == (
        "Processing image 10 of 50 (20%) - about 7 min remaining"
    )
    # Too few images timed since the first report to estimate from yet.
    assert docker_client.progress_text(3, 50, 20, already_done=1) == "Processing image 3 of 50 (6%)"


def test_make_montage_scaled_command_uses_the_separate_command_before_2_19(tmp_path: Path) -> None:
    command = docker_client.make_montage_scaled_command(
        tmp_path, "processed/demo-STATS.nc", image="ghcr.io/sintef/pyopia:v2.18.0", rel_scale=0.4
    )

    assert command[-6:] == [
        "make-montage-scaled",
        "processed/demo-STATS.nc",
        "--output-filename",
        "montage-scaled.png",
        "--rel-scale",
        "0.4",
    ]


@pytest.mark.parametrize("image", ["ghcr.io/sintef/pyopia:v2.19.0", "ghcr.io/sintef/pyopia:latest"])
def test_make_montage_scaled_command_uses_the_scaled_flag_from_2_19(tmp_path: Path, image: str) -> None:
    command = docker_client.make_montage_scaled_command(tmp_path, "processed/demo-STATS.nc", image=image, rel_scale=0.4)

    assert command[-7:] == [
        "make-montage",
        "processed/demo-STATS.nc",
        "--scaled",
        "--output-filename",
        "montage-scaled.png",
        "--rel-scale",
        "0.4",
    ]


def test_image_version_reads_the_tag_and_ignores_floating_tags() -> None:
    assert docker_client.image_version("ghcr.io/sintef/pyopia:v2.17.0") == "2.17.0"
    assert docker_client.image_version("ghcr.io/sintef/pyopia:V2.18.0") == "2.18.0"
    assert docker_client.image_version("ghcr.io/sintef/pyopia:latest") is None
    assert docker_client.image_version("ghcr.io/sintef/pyopia") is None


def test_supports_recent_cli_only_rejects_known_older_versions() -> None:
    assert docker_client.supports_recent_cli("2.18.0")
    assert docker_client.supports_recent_cli("2.19.1")
    assert not docker_client.supports_recent_cli("2.17.0")
    assert docker_client.supports_recent_cli(None)


def test_process_command_mounts_project_dir_and_passes_config(tmp_path: Path) -> None:
    command = docker_client.process_command(tmp_path, "config.toml")

    assert f"{tmp_path}:/workspace" in command
    assert command[-2:] == ["process", "config.toml"]


def test_process_command_omits_chunk_flags_by_default(tmp_path: Path) -> None:
    command = docker_client.process_command(tmp_path)

    assert "--num-chunks" not in command
    assert "--strategy" not in command


def test_process_command_passes_chunk_flags_when_requested(tmp_path: Path) -> None:
    command = docker_client.process_command(tmp_path, num_chunks=4, strategy="interleave")

    assert command[-4:] == ["--num-chunks", "4", "--strategy", "interleave"]


def test_volume_args_use_a_fixed_container_path_not_the_host_path(tmp_path: Path) -> None:
    # A Windows host path (C:\Users\...) isn't valid *inside* a Linux container at
    # all - the container side must be a fixed, always-valid Linux path.
    command = docker_client.process_command(tmp_path)

    assert f"{tmp_path}:{tmp_path}" not in command
    assert f"{tmp_path}:/workspace" in command


def test_process_command_omits_user_flag_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr("os.getuid", raising=False)

    command = docker_client.process_command(tmp_path)

    assert "--user" not in command


def test_process_command_matches_host_user_on_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not hasattr(__import__("os"), "getuid"):
        pytest.skip("no os.getuid on this platform")

    command = docker_client.process_command(tmp_path)

    assert "--user" in command


def _write_config(project_dir: Path, output_datafile: str = "processed/demo") -> None:
    (project_dir / "config.toml").write_text(f'[steps.output]\noutput_datafile = "{output_datafile}"\n')


def test_merge_mfdata_command_uses_output_datafile_directory(tmp_path: Path) -> None:
    _write_config(tmp_path, output_datafile="processed/demo")

    command = docker_client.merge_mfdata_command(tmp_path)

    assert command[-2:] == ["merge-mfdata", "processed"]


def test_merge_mfdata_command_handles_output_datafile_with_no_subfolder(tmp_path: Path) -> None:
    _write_config(tmp_path, output_datafile="demo")

    command = docker_client.merge_mfdata_command(tmp_path)

    assert command[-2:] == ["merge-mfdata", "."]


def test_make_montage_command_passes_stats_file_and_default_output_filename(tmp_path: Path) -> None:
    command = docker_client.make_montage_command(tmp_path, "processed/demo-STATS.nc")

    assert command[-4:] == ["make-montage", "processed/demo-STATS.nc", "--output-filename", "montage.png"]


def test_make_montage_command_passes_a_custom_output_filename(tmp_path: Path) -> None:
    command = docker_client.make_montage_command(tmp_path, "processed/demo-STATS.nc", output_filename="filtered.png")

    assert command[-1] == "filtered.png"


def test_make_montage_command_omits_filter_flag_by_default(tmp_path: Path) -> None:
    command = docker_client.make_montage_command(tmp_path, "processed/demo-STATS.nc")

    assert "--filter-variable" not in command


def test_make_montage_command_passes_filter_variable(tmp_path: Path) -> None:
    command = docker_client.make_montage_command(
        tmp_path, "processed/demo-STATS.nc", filter_variable=("depth", 1.5, 10.0)
    )

    assert command[-4:] == ["--filter-variable", "depth", "1.5", "10.0"]


def test_export_to_ecotaxa_command_passes_stats_and_export_filenames(tmp_path: Path) -> None:
    command = docker_client.export_to_ecotaxa_command(tmp_path, "processed/demo-STATS.nc", "ecotaxa_export.zip")

    assert command[-3:] == ["export-to-ecotaxa", "processed/demo-STATS.nc", "ecotaxa_export.zip"]


def test_export_to_ecotaxa_command_passes_filter_variable(tmp_path: Path) -> None:
    command = docker_client.export_to_ecotaxa_command(
        tmp_path, "processed/demo-STATS.nc", "ecotaxa_export.zip", filter_variable=("depth", 1.5, 10.0)
    )

    assert command[-4:] == ["--filter-variable", "depth", "1.5", "10.0"]


def _write_aux_data_file(path: Path, names: list[str]) -> None:
    path.write_text(
        "% COMMENT LINE\n% COMMENT LINE\n"
        + ("," * len(names))
        + "\n"
        + ("," * len(names))
        + "\n"
        + ",".join(names)
        + "\n2022-06-08T18:40:00.00000,0.0,5.0\n"
    )


def test_aux_data_columns_reads_names_excluding_time(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[steps.output]\noutput_datafile = "processed/demo"\nauxillary_data_file = "aux.csv"\n'
    )
    _write_aux_data_file(tmp_path / "aux.csv", ["time", "depth", "temperature"])

    assert docker_client.aux_data_columns(tmp_path) == ["depth", "temperature"]


def test_aux_data_columns_empty_when_not_configured(tmp_path: Path) -> None:
    _write_config(tmp_path)

    assert docker_client.aux_data_columns(tmp_path) == []


def test_aux_data_columns_empty_when_file_missing(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[steps.output]\noutput_datafile = "processed/demo"\nauxillary_data_file = "does-not-exist.csv"\n'
    )

    assert docker_client.aux_data_columns(tmp_path) == []


def test_stats_filename_reads_output_datafile_from_config(tmp_path: Path) -> None:
    _write_config(tmp_path, output_datafile="processed/demo")

    assert docker_client.stats_filename(tmp_path) == "processed/demo-STATS.nc"


def test_output_directory_reads_output_datafile_directory(tmp_path: Path) -> None:
    _write_config(tmp_path, output_datafile="processed/demo")

    assert docker_client.output_directory(tmp_path) == tmp_path / "processed"


def test_output_directory_handles_output_datafile_with_no_subfolder(tmp_path: Path) -> None:
    _write_config(tmp_path, output_datafile="demo")

    assert docker_client.output_directory(tmp_path) == tmp_path / "."


def test_output_uses_append_defaults_to_true_when_key_unset(tmp_path: Path) -> None:
    _write_config(tmp_path)

    assert docker_client.output_uses_append(tmp_path) is True


def test_output_uses_append_reads_the_configured_value(tmp_path: Path) -> None:
    tmp_path.joinpath("config.toml").write_text('[steps.output]\noutput_datafile = "processed/demo"\nappend = false\n')

    assert docker_client.output_uses_append(tmp_path) is False


def test_output_uses_append_defaults_to_true_for_an_invalid_project(tmp_path: Path) -> None:
    assert docker_client.output_uses_append(tmp_path) is True


def test_pixel_size_reads_general_config(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[general]\npixel_size = 24\n")

    assert docker_client.pixel_size(tmp_path) == 24


def test_image_for_version_adds_back_the_v_prefix(tmp_path: Path) -> None:
    assert docker_client.image_for_version("9.16.20") == "ghcr.io/sintef/pyopia:v9.16.20"


def test_image_for_version_falls_back_to_default_when_none() -> None:
    assert docker_client.image_for_version(None) == docker_client.PYOPIA_IMAGE


def test_image_for_version_ignores_version_when_overridden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYOPIA_GUI_DOCKER_IMAGE", "ghcr.io/sintef/pyopia:latest")

    assert docker_client.image_for_version("9.16.20") == "ghcr.io/sintef/pyopia:latest"


def test_image_for_version_runs_the_pinned_nst_build_by_tag_and_digest() -> None:
    image = docker_client.image_for_version(docker_client.NST_VERSION)

    assert image.startswith("ghcr.io/nimmo-smith-technologies/pyopia-nst:2.20.0.6@sha256:")
    assert docker_client.image_version(image) == "2.20.0.6"


def test_centred_background_problem_only_when_enabled_with_several_processors() -> None:
    config = {"steps": {"background": {"pipeline_class": "pyopia.background.CorrectBackgroundCentred"}}}

    assert "background" in docker_client.centred_background_problem(config, 2)
    assert docker_client.centred_background_problem(config, 1) is None
    assert docker_client.centred_background_problem({"steps": {"background": {"pipeline_class": "x.Y"}}}, 4) is None


def test_docker_limits_reads_cpus_and_memory_from_docker_info(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert command[:2] == ["docker", "info"]
        return subprocess.CompletedProcess(command, 0, stdout="22 66000000000\n", stderr="")

    monkeypatch.setattr(docker_client.subprocess, "run", fake_run)

    assert docker_client.docker_limits() == docker_client.DockerLimits(cpus=22, memory_bytes=66000000000)


def test_docker_limits_is_none_when_docker_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        docker_client.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", "down")
    )

    assert docker_client.docker_limits() is None


@pytest.mark.parametrize(
    ("cpus", "memory_gib", "expected"),
    [(22, 62, 8), (4, 62, 2), (64, 16, 2), (2, 4, 1)],
)
def test_max_processors_is_bounded_by_cpus_and_by_memory(cpus: int, memory_gib: int, expected: int) -> None:
    limits = docker_client.DockerLimits(cpus=cpus, memory_bytes=memory_gib * 1024**3)

    assert docker_client.max_processors(limits) == expected


def test_process_command_caps_the_container_at_most_of_dockers_resources_with_no_swap(tmp_path: Path) -> None:
    limits = docker_client.DockerLimits(cpus=10, memory_bytes=10 * 1024**3)

    command = docker_client.process_command(tmp_path, limits=limits)

    memory = str(int(0.8 * 10 * 1024**3))
    assert command[command.index("--cpus") + 1] == "8"
    assert command[command.index("--memory") + 1] == memory
    assert command[command.index("--memory-swap") + 1] == memory
    assert "--cpus" not in docker_client.process_command(tmp_path)


def test_interpret_failure_blames_memory_not_the_network_for_a_quiet_processing_run() -> None:
    lines = ["No output received for 600s - this usually means a network operation has stalled. Stopping."]

    assert "run out of memory" in docker_client.interpret_failure(lines, during_processing=True)
    assert "network" in docker_client.interpret_failure(lines)


def test_docs_url_links_pyopia_classes_only() -> None:
    assert (
        docker_client.docs_url("pyopia.process.Segment")
        == "https://pyopia.readthedocs.io/en/stable/api.html#pyopia.process.Segment"
    )
    assert docker_client.docs_url("my_module.MyStep") is None


def test_docs_version_note_only_when_the_project_is_older_than_the_newest_release() -> None:
    assert "v2.18.0" in docker_client.docs_version_note("2.17.0", "2.18.0")
    assert docker_client.docs_version_note("2.18.0", "2.18.0") is None
    assert docker_client.docs_version_note(None, "2.18.0") is None
    assert docker_client.docs_version_note("2.17.0", None) is None


def test_nearest_available_version_picks_the_smallest_at_or_above_pinned() -> None:
    assert docker_client.nearest_available_version("2.16.15", ["2.17.0", "2.16.20", "2.16.16"]) == "2.16.16"


def test_nearest_available_version_falls_back_to_newest_when_all_are_older() -> None:
    assert docker_client.nearest_available_version("9.9.9", ["2.17.0", "2.16.20"]) == "2.17.0"


def _fake_response(payload: object) -> io.BytesIO:
    return io.BytesIO(json.dumps(payload).encode())


def test_list_available_versions_sorts_newest_first_and_skips_non_version_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Real tags observed on ghcr.io/sintef/pyopia mix "v"-prefixed and (at least once)
    # capitalised "V"-prefixed - both must resolve to the same bare version.
    def fake_urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        if "token" in request.full_url:
            return _fake_response({"token": "fake-token"})
        return _fake_response({"tags": ["latest", "main", "v9.16.20", "V9.16.23", "9.9.1"]})

    monkeypatch.setattr(docker_client.urllib.request, "urlopen", fake_urlopen)

    assert docker_client.list_available_versions() == ["9.16.23", "9.16.20", "9.9.1"]


def test_list_available_versions_returns_empty_on_network_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_url_error(request: urllib.request.Request, timeout: float) -> None:
        raise URLError("offline")

    monkeypatch.setattr(docker_client.urllib.request, "urlopen", raise_url_error)

    assert docker_client.list_available_versions() == []


def test_list_available_versions_returns_empty_on_unexpected_response(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
        if "token" in request.full_url:
            return _fake_response({"token": "fake-token"})
        return _fake_response({"unexpected": "shape"})

    monkeypatch.setattr(docker_client.urllib.request, "urlopen", fake_urlopen)

    assert docker_client.list_available_versions() == []


def test_read_pinned_version_returns_none_when_no_stats_file_yet(tmp_path: Path) -> None:
    _write_config(tmp_path)

    assert docker_client.read_pinned_version(tmp_path) is None


def test_read_pinned_version_returns_none_for_invalid_project(tmp_path: Path) -> None:
    assert docker_client.read_pinned_version(tmp_path) is None


def test_read_pinned_version_reads_version_from_existing_stats_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path, output_datafile="processed/demo")
    stats_path = tmp_path / "processed" / "demo-STATS.nc"
    stats_path.parent.mkdir(parents=True)
    stats_path.write_bytes(b"")

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, returncode=0, stdout="9.16.23\n")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.read_pinned_version(tmp_path) == "9.16.23"


def test_read_pinned_version_returns_none_when_docker_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path, output_datafile="processed/demo")
    stats_path = tmp_path / "processed" / "demo-STATS.nc"
    stats_path.parent.mkdir(parents=True)
    stats_path.write_bytes(b"")

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, returncode=1, stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.read_pinned_version(tmp_path) is None


def test_write_config_round_trips_through_read(tmp_path: Path) -> None:
    original = {"general": {"pixel_size": 24.5}, "steps": {"output": {"output_datafile": "processed/demo"}}}

    docker_client.write_config(tmp_path, original)

    assert docker_client._load_config(tmp_path, "config.toml") == original


def test_write_config_overwrites_existing_file(tmp_path: Path) -> None:
    _write_config(tmp_path, output_datafile="old/path")

    docker_client.write_config(tmp_path, {"steps": {"output": {"output_datafile": "new/path"}}})

    assert docker_client._output_datafile(tmp_path, "config.toml") == "new/path"


def test_write_size_distribution_csv_writes_a_header_and_the_bins(tmp_path: Path) -> None:
    csv_path = tmp_path / "size_distribution.csv"

    docker_client.write_size_distribution_csv(str(csv_path), [2.72, 3.21], [0, 5])

    assert csv_path.read_text().splitlines() == ["diameter_um,particle_count", "2.72,0", "3.21,5"]


def test_set_step_enabled_false_moves_a_step_from_steps_to_disabled() -> None:
    config = {
        "steps": {
            "classifier": {"pipeline_class": "pyopia.classify.Classify", "model_path": ""},
            "segmentation": {"pipeline_class": "pyopia.process.Segment"},
        }
    }

    new_config = docker_client.set_step_enabled(config, "classifier", enabled=False)

    assert new_config["steps"] == {"segmentation": {"pipeline_class": "pyopia.process.Segment"}}
    assert new_config["steps_disabled"] == {
        "classifier": {"pipeline_class": "pyopia.classify.Classify", "model_path": ""}
    }


def test_set_step_enabled_true_moves_a_step_from_disabled_to_steps() -> None:
    config = {
        "steps": {"segmentation": {"pipeline_class": "pyopia.process.Segment"}},
        "steps_disabled": {"classifier": {"pipeline_class": "pyopia.classify.Classify", "model_path": "m.keras"}},
    }

    new_config = docker_client.set_step_enabled(config, "classifier", enabled=True)

    assert new_config["steps"] == {
        "segmentation": {"pipeline_class": "pyopia.process.Segment"},
        "classifier": {"pipeline_class": "pyopia.classify.Classify", "model_path": "m.keras"},
    }
    assert new_config["steps_disabled"] == {}


def test_set_step_enabled_is_a_no_op_when_step_is_absent_from_the_source_table() -> None:
    config = {"steps": {"segmentation": {"pipeline_class": "pyopia.process.Segment"}}}

    new_config = docker_client.set_step_enabled(config, "classifier", enabled=False)

    assert new_config == config


def test_set_step_enabled_does_not_mutate_the_input() -> None:
    config = {"steps": {"classifier": {"pipeline_class": "pyopia.classify.Classify"}}}
    original = json.loads(json.dumps(config))

    docker_client.set_step_enabled(config, "classifier", enabled=False)

    assert config == original


def test_parse_numpydoc_params_extracts_names_and_descriptions() -> None:
    doc = """Summary line.

    Parameters
    ----------
    threshold : float, optional
        segmentation threshold, by default 0.98
    fill_holes : bool
        fills holes if True

    Returns
    -------
    data : Data
        the result
    """

    params = docker_client.parse_numpydoc_params(inspect.cleandoc(doc))

    assert params == {
        "threshold": "segmentation threshold, by default 0.98",
        "fill_holes": "fills holes if True",
    }


def test_parse_numpydoc_params_returns_empty_for_no_docstring() -> None:
    assert docker_client.parse_numpydoc_params(None) == {}


def test_parse_numpydoc_params_returns_empty_when_no_parameters_section() -> None:
    doc = """Just a summary, no Parameters section at all.

    Returns
    -------
    data : Data
        the result
    """

    assert docker_client.parse_numpydoc_params(inspect.cleandoc(doc)) == {}


def test_parse_numpydoc_params_stops_at_the_next_section_when_last() -> None:
    # "Parameters" as the final section (no "Returns" after it) - end should be len(lines),
    # not crash or swallow trailing unrelated content.
    doc = """Summary.

    Parameters
    ----------
    average_window : int
        number of images to use
    """

    assert docker_client.parse_numpydoc_params(inspect.cleandoc(doc)) == {"average_window": "number of images to use"}


def test_docstring_summary_stops_at_the_first_blank_line() -> None:
    doc = """A step that merges holo-specific statistics into output stats.

    Parameters
    ----------
    None
    """

    assert (
        docker_client.docstring_summary(inspect.cleandoc(doc))
        == "A step that merges holo-specific statistics into output stats."
    )


def test_docstring_summary_strips_sphinx_cross_reference_markup() -> None:
    doc = "A class that calls :func:`pyopia.background.correct_im_accurate` internally."

    assert (
        docker_client.docstring_summary(doc) == "A class that calls pyopia.background.correct_im_accurate internally."
    )


def test_docstring_summary_returns_empty_string_for_no_docstring() -> None:
    assert docker_client.docstring_summary(None) == ""


def test_introspect_config_steps_returns_empty_dict_on_docker_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path)

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, returncode=1, stdout="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.introspect_config_steps(tmp_path) == {}


def test_introspect_config_steps_returns_empty_dict_on_unparseable_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path)

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, returncode=0, stdout="not json")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.introspect_config_steps(tmp_path) == {}


def test_introspect_config_steps_parses_json_from_the_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path)
    # {"steps": {...}, "steps_disabled": {...}} - both the active and disabled tables
    # are introspected by the container script, under separate keys.
    expected = {
        "steps": {"segmentation": {"pipeline_class": "pyopia.process.Segment", "fields": [{"name": "threshold"}]}},
        "steps_disabled": {
            "classifier": {"pipeline_class": "pyopia.classify.Classify", "fields": [{"name": "model_path"}]}
        },
    }

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert "--entrypoint" in command
        return subprocess.CompletedProcess(command, returncode=0, stdout=json.dumps(expected))

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.introspect_config_steps(tmp_path) == expected


def test_verify_step_constructs_returns_none_on_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert "--entrypoint" in command
        return subprocess.CompletedProcess(command, returncode=0, stdout=json.dumps({"error": None}))

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.verify_step_constructs(tmp_path, "pyopia.classify.Classify", {"model_path": "m.keras"}) is None


def test_verify_step_constructs_returns_the_construction_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        error = "TypeError: expected str, bytes or os.PathLike object, not NoneType"
        return subprocess.CompletedProcess(command, returncode=0, stdout=json.dumps({"error": error}))

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = docker_client.verify_step_constructs(tmp_path, "pyopia.classify.Classify", {})

    assert result == "TypeError: expected str, bytes or os.PathLike object, not NoneType"


def test_verify_step_constructs_reports_a_docker_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, returncode=1, stdout="", stderr="boom")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.verify_step_constructs(tmp_path, "pyopia.classify.Classify", {}) == "boom"


def test_resolve_pipeline_class_imports_and_returns_the_named_class() -> None:
    assert docker_client.resolve_pipeline_class("pathlib.PurePosixPath") is __import__("pathlib").PurePosixPath


def test_write_config_leaves_the_existing_file_untouched_when_it_cannot_be_serialised(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[general]\nraw_files = 'a/*.silc'\n")

    with pytest.raises(TypeError):
        docker_client.write_config(tmp_path, {"general": {"raw_files": None}})

    assert docker_client.load_config(tmp_path) == {"general": {"raw_files": "a/*.silc"}}
    assert [p.name for p in tmp_path.iterdir()] == ["config.toml"]


def test_thumbnail_path_serves_browser_viewable_extensions_directly(tmp_path: Path) -> None:
    raw_path = tmp_path / "images" / "frame.png"

    assert docker_client.thumbnail_path(tmp_path, raw_path) == raw_path


def test_thumbnail_path_uses_cache_folder_for_other_extensions(tmp_path: Path) -> None:
    raw_path = tmp_path / "images" / "frame.silc"

    result = docker_client.thumbnail_path(tmp_path, raw_path)

    assert result == tmp_path / docker_client.THUMBNAIL_DIR_NAME / "images__frame.png"


def test_thumbnail_path_differs_for_same_named_files_in_different_folders(tmp_path: Path) -> None:
    first = docker_client.thumbnail_path(tmp_path, tmp_path / "day1" / "0001.pgm")
    second = docker_client.thumbnail_path(tmp_path, tmp_path / "day2" / "0001.pgm")

    assert first != second


async def test_generate_thumbnails_skips_docker_entirely_for_browser_viewable_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail_if_called(command: list[str], on_line: Callable[[str], None]) -> int:
        raise AssertionError("should not shell out to Docker for an already-viewable file")

    monkeypatch.setattr(docker_client, "run_streamed", fail_if_called)
    raw_path = tmp_path / "images" / "frame.png"

    assert await docker_client.generate_thumbnails(tmp_path, [raw_path]) == {}


async def test_generate_thumbnails_returns_an_error_per_file_on_docker_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        return 1

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    raw_path = tmp_path / "images" / "frame.silc"

    errors = await docker_client.generate_thumbnails(tmp_path, [raw_path])

    assert str(raw_path) in errors


async def test_generate_thumbnails_reports_progress_and_maps_container_errors_back_to_host_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok_path = tmp_path / "images" / "ok.silc"
    bad_path = tmp_path / "images" / "bad.silc"
    progress_calls: list[tuple[int, int]] = []
    done_calls: list[tuple[Path, str | None]] = []

    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        # The container only ever sees /workspace-relative paths, not the host ones.
        on_line(
            "THUMBNAIL_DONE "
            + json.dumps({"done": 1, "total": 2, "raw_path": "/workspace/images/ok.silc", "error": None})
        )
        on_line(
            "THUMBNAIL_DONE "
            + json.dumps({"done": 2, "total": 2, "raw_path": "/workspace/images/bad.silc", "error": "OSError: boom"})
        )
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)

    errors = await docker_client.generate_thumbnails(
        tmp_path,
        [ok_path, bad_path],
        on_progress=lambda done, total: progress_calls.append((done, total)),
        on_image_done=lambda raw_path, error: done_calls.append((raw_path, error)),
    )

    assert errors == {str(bad_path): "OSError: boom"}
    assert progress_calls == [(1, 2), (2, 2)]
    assert done_calls == [(ok_path, None), (bad_path, "OSError: boom")]


@pytest.mark.parametrize(("file_count", "expected"), [(10, 5), (11, 5), (3, 1), (1, 1)])
def test_max_chunks_for_files_is_half_the_files_but_at_least_one(file_count: int, expected: int) -> None:
    assert docker_client.max_chunks_for_files(file_count) == expected


def test_classifier_problem_flags_an_enabled_classifier_without_a_model_path() -> None:
    config = {"steps": {"classifier": {"pipeline_class": "pyopia.classify.Classify", "normalize_intensity": True}}}

    assert "classifier step has no model_path" in docker_client.classifier_problem(config)
    config["steps"]["classifier"]["model_path"] = "model.keras"
    assert docker_client.classifier_problem(config) is None


def test_classifier_problem_ignores_a_disabled_classifier_and_other_steps() -> None:
    config = {
        "steps": {"segmentation": {"pipeline_class": "pyopia.process.Segment"}},
        "steps_disabled": {"classifier": {"pipeline_class": "pyopia.classify.Classify"}},
    }

    assert docker_client.classifier_problem(config) is None


def test_validate_project_missing_config(tmp_path: Path) -> None:
    assert docker_client.validate_project(tmp_path) == f"No config.toml found in {tmp_path}"


def test_validate_project_invalid_toml(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("this is not valid toml [[[")

    error = docker_client.validate_project(tmp_path)

    assert error is not None
    assert "isn't valid TOML" in error


def test_validate_project_missing_output_datafile_key(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[general]\nraw_files = 'images/*.silc'\n")

    error = docker_client.validate_project(tmp_path)

    assert error is not None
    assert "output_datafile" in error


def test_validate_project_explains_a_byte_order_mark(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_bytes(b"\xef\xbb\xbf[general]\npixel_size = 24\n")

    error = docker_client.validate_project(tmp_path)

    assert error is not None
    assert "byte-order mark" in error


def test_validate_project_explains_a_file_that_is_not_utf8(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_bytes("[general]\n# caf\xe9\n".encode("latin-1"))

    error = docker_client.validate_project(tmp_path)

    assert error is not None
    assert "UTF-8" in error


def test_validate_project_valid_config(tmp_path: Path) -> None:
    _write_config(tmp_path)

    assert docker_client.validate_project(tmp_path) is None


def test_interpret_failure_recognises_real_denied_pull_output() -> None:
    # Actual output captured from `docker run` against the currently-private ghcr.io/sintef/pyopia.
    lines = [
        "Unable to find image 'ghcr.io/sintef/pyopia:latest' locally",
        "docker: Error response from daemon: error from registry: denied",
        "denied",
    ]

    message = docker_client.interpret_failure(lines)

    assert message is not None
    assert docker_client.PYOPIA_IMAGE in message


def test_interpret_failure_names_the_actual_image_that_failed_to_pull() -> None:
    # A pull failure for a specific pinned version (not the default image) must name that
    # version, not always blame the default - otherwise the message points at the wrong image.
    lines = ["docker: Error response from daemon: error from registry: denied"]

    message = docker_client.interpret_failure(lines, "ghcr.io/sintef/pyopia:v2.16.15")

    assert message is not None
    assert "ghcr.io/sintef/pyopia:v2.16.15" in message
    assert docker_client.PYOPIA_IMAGE not in message


def test_interpret_failure_recognises_pull_access_denied() -> None:
    lines = ["docker: pull access denied for pyopia, repository does not exist or may require 'docker login'"]

    assert docker_client.interpret_failure(lines) is not None


def test_interpret_failure_recognises_daemon_unreachable() -> None:
    lines = ["Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"]

    assert docker_client.interpret_failure(lines) is not None


def test_interpret_failure_explains_ecotaxa_export_on_results_without_a_classifier() -> None:
    # Excerpt of real `export-to-ecotaxa` output on holo stats (no probability_* columns).
    lines = [
        "CREATING ECOTAXA BUNDLE",
        "╭───────────────────── Traceback (most recent call last) ──────────────────────╮",
        "│ /usr/local/lib/python3.12/site-packages/pyopia/dataexport/ecotaxa.py:147 in  │",
        "│ create_bundle                                                                │",
        "│ /usr/local/lib/python3.12/site-packages/pyopia/statistics.py:1235 in         │",
        "│ add_best_guesses_to_stats                                                    │",
        "ValueError: zero-size array to reduction operation minimum which has no identity",
    ]

    message = docker_client.interpret_failure(lines)

    assert message is not None
    assert "without a classifier" in message


def test_interpret_failure_leaves_the_same_numpy_error_elsewhere_unexplained() -> None:
    lines = ["ValueError: zero-size array to reduction operation minimum which has no identity"]

    assert docker_client.interpret_failure(lines) is None


def test_interpret_failure_does_not_blame_a_successful_pull_for_a_later_stall() -> None:
    # Real case: Docker always prints "Unable to find image ... locally" on any
    # first-time run, pull or no pull failure - it's not itself a failure signal.
    # A run that pulled fine and then stalled during the *next* step (e.g. PyOPIA's
    # own silent, unprogressed example-data download) must be reported as a stall,
    # not misdiagnosed as a failed image pull.
    lines = [
        "Unable to find image 'ghcr.io/sintef/pyopia:latest' locally",
        "latest: Pulling from sintef/pyopia",
        "Pull complete",
        "Status: Downloaded newer image for ghcr.io/sintef/pyopia:latest",
        "No output received for 600s - this usually means a network operation "
        "(like pulling the Docker image) has stalled. Stopping.",
    ]

    message = docker_client.interpret_failure(lines)

    assert message is not None
    assert "stalled" in message
    assert "Couldn't pull" not in message


def test_interpret_failure_recognises_stall() -> None:
    lines = [
        "No output received for 180s - this usually means a network operation "
        "(like pulling the Docker image) has stalled. Stopping."
    ]

    assert docker_client.interpret_failure(lines) is not None


def test_interpret_failure_returns_none_for_unrecognised_output() -> None:
    lines = ["PYOPIA VERSION 9.16.23", "LOAD CONFIG", "some unrelated error nobody has seen before"]

    assert docker_client.interpret_failure(lines) is None


def test_interpret_thumbnail_error_recognises_a_load_class_format_mismatch() -> None:
    # The real error a mismatched steps.load.pipeline_class produces (e.g. holo's Load
    # pointed at silcam .silc files) - imageio can't recognise the raw format at all.
    error = "OSError: Could not find a backend to open `/workspace/images/foo.silc`` with iomode `r`."

    hint = docker_client.interpret_thumbnail_error(error)

    assert hint is not None
    assert "load step doesn't match" in hint


def test_interpret_thumbnail_error_returns_none_for_unrecognised_error() -> None:
    assert docker_client.interpret_thumbnail_error("PermissionError: something else entirely") is None


def test_required_background_context_reads_average_window() -> None:
    config = {"steps": {"bg": {"pipeline_class": "pyopia.background.CorrectBackgroundAccurate", "average_window": 5}}}

    assert docker_client.required_background_context(config) == 5


def test_required_background_context_defaults_to_one_when_average_window_unset() -> None:
    config = {"steps": {"bg": {"pipeline_class": "pyopia.background.CorrectBackgroundAccurate"}}}

    assert docker_client.required_background_context(config) == 1


def test_required_background_context_is_zero_when_no_background_step_configured() -> None:
    config = {"steps": {"segmentation": {"pipeline_class": "pyopia.process.Segment"}}}

    assert docker_client.required_background_context(config) == 0


def _paths(*names: str) -> list[Path]:
    return [Path(name) for name in names]


def test_select_background_context_prefers_preceding_files() -> None:
    raw_paths = _paths("a", "b", "c", "d", "e", "f")

    context = docker_client.select_background_context(raw_paths, Path("e"), 3)

    assert context == _paths("b", "c", "d")


def test_select_background_context_falls_back_to_following_files_near_the_start() -> None:
    # Only "a" precedes "b" - not enough on its own for a window of 3, so it fills
    # the rest from the nearest files *after* the sample instead (not symmetric).
    raw_paths = _paths("a", "b", "c", "d", "e")

    context = docker_client.select_background_context(raw_paths, Path("b"), 3)

    assert context == _paths("a", "c", "d")


def test_select_background_context_uses_only_following_files_for_the_very_first_sample() -> None:
    raw_paths = _paths("a", "b", "c", "d")

    context = docker_client.select_background_context(raw_paths, Path("a"), 3)

    assert context == _paths("b", "c", "d")


def test_select_background_context_returns_empty_when_dataset_too_small() -> None:
    raw_paths = _paths("a", "b", "c")

    context = docker_client.select_background_context(raw_paths, Path("a"), 3)

    assert context == []


def test_select_background_context_returns_empty_when_sample_not_in_raw_paths() -> None:
    raw_paths = _paths("a", "b", "c", "d", "e")

    context = docker_client.select_background_context(raw_paths, Path("not-there"), 2)

    assert context == []


def test_list_raw_files_globs_a_normal_pattern(tmp_path: Path) -> None:
    (tmp_path / "images").mkdir()
    (tmp_path / "images" / "b.silc").write_bytes(b"")
    (tmp_path / "images" / "a.silc").write_bytes(b"")

    result = docker_client.list_raw_files(tmp_path, "images/*.silc")

    assert result == [tmp_path / "images" / "a.silc", tmp_path / "images" / "b.silc"]


def test_list_raw_files_reads_an_explicit_txt_filelist_in_written_order(tmp_path: Path) -> None:
    (tmp_path / "images").mkdir()
    (tmp_path / "raw_files_subset.txt").write_text("images/b.silc\nimages/a.silc\n")

    result = docker_client.list_raw_files(tmp_path, "raw_files_subset.txt")

    assert result == [tmp_path / "images" / "b.silc", tmp_path / "images" / "a.silc"]


@pytest.mark.parametrize(
    "pattern", ["/data/silcam/*.silc", "C:\\data\\*.silc", "~/data/*.silc", "../raw/*.silc", "a/../../raw/*"]
)
def test_raw_files_outside_the_project_are_reported_and_not_listed(tmp_path: Path, pattern: str) -> None:
    assert "outside the project folder" in docker_client.raw_files_problem(tmp_path, pattern)
    assert docker_client.list_raw_files(tmp_path, pattern) == []


@pytest.mark.parametrize("pattern", ["images/*.silc", "raw_files_subset.txt", "data/2026..08/*.silc"])
def test_raw_files_inside_the_project_are_not_a_problem(tmp_path: Path, pattern: str) -> None:
    assert docker_client.raw_files_problem(tmp_path, pattern) is None


def test_list_raw_files_returns_empty_for_a_missing_txt_filelist(tmp_path: Path) -> None:
    assert docker_client.list_raw_files(tmp_path, "raw_files_subset.txt") == []


def test_apply_raw_files_subset_writes_project_relative_paths_and_repoints_config(tmp_path: Path) -> None:
    (tmp_path / "images").mkdir()
    selected = [tmp_path / "images" / "a.silc", tmp_path / "images" / "b.silc"]
    config = {"general": {"raw_files": "images/*.silc"}}

    new_config = docker_client.apply_raw_files_subset(tmp_path, config, selected)

    assert new_config["general"]["raw_files"] == docker_client.RAW_FILES_SUBSET_FILENAME
    assert config["general"]["raw_files"] == "images/*.silc"  # input untouched
    subset_path = tmp_path / docker_client.RAW_FILES_SUBSET_FILENAME
    assert subset_path.read_text().splitlines() == ["images/a.silc", "images/b.silc"]


def test_apply_raw_files_subset_stashes_the_original_pattern_once(tmp_path: Path) -> None:
    config = {"general": {"raw_files": "images/*.silc"}}

    first = docker_client.apply_raw_files_subset(tmp_path, config, [])
    # A second subset, applied on top of the first, must not stash the subset
    # filename itself as the "original" to restore back to.
    docker_client.apply_raw_files_subset(tmp_path, first, [])

    assert docker_client.raw_files_original_pattern(tmp_path) == "images/*.silc"


def test_clear_raw_files_subset_restores_the_original_pattern_and_removes_files(tmp_path: Path) -> None:
    config = {"general": {"raw_files": "images/*.silc"}}
    subsetted = docker_client.apply_raw_files_subset(tmp_path, config, [])

    restored = docker_client.clear_raw_files_subset(tmp_path, subsetted)

    assert restored["general"]["raw_files"] == "images/*.silc"
    assert not (tmp_path / docker_client.RAW_FILES_SUBSET_FILENAME).exists()
    assert docker_client.raw_files_original_pattern(tmp_path) is None


def test_clear_raw_files_subset_is_a_noop_when_no_subset_was_applied(tmp_path: Path) -> None:
    config = {"general": {"raw_files": "images/*.silc"}}

    assert docker_client.clear_raw_files_subset(tmp_path, config) is None


def test_substitute_background_steps_replaces_a_configured_background_step() -> None:
    config = {
        "steps": {
            # Deliberately not named "correctbackground" - matching must go by
            # pipeline_class, not by the step's dict key name.
            "bg": {"pipeline_class": "pyopia.background.CorrectBackgroundAccurate", "average_window": 10}
        }
    }

    new_config, skipped = docker_client._substitute_background_steps(config)

    assert skipped is True
    assert new_config["steps"]["bg"] == {"pipeline_class": "pyopia.background.CorrectBackgroundNone"}


def test_substitute_background_steps_leaves_config_unchanged_when_none_configured() -> None:
    # Shaped like the silcam example config - no background step at all.
    config = {"steps": {"segmentation": {"pipeline_class": "pyopia.process.Segment", "threshold": 0.98}}}

    new_config, skipped = docker_client._substitute_background_steps(config)

    assert skipped is False
    assert new_config == config


def test_substitute_background_steps_matches_by_pipeline_class_not_step_name() -> None:
    # A step literally named "correctbackground" whose pipeline_class isn't actually
    # under pyopia.background.* should be left alone - name alone isn't a signal.
    config = {"steps": {"correctbackground": {"pipeline_class": "pyopia.process.Segment"}}}

    new_config, skipped = docker_client._substitute_background_steps(config)

    assert skipped is False
    assert new_config == config


def test_substitute_background_steps_does_not_mutate_the_input(tmp_path: Path) -> None:
    config = {"steps": {"bg": {"pipeline_class": "pyopia.background.CorrectBackgroundAccurate"}}}
    original = json.loads(json.dumps(config))

    docker_client._substitute_background_steps(config)

    assert config == original


def test_remove_output_steps_drops_a_configured_output_step() -> None:
    config = {
        "steps": {
            "segmentation": {"pipeline_class": "pyopia.process.Segment", "threshold": 0.5},
            "output": {"pipeline_class": "pyopia.io.StatsToDisc", "output_datafile": "processed/demo"},
        }
    }

    new_config = docker_client._remove_output_steps(config)

    assert new_config["steps"] == {"segmentation": {"pipeline_class": "pyopia.process.Segment", "threshold": 0.5}}


def test_remove_output_steps_leaves_config_unchanged_when_none_configured() -> None:
    config = {"steps": {"segmentation": {"pipeline_class": "pyopia.process.Segment"}}}

    new_config = docker_client._remove_output_steps(config)

    assert new_config == config


def test_remove_output_steps_matches_by_pipeline_class_not_step_name() -> None:
    # A step literally named "output" whose pipeline_class isn't actually under
    # pyopia.io.* should be left alone - name alone isn't a signal.
    config = {"steps": {"output": {"pipeline_class": "pyopia.process.Segment"}}}

    new_config = docker_client._remove_output_steps(config)

    assert new_config == config


def test_remove_output_steps_does_not_mutate_the_input() -> None:
    config = {"steps": {"output": {"pipeline_class": "pyopia.io.StatsToDisc"}}}
    original = json.loads(json.dumps(config))

    docker_client._remove_output_steps(config)

    assert config == original


async def test_preview_pipeline_returns_parsed_result_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {
        "ok": True,
        "particle_count": 3,
        "d50_microns": 42.5,
        "saturation": 12.0,
        "background_step_skipped": True,
        "run_id": "abc123ab",
        "overlay_filename": "overlay.png",
        "slice_filenames": None,
        "z_values": None,
    }

    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        on_line(json.dumps(payload))
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "frame.silc"

    result = await docker_client.preview_pipeline(tmp_path, {"steps": {}}, sample_path)

    assert result == {
        "ok": True,
        "particle_count": 3,
        "d50_microns": 42.5,
        "saturation": 12.0,
        "background_step_skipped": True,
        "overlay_path": tmp_path / docker_client.PREVIEW_DIR_NAME / "abc123ab" / "overlay.png",
        "slice_paths": None,
        "z_values": None,
    }


async def test_preview_pipeline_forwards_progress_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "ok": True,
        "particle_count": 0,
        "d50_microns": None,
        "saturation": None,
        "background_step_skipped": False,
        "run_id": "run00001",
        "overlay_filename": None,
        "slice_filenames": None,
        "z_values": None,
    }

    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        on_line("PREVIEW_PROGRESS Running pipeline step: segmentation")
        on_line(json.dumps(payload))
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "frame.silc"
    progress_messages: list[str] = []

    await docker_client.preview_pipeline(tmp_path, {"steps": {}}, sample_path, on_progress=progress_messages.append)

    assert progress_messages == ["Running pipeline step: segmentation"]


async def test_preview_pipeline_resolves_slice_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "ok": True,
        "particle_count": 0,
        "d50_microns": None,
        "saturation": None,
        "background_step_skipped": False,
        "run_id": "run00001",
        "overlay_filename": None,
        "slice_filenames": ["slice-0000.png", "slice-0001.png"],
        "z_values": [0.0, 0.5],
    }

    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        on_line(json.dumps(payload))
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "frame.pgm"

    result = await docker_client.preview_pipeline(tmp_path, {"steps": {}}, sample_path)

    run_dir = tmp_path / docker_client.PREVIEW_DIR_NAME / "run00001"
    assert result["slice_paths"] == [run_dir / "slice-0000.png", run_dir / "slice-0001.png"]
    assert result["z_values"] == [0.0, 0.5]
    assert result["overlay_path"] is None


async def test_preview_pipeline_returns_structured_pipeline_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"ok": False, "error": "ValueError: threshold must be between 0 and 1"}

    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        on_line(json.dumps(payload))
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "frame.silc"

    result = await docker_client.preview_pipeline(tmp_path, {"steps": {}}, sample_path)

    assert result == {"ok": False, "error": "ValueError: threshold must be between 0 and 1"}


async def test_preview_pipeline_returns_fallback_error_on_nonzero_returncode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        return 1

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "frame.silc"

    result = await docker_client.preview_pipeline(tmp_path, {"steps": {}}, sample_path)

    assert result == {"ok": False, "error": "Docker call failed - see the log for details"}


async def test_preview_pipeline_returns_fallback_error_on_unparseable_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        on_line("{not valid json")
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "frame.silc"

    result = await docker_client.preview_pipeline(tmp_path, {"steps": {}}, sample_path)

    assert result == {"ok": False, "error": "Docker call failed - see the log for details"}


async def test_preview_pipeline_encodes_config_as_json_argv_and_uses_posix_container_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {"steps": {"segmentation": {"pipeline_class": "pyopia.process.Segment", "threshold": 0.5}}}
    captured: dict[str, list[str]] = {}
    payload = {
        "ok": True,
        "particle_count": 0,
        "d50_microns": None,
        "saturation": None,
        "background_step_skipped": False,
        "run_id": "run00001",
        "overlay_filename": None,
        "slice_filenames": None,
        "z_values": None,
    }

    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        captured["command"] = command
        on_line(json.dumps(payload))
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "frame.silc"

    await docker_client.preview_pipeline(tmp_path, config, sample_path)

    command = captured["command"]
    assert json.dumps(config) in command
    # .as_posix(), not str() - same Windows-backslash fix already applied in
    # generate_thumbnails, for the same reason (relative_to() returns backslash-
    # separated components on Windows, which wouldn't match the real container path).
    assert "/workspace/images/frame.silc" in command


async def test_preview_pipeline_encodes_context_paths_as_json_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, list[str]] = {}
    payload = {
        "ok": True,
        "particle_count": 0,
        "d50_microns": None,
        "saturation": None,
        "background_step_skipped": False,
        "run_id": "run00001",
        "overlay_filename": None,
        "slice_filenames": None,
        "z_values": None,
    }

    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        captured["command"] = command
        on_line(json.dumps(payload))
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "D2.silc"
    context_paths = [tmp_path / "images" / "D0.silc", tmp_path / "images" / "D1.silc"]

    await docker_client.preview_pipeline(tmp_path, {"steps": {}}, sample_path, context_raw_paths=context_paths)

    command = captured["command"]
    assert json.dumps(["/workspace/images/D0.silc", "/workspace/images/D1.silc"]) in command


async def test_preview_pipeline_passes_no_context_when_none_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, list[str]] = {}
    payload = {
        "ok": True,
        "particle_count": 0,
        "d50_microns": None,
        "saturation": None,
        "background_step_skipped": False,
        "run_id": "run00001",
        "overlay_filename": None,
        "slice_filenames": None,
        "z_values": None,
    }

    async def fake_run_streamed(command: list[str], on_line: Callable[[str], None]) -> int:
        captured["command"] = command
        on_line(json.dumps(payload))
        return 0

    monkeypatch.setattr(docker_client, "run_streamed", fake_run_streamed)
    sample_path = tmp_path / "images" / "frame.silc"

    await docker_client.preview_pipeline(tmp_path, {"steps": {}}, sample_path)

    assert captured["command"][-1] == "[]"


def test_interpret_preview_error_has_no_recognised_patterns_yet() -> None:
    # Ships as an empty hook (see docker_client.interpret_preview_error's docstring) -
    # this just pins that behaviour so a future real pattern is added deliberately.
    assert docker_client.interpret_preview_error("anything at all") is None


def test_extract_pyopia_version_reads_real_process_output() -> None:
    # Actual first lines of `docker run ... process config.toml` output, captured earlier.
    lines = ["PYOPIA VERSION 9.16.23", "LOAD CONFIG", "OBTAIN IMAGE LIST"]

    assert docker_client.extract_pyopia_version(lines) == "9.16.23"


def test_extract_pyopia_version_returns_none_when_absent() -> None:
    lines = ["LOAD CONFIG", "OBTAIN IMAGE LIST"]

    assert docker_client.extract_pyopia_version(lines) is None


def test_check_docker_not_installed_when_docker_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("no docker")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.check_docker() is docker_client.DockerStatus.NOT_INSTALLED


def test_check_docker_not_running_when_daemon_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args, returncode=1)

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.check_docker() is docker_client.DockerStatus.NOT_RUNNING


def test_check_docker_not_running_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="docker", timeout=5)

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.check_docker() is docker_client.DockerStatus.NOT_RUNNING


def test_check_docker_available_when_docker_responds(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args, returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.check_docker() is docker_client.DockerStatus.AVAILABLE


def test_setup_guidance_is_empty_for_available_status() -> None:
    assert docker_client.setup_guidance(docker_client.DockerStatus.AVAILABLE) == ""


@pytest.mark.parametrize("os_name", ["Linux", "Darwin", "Windows", "SomeOtherOS"])
def test_setup_guidance_not_installed_is_non_empty_for_every_platform(
    monkeypatch: pytest.MonkeyPatch, os_name: str
) -> None:
    # Each platform is a genuinely distinct return statement here.
    monkeypatch.setattr(platform, "system", lambda: os_name)

    assert docker_client.setup_guidance(docker_client.DockerStatus.NOT_INSTALLED)


@pytest.mark.parametrize("os_name", ["Linux", "SomeOtherOS"])
def test_setup_guidance_not_running_is_non_empty(monkeypatch: pytest.MonkeyPatch, os_name: str) -> None:
    # Only two real branches for NOT_RUNNING (Linux vs. everything else) - Darwin/Windows
    # would just re-exercise the same "everything else" branch as SomeOtherOS.
    monkeypatch.setattr(platform, "system", lambda: os_name)

    assert docker_client.setup_guidance(docker_client.DockerStatus.NOT_RUNNING)


def test_setup_guidance_has_no_embedded_links(monkeypatch: pytest.MonkeyPatch) -> None:
    # A markdown link inside the native app's window would navigate the app's own
    # embedded webview away from itself, with no way back - any URL must come from
    # setup_guidance_url() instead, wired to open the OS's real browser.
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    assert "](http" not in docker_client.setup_guidance(docker_client.DockerStatus.NOT_INSTALLED)


def test_setup_guidance_url_is_none_when_available() -> None:
    assert docker_client.setup_guidance_url(docker_client.DockerStatus.AVAILABLE) is None


def test_setup_guidance_url_is_none_when_not_running() -> None:
    assert docker_client.setup_guidance_url(docker_client.DockerStatus.NOT_RUNNING) is None


def test_setup_guidance_url_is_none_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    # Linux install is a terminal command, not a webpage to link to.
    monkeypatch.setattr(platform, "system", lambda: "Linux")

    assert docker_client.setup_guidance_url(docker_client.DockerStatus.NOT_INSTALLED) is None


@pytest.mark.parametrize("os_name", ["Darwin", "Windows"])
def test_setup_guidance_url_points_at_docker_desktop(monkeypatch: pytest.MonkeyPatch, os_name: str) -> None:
    monkeypatch.setattr(platform, "system", lambda: os_name)

    assert (
        docker_client.setup_guidance_url(docker_client.DockerStatus.NOT_INSTALLED) == docker_client.DOCKER_DESKTOP_URL
    )


def test_setup_guidance_url_falls_back_for_unknown_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "SomeOtherOS")

    assert (
        docker_client.setup_guidance_url(docker_client.DockerStatus.NOT_INSTALLED)
        == docker_client.DOCKER_GET_STARTED_URL
    )


async def test_run_streamed_yields_lines_and_returns_exit_code() -> None:
    lines: list[str] = []
    command = [sys.executable, "-c", "print('first'); print('second')"]

    exit_code = await docker_client.run_streamed(command, lines.append)

    assert lines == ["first", "second"]
    assert exit_code == 0


async def test_run_streamed_returns_nonzero_exit_code_on_failure() -> None:
    command = [sys.executable, "-c", "import sys; sys.exit(3)"]

    exit_code = await docker_client.run_streamed(command, lambda _line: None)

    assert exit_code == 3


async def test_run_streamed_times_out_on_prolonged_inactivity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_client, "INACTIVITY_TIMEOUT_SECONDS", 0.2)
    lines: list[str] = []
    # Sleeps well past the (patched, tiny) inactivity timeout without printing anything -
    # simulates a genuinely stalled operation (e.g. a stuck image pull).
    command = [sys.executable, "-c", "import time; time.sleep(5)"]

    exit_code = await docker_client.run_streamed(command, lines.append)

    assert exit_code == -1
    assert any("No output received for" in line for line in lines)


def test_skipped_particles_reads_the_scaled_montage_warning() -> None:
    warning = (
        "33 of 53 particles could not be placed and were skipped - consider increasing msize to fit "
        "all particles (and, if comparing this montage against others via rel_scale, increase msize "
        "consistently for all of them)."
    )

    assert docker_client.skipped_particles(["LOAD STATS", warning, "STORING MONTAGE"]) == (33, 53)
    # Still found when the console wrapped the line mid-phrase.
    assert docker_client.skipped_particles(["33 of 53 particles could", "      not be placed and were skipped"]) == (
        33,
        53,
    )
    assert docker_client.skipped_particles(["LOAD STATS", "STORING MONTAGE"]) is None


def test_process_command_names_the_container_so_it_can_be_found_and_stopped(tmp_path: Path) -> None:
    command = docker_client.process_command(tmp_path, container_name="pyopia-gui-ab12")

    assert docker_client.container_name_in(command) == "pyopia-gui-ab12"
    assert docker_client.container_name_in(docker_client.process_command(tmp_path)) is None


def test_stop_container_uses_docker_stop_with_a_short_grace_period(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        seen.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert docker_client.stop_container("pyopia-gui-ab12")
    assert seen == [["docker", "stop", "--time", "2", "pyopia-gui-ab12"]]


def test_stop_container_reports_failure_when_the_container_is_already_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(command, 1))

    assert not docker_client.stop_container("pyopia-gui-ab12")


async def test_a_stalled_run_stops_its_container_not_just_the_docker_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Killing the `docker run` command alone leaves its container running and writing.
    stopped: list[str] = []
    killed: list[bool] = []

    class FakeStdout:
        async def readline(self) -> bytes:
            await asyncio.sleep(30)
            return b""

    class FakeProcess:
        stdout = FakeStdout()

        def kill(self) -> None:
            killed.append(True)

        async def wait(self) -> int:
            return -9

    async def fake_create_subprocess_exec(*args: str, **kwargs: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(docker_client, "INACTIVITY_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(docker_client, "stop_container", lambda name, *a, **k: stopped.append(name) or True)
    lines: list[str] = []

    exit_code = await docker_client.run_streamed(
        docker_client.process_command(tmp_path, container_name="pyopia-gui-ab12"), lines.append
    )

    assert exit_code == -1
    assert stopped == ["pyopia-gui-ab12"]
    assert killed == [True]


@pytest.mark.parametrize(
    "build",
    [
        lambda d: docker_client.init_project_command(d, "demo", image="img"),
        lambda d: docker_client.generate_config_command(
            d, "holo", "*.pgm", "model.keras", "processed", "demo", image="img"
        ),
        lambda d: docker_client.process_command(d, image="img"),
        lambda d: docker_client.merge_mfdata_command(d, image="img"),
        lambda d: docker_client.make_montage_command(d, "processed/demo-STATS.nc", image="img"),
        lambda d: docker_client.make_montage_scaled_command(d, "processed/demo-STATS.nc", image="img"),
        lambda d: docker_client.export_to_ecotaxa_command(d, "processed/demo-STATS.nc", "out.zip", image="img"),
    ],
)
def test_commands_whose_output_is_shown_tell_pyopia_the_console_is_wide(
    tmp_path: Path, build: Callable[[Path], list[str]]
) -> None:
    # Without it PyOPIA's console logging wraps every line at the 80 columns a container
    # with no terminal defaults to.
    (tmp_path / "config.toml").write_text('[steps.output]\noutput_datafile = "processed/demo"\n')
    command = build(tmp_path)

    env_index = command.index("COLUMNS=140")
    assert command[env_index - 1] == "-e"
    assert env_index < command.index("img")
