# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 Nimmo Smith Technologies Limited

import asyncio
import json
import math
import os
import re
import secrets
import shutil
import time
import tomllib
import webbrowser
from collections.abc import Awaitable, Callable
from pathlib import Path

import tomli_w
from nicegui import background_tasks, ui
from nicegui import run as nicegui_run
from nicegui.events import ValueChangeEventArguments

from pyopia_gui import __version__, docker_client, run_lock, version_check
from pyopia_gui._logo import LOGO_DATA_URI

# Overridable via env var, same pattern as docker_client.PYOPIA_IMAGE - not a
# user-facing feature, but the only way to override this at all: NiceGUI's test
# harness (nicegui.testing.user_plugin) runs this whole file fresh per test via
# `runpy.run_path(..., run_name='__main__')`, an isolated execution disconnected
# from `sys.modules['pyopia_gui.main']` - a test monkeypatching this module's
# DEFAULT_PROJECT_DIR attribute directly has no effect on the app instance it's
# actually testing. os.environ is real process-wide global state, so it's the one
# thing a test can actually reach.
DEFAULT_PROJECT_DIR = Path(
    os.environ.get("PYOPIA_GUI_DEFAULT_PROJECT_DIR", str(Path.home() / "pyopia-gui-projects" / "demo"))
)
SCALED_MONTAGE_FILENAME = "montage-scaled.png"
# Every montage file the Results tab can leave in a project folder (unfiltered, and filtered by
# aux data). Each has a .json beside it recording the options it was made with, so the controls
# show them again when the project is reopened - the scaled montage's also holds how many particles
# it couldn't fit, which PyOPIA reports only while generating it.
MONTAGE_FILENAMES = ("montage.png", "montage-filtered.png", SCALED_MONTAGE_FILENAME, "montage-scaled-filtered.png")
MONTAGE_SIZES = (512, 1024, 2048)  # canvas size in pixels; 1024 is PyOPIA's own default
REPO_URL = "https://github.com/nimmo-smith-technologies/pyopia-gui"
LICENSE_URL = f"{REPO_URL}/blob/main/LICENSE"
THIRD_PARTY_LICENSES_URL = f"{REPO_URL}/blob/main/THIRD_PARTY_LICENSES.md"

# Failure modes for reading a project's config/stats: a stats file still being written by
# a concurrent run or otherwise unreadable (OSError/ValueError), or a missing key or
# malformed config.toml (KeyError/TOMLDecodeError/TypeError, matching docker_client's own
# config-reading error handling).
_STATS_READ_ERRORS = (KeyError, ValueError, OSError, tomllib.TOMLDecodeError, TypeError)

# The `[general]` config keys the Configuration tab hand-labels itself, rather than
# introspecting - they're not tied to any pipeline_class (see docker_client's
# introspect_config_steps), so there's no class docstring to pull a description from.
_GENERAL_LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# The Configuration tab only offers an enable/disable switch for "classifier".
# PyOPIA's Pipeline.__init__ default `initial_steps=['initial', 'classifier',
# 'createbackground']` names two other steps that are *also* order-independent
# by the same mechanism (always constructed during __init__, regardless of dict
# position) - deliberately not offered as toggleable anyway:
# - "initial" (holo's Initial step) - always required when present. It sets up
#   `data['holo_recon_params']`, which Reconstruct needs; disabling it would
#   break every later holo step, not skip something optional.
# - "createbackground" - checked directly: no PyOPIA-shipped `generate_config`
#   (silcam/holo/uvp) ever emits a step with this name, and no class in the
#   codebase matches it either - it's a reserved default with nothing real to
#   attach a toggle to today.
# Every OTHER step is a real, sequential pipeline stage whose position matters
# (e.g. `reconstruct` must run before `segmentation`) - re-enabling one of those
# after disabling it can't be placed back at its correct position (TOML has no
# way to remember "this step's original position relative to steps in the
# *other* table" once it's moved out to steps_disabled and back).
_ORDER_INSENSITIVE_STEP_NAMES = frozenset({"classifier"})


def _toml_value_from_text(text: str) -> object:
    """Parse a single TOML value (e.g. `["a", "b"]`, `true`, `12`) typed as free text.

    Reuses TOML's own value grammar (via a throwaway `key = ...` wrapper) rather than
    hand-rolling a parser, so anything a real config.toml could hold (lists, inline
    tables, numbers, strings) round-trips the same way it would if hand-edited in a
    text editor.
    """
    return tomllib.loads(f"_ = {text}")["_"]


def _text_from_toml_value(value: object) -> str:
    """The inverse of `_toml_value_from_text` - how a non-scalar value is shown for editing."""
    return tomli_w.dumps({"_": value}).removeprefix("_ = ").strip()


def _enlargeable_image(path: Path) -> None:
    """Show the image at `path` at page width; clicking it opens it at its full pixel size."""
    small = ui.image(str(path)).classes("w-full max-w-2xl cursor-zoom-in")
    # force_reload: a regenerated file keeps the same URL, and the browser would otherwise
    # keep showing its cached copy of the previous one.
    small.force_reload()
    # The same URL the page itself requests for the small image (NiceGUI's reload marker is
    # `_nicegui_t`; the file is only served under it).
    full_src = f"{small.props['src']}?_nicegui_t={small.props['t']}"
    with ui.dialog().props("maximized") as dialog, ui.card().classes("w-full h-full"):
        with ui.scroll_area().classes("w-full grow"):
            ui.element("img").props(f'src="{full_src}" alt="{path.name}"').style("max-width: none")
        ui.button("Close", on_click=dialog.close)
    small.tooltip("Click to see it at full size")
    small.on("click", dialog.open)


def _images_phrase(analysed: int, total_raw: int | None, background_images: int) -> str:
    """Where a particle count came from, e.g. "across 25 of 35 raw images (10 used only to build
    the background, the rest had none detected)".

    `analysed` is how many images appear in the stats, `total_raw` how many raw files the project
    has (None if unknown) and `background_images` how many of a run's first images only build the
    background and so can't contribute particles - see `docker_client.required_background_context`.
    """
    if not total_raw or total_raw < analysed:
        return f"across {analysed} images with detected particles"
    if total_raw == analysed:
        return f"across all {total_raw} raw images"
    rest = total_raw - analysed
    background = min(background_images, rest)
    if not background:
        note = "the rest had none detected"
    elif background == rest:
        note = f"{background} used only to build the background"
    else:
        note = f"{background} used only to build the background, the rest had none detected"
    return f"across {analysed} of {total_raw} raw images ({note})"


def _filtered_save_name(filename: str, active_filter: tuple[str, float, float] | None) -> str:
    """The suggested filename for saving `filename` made with the aux-data `active_filter`
    (column, low, high) applied - e.g. `montage.png` filtered to depth 5-10 becomes
    `montage-depth_5_to_10.png`. Decimal points become "p" so the only dot is the
    extension's, and anything in the column name that isn't safe in a filename becomes "_"."""
    if not active_filter:
        return filename
    column, low, high = active_filter
    column = re.sub(r"[^A-Za-z0-9]+", "_", column).strip("_")
    low, high = (f"{value:.4g}".replace(".", "p") for value in (low, high))
    return f"{Path(filename).stem}-{column}_{low}_to_{high}{Path(filename).suffix}"


def _scaled_montage_save_name(rel_scale: object) -> str:
    """The suggested filename for saving a scaled montage made at `rel_scale`, e.g.
    `montage-scaled-rel0p4.png` - the decimal point becomes a "p" so the only dot is the
    extension's, which every file system and tool copes with."""
    if not isinstance(rel_scale, int | float) or isinstance(rel_scale, bool):
        return SCALED_MONTAGE_FILENAME
    stem = Path(SCALED_MONTAGE_FILENAME).stem
    return f"{stem}-rel{rel_scale:.4g}".replace(".", "p") + Path(SCALED_MONTAGE_FILENAME).suffix


def _read_montage_info(montage_path: Path) -> dict:
    """The options recorded beside `montage_path` when it was generated (and, for a scaled montage,
    "skipped"/"total" if some particles didn't fit). Empty if nothing usable was recorded."""
    try:
        data = json.loads(montage_path.with_suffix(".json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def _confirm_generate_config(project_dir: Path, config: dict) -> tuple[bool, dict[str, object] | None]:
    """Ask for the instrument type (and confirm-before-overwrite) for a fresh default config.

    Pre-fills from the project's existing config where possible - most projects only need
    to pick the instrument, not retype paths PyOPIA already knows about. Returns
    (confirmed, generate_config_command kwargs plus "classifier_enabled"); kwargs is None
    if cancelled.
    """
    general = config.get("general") if isinstance(config.get("general"), dict) else {}
    steps = config.get("steps") if isinstance(config.get("steps"), dict) else {}
    load_class = (steps.get("load") or {}).get("pipeline_class", "") if isinstance(steps.get("load"), dict) else ""
    default_instrument = next((i for i in ("silcam", "holo", "uvp") if i in load_class), "silcam")
    classifier_step = steps.get("classifier") if isinstance(steps.get("classifier"), dict) else {}
    existing_model_path = classifier_step.get("model_path", "")

    with ui.dialog() as dialog, ui.card():
        ui.label("Generate a default config.toml?").classes("text-lg font-medium")
        ui.label(
            "This overwrites the project's current config.toml with PyOPIA's own bare "
            "defaults for the instrument type chosen below. Any values you've customised - "
            "including ones added outside PyOPIA's defaults, like metadata/auxiliary-data "
            "file links - will be lost."
        ).classes("text-sm text-gray-500")
        instrument_select = ui.select(["silcam", "holo", "uvp"], value=default_instrument, label="Instrument type")
        instrument_select.classes("w-full")
        raw_files_input = ui.input("Raw files pattern", value=general.get("raw_files", "images/*.silc")).classes(
            "w-full"
        )
        classifier_checkbox = ui.checkbox("Enable particle classification", value=bool(existing_model_path))
        model_path_input = ui.input("Classifier model path", value=existing_model_path).classes("w-full")
        model_path_input.bind_visibility_from(classifier_checkbox, "value")
        model_path_input.tooltip(
            "Path to a .keras classifier model file, relative to the project folder - "
            "used for silcam, holo, and uvp alike"
        )
        outfolder_input = ui.input("Output folder", value="processed").classes("w-full")
        output_prefix_input = ui.input("Output filename prefix", value=project_dir.name).classes("w-full")

        def try_submit() -> None:
            if classifier_checkbox.value and not model_path_input.value.strip():
                ui.notify("Classifier model path is required when classification is enabled", type="negative")
                return
            dialog.submit(True)

        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=lambda: dialog.submit(False))
            ui.button("Generate", on_click=try_submit)
    confirmed = bool(await dialog)
    if not confirmed:
        return False, None
    return True, {
        "instrument": instrument_select.value,
        "raw_files": raw_files_input.value,
        "model_path": model_path_input.value if classifier_checkbox.value else "",
        "outfolder": outfolder_input.value,
        "output_prefix": output_prefix_input.value,
        "classifier_enabled": classifier_checkbox.value,
    }


def version_labels(options: list[str]) -> dict[str, str]:
    """Picker labels for PyOPIA versions, marking the pyopia-nst build."""
    return {v: f"{v} (pyopia-nst build)" if v == docker_client.NST_VERSION else v for v in options}


async def _confirm_create(project_dir: Path) -> tuple[bool, str | None, str]:
    """Ask the user to confirm the exact resolved path before creating anything there.

    The Docker mount already limits what a run can touch on the host to this one
    folder - the real risk isn't the container reaching further than that, it's a
    person landing somewhere unintended via the folder browser (one click too many
    on "up") and not realising before something gets created there. Showing the
    full resolved path and requiring an explicit click catches that without
    blocking any particular location - including legitimate ones like an external
    drive's own root.

    Also lets the user pick which PyOPIA version this new project should use, if
    PyOPIA's published versions are reachable - a new project's version is never chosen
    automatically, since someone may deliberately want to match an older project rather
    than always get the newest. Returns (confirmed, chosen_version, instrument);
    chosen_version is None if there was nothing to choose from (offline, or
    PYOPIA_GUI_DOCKER_IMAGE already overrides the image entirely) or the dialog was
    cancelled.

    Holo example data only exists in PyOPIA versions that support it, so choosing the
    holo instrument narrows the version choices to those, and disables creating one
    when no usable version is available (e.g. an overridden image pinned to an older one).
    """
    versions: list[str] = []
    if "PYOPIA_GUI_DOCKER_IMAGE" not in os.environ:
        versions = await nicegui_run.io_bound(docker_client.list_available_versions)
        # shortcut: offered only while the upstream list is reachable (the picker needs one), not offline
        if versions:
            versions = [docker_client.NST_VERSION, *versions]

    with ui.dialog() as dialog, ui.card():
        ui.label("Create a new PyOPIA project here?").classes("text-lg font-medium")
        ui.label(str(project_dir)).classes("font-mono text-sm bg-gray-100 p-2 rounded break-all")
        ui.label("This creates a new folder at the exact path above and downloads example data into it.").classes(
            "text-sm text-gray-500"
        )
        instrument_select = ui.select(
            {"silcam": "SilCam", "holo": "Holographic (holo)"}, value="silcam", label="Instrument"
        ).classes("w-full")
        instrument_select.tooltip("Which kind of example data to download, and the matching starting configuration")
        version_select = None
        if versions:
            version_select = ui.select(version_labels(versions), value=versions[0], label="PyOPIA version").classes(
                "w-full"
            )
            version_select.tooltip(
                "Which PyOPIA version to use for this project - it'll keep using this same version "
                "for consistency, even after newer ones become available"
            )
            nst_note = ui.label(
                "The pyopia-nst build includes changes of its own (for example to hologram focusing), so its "
                "results can differ from the upstream PyOPIA releases and aren't directly comparable with them."
            ).classes("text-sm text-gray-500")
            nst_note.bind_visibility_from(version_select, "value", backward=lambda v: v == docker_client.NST_VERSION)
        holo_unavailable = ui.label(
            f"Holographic example data needs PyOPIA {docker_client.MIN_RECENT_CLI_VERSION} or newer, "
            "which isn't available here."
        ).classes("text-sm text-red-600")
        holo_unavailable.set_visibility(False)
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=lambda: dialog.submit(False))
            create_button = ui.button("Create here", on_click=lambda: dialog.submit(True))

        def on_instrument_change() -> None:
            """Offer only the versions that have the chosen instrument's example data, and block
            creating one for a version that doesn't (an overridden or unlisted image can't be narrowed)."""
            holo = instrument_select.value == "holo"
            if version_select:
                options = [v for v in versions if not holo or docker_client.supports_recent_cli(v)]
                version_select.set_options(
                    version_labels(options),
                    value=version_select.value if version_select.value in options else (options or [None])[0],
                )
                effective_version = version_select.value
            else:
                effective_version = docker_client.image_version(docker_client.PYOPIA_IMAGE)
            blocked = holo and (
                (version_select is not None and effective_version is None)
                or not docker_client.supports_recent_cli(effective_version)
            )
            holo_unavailable.set_visibility(blocked)
            create_button.set_enabled(not blocked)

        instrument_select.on_value_change(on_instrument_change)
    confirmed = bool(await dialog)
    chosen_version = version_select.value if (confirmed and version_select) else None
    return confirmed, chosen_version, instrument_select.value


def _render_folder_browser(start_dir: Path) -> dict[str, Path]:
    """Render a path label plus a clickable folder listing, for use inside an
    already-open `ui.dialog()`/`ui.card()` context - shared by `_open_folder_browser`
    and `_choose_save_location` below, rather than duplicating the same navigation
    logic for each.

    Falls back to `start_dir`'s parent, then the home folder, if `start_dir` doesn't
    exist. Returns a live `{"path": Path}` dict for the currently browsed-to folder -
    a dict (not a bare `Path`) since it's mutated by the listing's own click handlers
    after this function returns, so the caller can still read the current value later
    (e.g. from a "Save here" button's own `on_click`).
    """
    if not start_dir.is_dir():
        start_dir = start_dir.parent if start_dir.parent.is_dir() else Path.home()
    current = {"path": start_dir}
    path_label = ui.label().classes("text-sm text-gray-500")
    listing = ui.column().classes("w-full max-h-96 overflow-y-auto")

    def go_to(path: Path) -> None:
        current["path"] = path
        refresh()

    def refresh() -> None:
        path_label.set_text(str(current["path"]))
        listing.clear()
        with listing, ui.list().props("bordered separator"):
            if current["path"].parent != current["path"]:
                with (
                    ui.item(on_click=lambda: go_to(current["path"].parent))
                    .props("clickable")
                    .tooltip("Go up to the parent folder")
                ):
                    ui.item_label("⬆ ..")
            try:
                subdirs = sorted(p for p in current["path"].iterdir() if p.is_dir() and not p.name.startswith("."))
            except PermissionError:
                ui.item_label("Permission denied").classes("text-red")
                return
            for entry in subdirs:
                with ui.item(on_click=lambda e=entry: go_to(e)).props("clickable"):
                    ui.item_label(f"📁 {entry.name}")

    refresh()
    return current


def _open_folder_browser(folder_input: ui.input) -> None:
    """Open a dialog for browsing the server's filesystem and picking a folder."""
    with ui.dialog() as dialog, ui.card().classes("w-full max-w-lg"):
        current = _render_folder_browser(Path(folder_input.value.strip()).expanduser())
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=dialog.close).tooltip("Close without changing the project folder")
            ui.button(
                "Select this folder",
                on_click=lambda: (folder_input.set_value(str(current["path"])), dialog.close()),
            ).tooltip("Use the folder shown above as the project folder")

    dialog.open()


async def _choose_save_location(start_dir: Path, default_filename: str) -> Path | None:
    """Ask the user to pick a folder and filename to save a file to, browsing the
    server's filesystem starting from `start_dir`. Returns the full destination path,
    or None if cancelled.
    """
    with ui.dialog() as dialog, ui.card().classes("w-full max-w-lg"):
        current = _render_folder_browser(start_dir)
        filename_input = ui.input("Filename", value=default_filename).classes("w-full")
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=lambda: dialog.submit(None))
            ui.button(
                "Save here",
                on_click=lambda: dialog.submit(current["path"] / filename_input.value.strip()),
            ).tooltip("Save to the folder shown above, using the filename to the left")
    return await dialog


async def _choose_version(versions: list[str]) -> str | None:
    """Ask the user to pick a PyOPIA version from `versions`, defaulting to the newest.

    Returns the chosen version, or None if cancelled.
    """
    with ui.dialog() as dialog, ui.card():
        ui.label("Choose a PyOPIA version").classes("text-lg font-medium")
        ui.label(
            "This project has no processed results yet, so there's nothing to stay consistent "
            "with - pick a version now and it'll keep using this same one from here on."
        ).classes("text-sm text-gray-500")
        version_select = ui.select(version_labels(versions), value=versions[0], label="PyOPIA version").classes(
            "w-full"
        )
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=lambda: dialog.submit(None))
            ui.button("Use this version", on_click=lambda: dialog.submit(version_select.value))
    return await dialog


async def _confirm_pinned_version(pinned: str, newest: str | None) -> bool:
    """Show which PyOPIA version a reprocessing run will use, and flag if a newer one exists.

    Purely informational plus a confirm/cancel gate - the version itself is never chosen
    here (see resolve_run_image's docstring on reproducibility): this only makes sure
    it's always clear, every time, exactly what's about to run. Returns False if cancelled.
    """
    with ui.dialog() as dialog, ui.card():
        ui.label(f"This will run PyOPIA v{pinned}").classes("text-lg font-medium")
        if newest and newest != pinned:
            ui.label(
                f"A newer version (v{newest}) is available, but this project keeps using the "
                "version its existing results were produced with, for consistency. Start a new "
                "project, or clear this project's previous output, if you want to use the newer "
                "version instead."
            ).classes("text-sm text-gray-500")
        else:
            ui.label("This matches the version its existing results were produced with.").classes(
                "text-sm text-gray-500"
            )
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=lambda: dialog.submit(False))
            ui.button("Run processing", on_click=lambda: dialog.submit(True)).mark("confirm-pinned-version")
    return bool(await dialog)


async def _confirm_version_substitution(pinned: str, suggested: str) -> bool:
    """Ask whether to continue with `suggested` when `pinned` is no longer published.

    Returns False if cancelled.
    """
    with ui.dialog() as dialog, ui.card():
        ui.label(f"PyOPIA v{pinned} is no longer available").classes("text-lg font-medium")
        ui.label(
            f"This project's existing results were produced with v{pinned}, which isn't "
            f"published any more. The closest available version is v{suggested} - results "
            "may differ slightly from the original run."
        ).classes("text-sm text-gray-500")
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=lambda: dialog.submit(False))
            ui.button(f"Continue with v{suggested}", on_click=lambda: dialog.submit(True)).mark(
                "confirm-version-substitution"
            )
    return bool(await dialog)


async def _confirm_clear_run_lock(holder: dict) -> bool:
    """Say another processing run seems to be using this project, and ask whether to run anyway.

    Returns True to clear its marker and carry on, False to leave things alone.
    """
    with ui.dialog() as dialog, ui.card().classes("max-w-lg"):
        ui.label("This project is already being processed").classes("text-lg font-medium")
        ui.label(
            f"Another run ({run_lock.describe(holder)}) is using this folder - possibly in another "
            "window or another copy of the app. Two runs in one folder mix their results, so wait "
            "for it to finish."
        ).classes("text-sm text-gray-500")
        ui.label(
            "If nothing is actually running (for example the app was closed or crashed mid-run), "
            "you can clear the marker and run anyway."
        ).classes("text-sm text-gray-500")
        with ui.row().classes("w-full justify-end"):
            ui.button("Cancel", on_click=lambda: dialog.submit(False))
            ui.button("Clear and run anyway", on_click=lambda: dialog.submit(True)).mark("clear-run-lock")
    return bool(await dialog)


async def _confirm_cancel_processing() -> bool:
    """Ask whether to stop the processing run that's going, discarding what it has done so far."""
    with ui.dialog() as dialog, ui.card():
        ui.label("Cancel processing?").classes("text-lg font-medium")
        ui.label(
            "The run will stop, and the results it has produced so far will be discarded - "
            "a partly processed dataset would give misleading statistics."
        ).classes("text-sm text-gray-500")
        with ui.row().classes("w-full justify-end"):
            ui.button("Keep running", on_click=lambda: dialog.submit(False))
            ui.button("Cancel processing", on_click=lambda: dialog.submit(True)).props("color=negative").mark(
                "confirm-cancel-processing"
            )
    return bool(await dialog)


async def _show_update_if_newer(update_link: ui.link) -> None:
    latest = await nicegui_run.io_bound(version_check.check_for_newer_release, __version__)
    if latest:
        update_link.text = f"{latest} available ↗"
        update_link.visible = True


def _show_about_dialog() -> None:
    with ui.dialog() as dialog, ui.card():
        ui.label("About pyopia-gui").classes("text-lg font-medium")
        ui.label(f"Version {__version__}").classes("text-sm text-gray-500")
        ui.label(
            "Released under the GNU Affero General Public License v3.0 (AGPL-3.0) - "
            "free to use, study, modify and redistribute, including as a hosted service, "
            "provided modifications are shared under the same license."
        ).classes("text-sm")
        with ui.row().classes("gap-4"):
            ui.link("License ↗", LICENSE_URL, new_tab=True)
            ui.link("Third-party licenses ↗", THIRD_PARTY_LICENSES_URL, new_tab=True)
        with ui.row().classes("w-full justify-end"):
            ui.button("Close", on_click=dialog.close)
    dialog.open()


def _version_note(pinned: str | None, chosen: str | None, stats_path: str) -> str:
    """Which PyOPIA version a project uses, and how to use a different one - for the top of the
    Configuration tab. `pinned` is the version that produced its results, `chosen` the one picked
    this session for a project with none yet, `stats_path` the results file that fixes the version."""
    switch = (
        f"To use a different version, move or delete the existing processed output ({stats_path}), "
        "then click Run processing - you'll be asked to choose again."
    )
    if pinned:
        return f"This project uses PyOPIA v{version_labels([pinned])[pinned]}. {switch}"
    if chosen:
        return f"This project hasn't been processed yet. It will use PyOPIA v{version_labels([chosen])[chosen]}."
    return "This project hasn't been processed yet, and no PyOPIA version is chosen. You'll be asked to choose one."


@ui.page("/")
def index() -> None:
    with ui.header().classes("items-center justify-between"):
        with ui.row().classes("items-center gap-2"):
            ui.element("img").props(f'src="{LOGO_DATA_URI}" alt="pyopia-gui logo"').classes("w-9 h-9")
            with ui.row().classes("items-baseline gap-2"):
                ui.label("pyopia-gui").classes("text-2xl")
                ui.label(f"v{__version__}").classes("text-sm text-white/70")
                update_link = ui.link("", version_check.RELEASES_PAGE_URL, new_tab=True).classes(
                    "text-sm text-yellow-300"
                )
                update_link.visible = False
                update_link.tooltip("A newer version of pyopia-gui is available - opens the Releases page")
                background_tasks.create(_show_update_if_newer(update_link), name="version-check")
        with ui.row().classes("items-center gap-4"):
            ui.link("About", "#").on("click.prevent", _show_about_dialog).classes("text-white")
            ui.link("View on GitHub ↗", REPO_URL, new_tab=True).classes("text-white")

    with ui.footer().classes("justify-center"):
        ui.label(
            "pyopia-gui is a project of Nimmo Smith Technologies Limited. "
            "Copyright © 2026 Nimmo Smith Technologies Limited and contributors."
        ).classes("text-sm")

    docker_status = docker_client.check_docker()
    if docker_status != docker_client.DockerStatus.AVAILABLE:
        ui.label("Docker isn't ready yet").classes("text-lg text-red")
        ui.markdown(docker_client.setup_guidance(docker_status))
        download_url = docker_client.setup_guidance_url(docker_status)
        if download_url:
            download_button = ui.button("Open Docker download page", on_click=lambda: webbrowser.open(download_url))
            download_button.tooltip("Opens in your default browser, not this window")
        recheck_button = ui.button("Recheck", on_click=lambda: ui.navigate.reload())
        recheck_button.tooltip("Re-checks whether Docker is installed and running")
        return

    with ui.tabs().classes("border border-gray-300 rounded-t-lg") as tabs:
        ui.tab("project", label="1. Project")
        explorer_tab = ui.tab("explorer", label="2. Raw data explorer")
        config_tab = ui.tab("config", label="3. Configuration")
        preview_tab = ui.tab("preview", label="4. Preview")
        process_tab = ui.tab("process", label="5. Process")
        results_tab = ui.tab("results", label="6. Results")
    process_tab.disable()
    results_tab.disable()
    config_tab.disable()
    explorer_tab.disable()
    preview_tab.disable()

    with ui.tab_panels(tabs, value="project").classes("w-full"):
        with ui.tab_panel("project"):
            with ui.row().classes("w-full items-center gap-2"):
                folder_input = ui.input("Project folder", value=str(DEFAULT_PROJECT_DIR)).classes("grow")
                folder_input.tooltip("The PyOPIA project folder to create or process - must contain a config.toml")
                folder_input.props("debounce=500")
                browse_button = ui.button("Browse…", on_click=lambda: _open_folder_browser(folder_input))
                browse_button.tooltip("Browse this computer's folders to pick an existing project")
            ui.label(
                "Determines where the example project below gets created, and what folder processing "
                "runs against - point it at your own data any time."
            ).classes("text-sm text-gray-500")
            project_problem_label = ui.label().classes("text-sm text-orange-600 break-all")
            project_problem_label.set_visibility(False)
            create_button = ui.button("Create example project")
            create_button.tooltip(
                "Downloads a small example dataset and sets up a ready-to-run PyOPIA project in the folder above"
            )

        with ui.tab_panel("explorer"):
            explorer_container = ui.column().classes("w-full gap-4")

        with ui.tab_panel("config"):
            config_container = ui.column().classes("w-full gap-4")

        with ui.tab_panel("preview"):
            preview_container = ui.column().classes("w-full gap-4")

        with ui.tab_panel("process"):
            process_project_label = ui.label().classes("font-mono text-sm text-gray-500 break-all")
            ui.label(
                "Runs PyOPIA on the project folder above - once finished, results are "
                "available on the Results tab (including generating a montage there, on demand)."
            ).classes("text-sm text-gray-500")
            ui.label(
                "⚠ Starting a run clears this project's existing output folder first - old "
                "results aren't left behind to potentially get mixed into the new ones."
            ).classes("text-xs text-orange-600")
            config_dirty_warning = ui.label(
                "⚠ The Configuration tab has unsaved changes - Run processing uses what's saved "
                "in config.toml, not your edits. Save changes there first if you want them included."
            ).classes("text-sm text-orange-600")
            config_dirty_warning.visible = False
            with ui.row().classes("items-center gap-2"):
                num_chunks_input = ui.number("Processors to use", value=1, min=1, precision=0).classes("w-40")
                num_chunks_input.tooltip(
                    "Split the dataset into this many chunks and process them in parallel - "
                    "a real speedup on a multi-core machine. Leave at 1 for today's single-chunk behaviour."
                )
                strategy_select = ui.select(["block", "interleave"], value="block", label="Chunking strategy")
                strategy_select.classes("w-40")
                strategy_select.tooltip(
                    "block: each chunk gets a contiguous run of images. interleave: chunks take "
                    "every Nth image instead - use this if particle concentration drifts steadily "
                    "over the dataset, so each chunk still sees a representative spread."
                )
            ui.label(
                "Using more than one processor requires steps.output.append = false, set on the "
                "Configuration tab - PyOPIA writes one file per chunk in that mode, then merges them."
            ).classes("text-xs text-gray-500 -mt-3")
            processors_limit_label = ui.label("").classes("text-xs text-gray-500 -mt-3")
            processors_limit_label.visible = False

            async def count_raw_files(project_dir: Path) -> int | None:
                """How many raw files the project's config points at, or None if that can't be
                told (or there are none - PyOPIA reports that itself)."""
                try:
                    config = await nicegui_run.io_bound(docker_client.load_config, project_dir)
                except (OSError, tomllib.TOMLDecodeError):
                    return None
                raw_files_pattern = ((config or {}).get("general") or {}).get("raw_files")
                if not isinstance(raw_files_pattern, str):
                    return None
                raw_paths = await nicegui_run.io_bound(docker_client.list_raw_files, project_dir, raw_files_pattern)
                return len(raw_paths) or None

            docker_limits_cache: dict[str, docker_client.DockerLimits | None] = {}

            async def apply_processor_limit() -> None:
                """Cap "Processors to use" at what Docker has room for and at what the project's
                number of raw files allows (see `max_chunks_for_files`), and say why."""
                if "limits" not in docker_limits_cache:
                    docker_limits_cache["limits"] = await nicegui_run.io_bound(docker_client.docker_limits)
                limits = docker_limits_cache["limits"]
                project_dir = Path(folder_input.value.strip()).expanduser().resolve()
                file_count = (
                    await count_raw_files(project_dir) if docker_client.validate_project(project_dir) is None else None
                )
                maximum: int | None = None
                notes: list[str] = []
                if limits is not None:
                    maximum = docker_client.max_processors(limits)
                    notes.append(
                        f"Each processor needs roughly 5 GB of memory. Docker has {limits.cpus} CPUs and "
                        f"{limits.memory_bytes / 1024**3:.0f} GB here, so up to {maximum} can run at once."
                    )
                if file_count is not None:
                    by_files = docker_client.max_chunks_for_files(file_count)
                    maximum = by_files if maximum is None else min(maximum, by_files)
                    notes.append(
                        f"This project has {file_count} raw images and each processor needs at least two, "
                        f"so no more than {by_files} can be used."
                    )
                num_chunks_input.max = maximum
                if maximum is not None and (num_chunks_input.value or 1) > maximum:
                    num_chunks_input.value = maximum
                processors_limit_label.set_text(" ".join(notes))
                processors_limit_label.visible = bool(notes)

            background_tasks.create(apply_processor_limit(), name="processor-limit")

            def update_strategy_enabled(*_args: object) -> None:
                strategy_select.set_enabled((num_chunks_input.value or 1) > 1)

            num_chunks_input.on_value_change(update_strategy_enabled)
            update_strategy_enabled()

            with ui.row().classes("items-center gap-2"):
                run_button = ui.button("Run processing")
                run_button.tooltip("Runs PyOPIA processing on the folder above")
                cancel_button = ui.button("Cancel processing").props("outline color=negative")
                cancel_button.tooltip("Stops the run that's going and discards what it has produced so far")
                cancel_button.visible = False

        with ui.tab_panel("results"):
            results_busy_note = ui.label(
                "Processing is running - results below may be about to change once it finishes."
            ).classes("text-sm text-orange-600")
            results_busy_note.visible = False
            results_container = ui.column().classes("w-full gap-4")

    with ui.row().classes("items-center gap-2"):
        spinner = ui.spinner(size="md")
        spinner.visible = False
        status_label = ui.label("Ready").classes("text-md font-medium")
        status_label.tooltip("The current step in the create/process workflow above")
    process_progress_bar = ui.linear_progress(value=0, show_value=False)
    process_progress_bar.visible = False

    ui.add_css("""
        .pyopia-log .q-scrollarea__bar {
            opacity: 1;
            background: #e0e0e0;
            border-radius: 4px;
        }
        .pyopia-log .q-scrollarea__bar--horizontal {
            height: 10px;
        }
        .pyopia-log .q-scrollarea__bar--vertical {
            width: 10px;
        }
    """)
    log = ui.log(max_lines=500).classes("pyopia-log w-full h-64 bg-black text-white")
    log.tooltip("Raw output from PyOPIA - useful for troubleshooting if something goes wrong")

    # A version chosen for a brand new project (at create time, or by resolve_run_image's
    # own picker) has nothing written to disk to read it back from until the first
    # successful process/merge - without this, on_run() would ask again immediately
    # after on_create() already asked, since read_pinned_version() still finds nothing.
    # Keyed by str(project_dir); only remembered for this page session, not persisted -
    # once real output exists, the stats file itself takes over as the source of truth.
    chosen_versions_this_session: dict[str, str] = {}

    # The Results tab's active (column, min, max) aux-data filter, if any - keyed by
    # str(project_dir), same convention as chosen_versions_this_session above. Not
    # persisted to config.toml (it's a display/export restriction, not a pipeline
    # parameter), so it resets on a full page reload, same as other page-session state.
    results_filter_state: dict[str, tuple[str, float, float] | None] = {}

    def set_config_dirty(dirty: bool) -> None:
        """Flag whether the Configuration tab has edits not yet written to config.toml -
        shown on the Process tab specifically, since that's the moment it actually
        matters: Run processing uses whatever's on disk, not live widget values (unlike
        Preview, which reads current widget values directly - see build_config_from_widgets).
        """
        config_dirty_warning.visible = dirty

    def set_status(text: str, *, busy: bool) -> None:
        status_label.set_text(text)
        spinner.visible = busy
        results_busy_note.visible = busy

    async def run_streamed_to_log(command: list[str]) -> tuple[int, list[str]]:
        log.push("$ " + " ".join(command))
        lines: list[str] = []

        def on_line(line: str) -> None:
            lines.append(line)
            log.push(line)

        exit_code = await docker_client.run_streamed(command, on_line)
        return exit_code, lines

    def report_failure(
        lines: list[str], fallback: str, image: str = docker_client.PYOPIA_IMAGE, *, during_processing: bool = False
    ) -> None:
        message = docker_client.interpret_failure(lines, image, during_processing=during_processing) or (
            f"{fallback} - see log below"
        )
        log.push(f"→ {message}", classes="text-yellow-300 font-bold")
        set_status(message, busy=False)
        ui.notify(message, type="negative")

    async def upstream_versions_for(pinned: str) -> list[str]:
        """The upstream releases to check `pinned` against - none for the pyopia-nst build,
        which isn't published there (so it's never "no longer available" or "behind")."""
        if pinned == docker_client.NST_VERSION:
            return []
        return await nicegui_run.io_bound(docker_client.list_available_versions)

    async def resolve_run_image(project_dir: Path) -> str | None:
        """Which PyOPIA image to process `project_dir` with, or None if the user cancelled.

        If the project has existing output, reuses exactly the version that produced it,
        so reprocessing never silently switches versions partway through. Otherwise asks
        explicitly (same picker as on_create), unless that choice was already made earlier
        this session, in which case it's reused silently rather than asked again.

        A pinned version that's no longer published (e.g. it only ever existed on the
        mirror image, since retired) offers the closest available replacement instead of
        just failing the Docker pull.
        """
        if "PYOPIA_GUI_DOCKER_IMAGE" in os.environ:
            return docker_client.PYOPIA_IMAGE
        pinned = await nicegui_run.io_bound(docker_client.read_pinned_version, project_dir)
        if pinned:
            available = await upstream_versions_for(pinned)
            if available and pinned not in available:
                suggested = docker_client.nearest_available_version(pinned, available)
                if not await _confirm_version_substitution(pinned, suggested):
                    return None
                return docker_client.image_for_version(suggested)
            newest = available[0] if available else None
            if not await _confirm_pinned_version(pinned, newest):
                return None
            return docker_client.image_for_version(pinned)
        return await image_for_new_project(project_dir)

    async def image_for_new_project(project_dir: Path) -> str | None:
        """The image for a project with no results yet: the version chosen for it earlier this
        session, else the user's pick from the version picker (None if they cancel)."""
        remembered = chosen_versions_this_session.get(str(project_dir))
        if remembered:
            return docker_client.image_for_version(remembered)
        versions = await nicegui_run.io_bound(docker_client.list_available_versions)
        if not versions:
            return docker_client.PYOPIA_IMAGE
        chosen = await _choose_version([docker_client.NST_VERSION, *versions])
        if chosen:
            chosen_versions_this_session[str(project_dir)] = chosen
        return docker_client.image_for_version(chosen) if chosen else None

    async def image_for_existing_project(project_dir: Path) -> str | None:
        """The image to use for further Docker operations (e.g. generating a montage) on a
        project that already has results - always its pinned version, never a fresh choice,
        since there's nothing to choose between once results already exist. None if the
        user cancelled a version-substitution prompt (see resolve_run_image).
        """
        if "PYOPIA_GUI_DOCKER_IMAGE" in os.environ:
            return docker_client.PYOPIA_IMAGE
        pinned = await nicegui_run.io_bound(docker_client.read_pinned_version, project_dir)
        if pinned:
            available = await upstream_versions_for(pinned)
            if available and pinned not in available:
                suggested = docker_client.nearest_available_version(pinned, available)
                if not await _confirm_version_substitution(pinned, suggested):
                    return None
                return docker_client.image_for_version(suggested)
        return docker_client.image_for_version(pinned)

    async def pinned_image(project_dir: Path) -> str:
        """The image for read-only introspection and thumbnails of `project_dir`: its pinned
        version, else the one chosen for it this session, else the default. Never prompts
        (these run from background tasks, where a dialog can't be shown), so a version that's
        no longer published just fails like any other Docker error - see image_for_existing_project
        for the prompting version."""
        pinned = await nicegui_run.io_bound(docker_client.read_pinned_version, project_dir)
        return docker_client.image_for_version(pinned or chosen_versions_this_session.get(str(project_dir)))

    async def refresh_results(project_dir: Path) -> None:
        """(Re)build the Results tab's content from whatever's currently on disk."""
        results_container.clear()
        if docker_client.validate_project(project_dir) is not None:
            with results_container:
                ui.label("No valid project selected.").classes("text-sm text-gray-500")
            return

        stats_path = project_dir / docker_client.stats_filename(project_dir)
        if not stats_path.is_file():
            with results_container:
                ui.label("No results yet - run processing first.").classes("text-sm text-gray-500")
            return

        with results_container:
            pinned = await nicegui_run.io_bound(docker_client.read_pinned_version, project_dir)
            if pinned:
                nst_suffix = " (pyopia-nst build)" if pinned == docker_client.NST_VERSION else ""
                ui.label(f"Project {project_dir} processed with PyOPIA v{pinned}{nst_suffix}").classes(
                    "font-mono text-sm text-gray-500 break-all"
                )

            aux_columns = await nicegui_run.io_bound(docker_client.aux_data_columns, project_dir)
            active_filter = results_filter_state.get(str(project_dir))

            if aux_columns:

                async def apply_filter() -> None:
                    low, high = filter_min_input.value, filter_max_input.value
                    if low is None or high is None:
                        ui.notify("Enter both a min and max value to filter by", type="negative")
                        return
                    if low > high:
                        ui.notify("Min must not be greater than max", type="negative")
                        return
                    results_filter_state[str(project_dir)] = (filter_column_select.value, float(low), float(high))
                    await refresh_results(project_dir)

                async def clear_filter() -> None:
                    results_filter_state[str(project_dir)] = None
                    await refresh_results(project_dir)

                with ui.row().classes("items-center gap-2"):
                    filter_column_select = ui.select(
                        aux_columns, value=(active_filter[0] if active_filter else aux_columns[0]), label="Filter by"
                    ).classes("w-32")
                    filter_min_input = ui.number("Min", value=(active_filter[1] if active_filter else None)).classes(
                        "w-24"
                    )
                    filter_max_input = ui.number("Max", value=(active_filter[2] if active_filter else None)).classes(
                        "w-24"
                    )
                    ui.button("Apply filter", on_click=apply_filter).tooltip(
                        "Restrict the montage, EcoTaxa export, and summary stats below to particles "
                        "whose aux-data value falls within this range"
                    )
                if active_filter:
                    column, low, high = active_filter
                    with ui.row().classes("items-center gap-2"):
                        ui.label(f"⚠ Filtered to particles with {column} between {low} and {high}.").classes(
                            "text-sm text-orange-600"
                        )
                        ui.button("Clear filter", on_click=clear_filter).props("dense")

            montage_filename = "montage-filtered.png" if active_filter else "montage.png"
            montage_path = project_dir / montage_filename
            montage_info = _read_montage_info(montage_path) if montage_path.is_file() else {}
            ecotaxa_filename = "ecotaxa_export-filtered.zip" if active_filter else "ecotaxa_export.zip"
            ecotaxa_path = project_dir / ecotaxa_filename

            def montage_option_inputs(info: dict) -> tuple[ui.select, ui.checkbox]:
                """The options both montages share: canvas size, and whether to raise the particles' contrast."""
                saved_size = info.get("msize")
                size_select = ui.select(
                    list(MONTAGE_SIZES),
                    value=saved_size if saved_size in MONTAGE_SIZES else 1024,
                    label="Canvas size (px)",
                ).classes("w-36")
                size_select.tooltip(
                    "The width and height of the montage image - larger fits more, or bigger, particles"
                )
                enhance_checkbox = ui.checkbox("Enhance contrast", value=info.get("enhance") is True)
                enhance_checkbox.tooltip("Raise the contrast of each particle - focused holographic particles are pale")
                return size_select, enhance_checkbox

            async def generate_montage() -> None:
                particles = montage_particles_input.value
                if particles is None or particles < 1:
                    ui.notify("Particles must be at least 1", type="negative")
                    return
                image = await image_for_existing_project(project_dir)
                if image is None:
                    return
                options = {
                    "msize": int(montage_size_select.value),
                    "particles": int(particles),
                    "enhance": montage_enhance_checkbox.value,
                }
                set_status("Building montage…", busy=True)
                command = docker_client.make_montage_command(
                    project_dir,
                    docker_client.stats_filename(project_dir),
                    image=image,
                    output_filename=montage_filename,
                    filter_variable=active_filter,
                    **options,
                )
                exit_code, lines = await run_streamed_to_log(command)
                if exit_code == 0:
                    montage_path.with_suffix(".json").write_text(json.dumps(options))
                    set_status("Montage created", busy=False)
                    await refresh_results(project_dir)
                else:
                    report_failure(lines, "Montage creation failed", image)

            async def save_copy_as(source_path: Path, what: str, suggested_name: str | None = None) -> None:
                destination = await _choose_save_location(project_dir, suggested_name or source_path.name)
                if destination is None:
                    return
                try:
                    await nicegui_run.io_bound(shutil.copy, source_path, destination)
                except OSError as e:
                    ui.notify(f"Couldn't save {what}: {e}", type="negative")
                    return
                ui.notify(f"{what.capitalize()} saved to {destination}", type="positive")

            async def save_montage_as() -> None:
                await save_copy_as(montage_path, "montage", _filtered_save_name("montage.png", active_filter))

            if montage_path.is_file():
                _enlargeable_image(montage_path)
                ui.label(str(montage_path)).classes("font-mono text-xs text-gray-500 break-all")
            with ui.row().classes("items-center gap-2"):
                montage_size_select, montage_enhance_checkbox = montage_option_inputs(montage_info)
                montage_particles_input = ui.number(
                    "Particles", value=montage_info.get("particles", 500), min=1, step=50, precision=0
                ).classes("w-28")
                montage_particles_input.tooltip("About how many particles to spread over the canvas")
                if montage_path.is_file():
                    ui.button("Regenerate montage", on_click=generate_montage).tooltip(
                        "Builds a new montage - particles are placed randomly, so each one looks "
                        "different even from the same results"
                    )
                    ui.button("Save montage as…", on_click=save_montage_as).tooltip(
                        "Copy the montage image to a location of your choice"
                    )
                else:
                    ui.button("Generate montage", on_click=generate_montage).tooltip(
                        "Builds a montage image of the particles found, from this project's existing results"
                        + (" matching the current filter" if active_filter else "")
                    )

            scaled_filename = "montage-scaled-filtered.png" if active_filter else SCALED_MONTAGE_FILENAME
            scaled_montage_path = project_dir / scaled_filename
            scaled_info = _read_montage_info(scaled_montage_path) if scaled_montage_path.is_file() else {}

            async def generate_scaled_montage() -> None:
                rel_scale = scaled_rel_scale_input.value
                if rel_scale is None or not 0 < rel_scale <= 1:
                    ui.notify("Relative scale must be greater than 0 and at most 1", type="negative")
                    return
                image = await image_for_existing_project(project_dir)
                if image is None:
                    return
                options = {
                    "msize": int(scaled_size_select.value),
                    "rel_scale": float(rel_scale),
                    "enhance": scaled_enhance_checkbox.value,
                }
                set_status("Building scaled montage…", busy=True)
                command = docker_client.make_montage_command(
                    project_dir,
                    docker_client.stats_filename(project_dir),
                    image=image,
                    output_filename=scaled_filename,
                    scaled=True,
                    filter_variable=active_filter,
                    **options,
                )
                exit_code, lines = await run_streamed_to_log(command)
                if exit_code == 0:
                    info: dict = dict(options)
                    skipped = docker_client.skipped_particles(lines)
                    if skipped:
                        info.update(skipped=skipped[0], total=skipped[1])
                    scaled_montage_path.with_suffix(".json").write_text(json.dumps(info))
                    set_status("Scaled montage created", busy=False)
                    await refresh_results(project_dir)
                else:
                    report_failure(lines, "Scaled montage creation failed", image)

            if not docker_client.supports_recent_cli(pinned):
                ui.label(
                    f"A scaled montage needs PyOPIA {docker_client.MIN_RECENT_CLI_VERSION} or newer - "
                    f"this project was processed with v{pinned}."
                ).classes("text-sm text-gray-500")
            else:
                if scaled_montage_path.is_file():
                    _enlargeable_image(scaled_montage_path)
                    ui.label(str(scaled_montage_path)).classes("font-mono text-xs text-gray-500 break-all")
                    if scaled_info.get("skipped") and scaled_info.get("total"):
                        ui.label(
                            f"⚠ {scaled_info['skipped']} of {scaled_info['total']} particles didn't fit and aren't "
                            "shown in this montage. A larger Relative scale or Canvas size gives them more room."
                        ).classes("text-sm text-amber-900 bg-amber-100 p-2 rounded max-w-2xl")
                with ui.row().classes("items-center gap-2"):
                    scaled_size_select, scaled_enhance_checkbox = montage_option_inputs(scaled_info)
                    scaled_rel_scale_input = ui.number(
                        "Relative scale (0-1)", value=scaled_info.get("rel_scale", 1.0), min=0.01, max=1.0, step=0.05
                    ).classes("w-44")
                    scaled_rel_scale_input.tooltip(
                        "The fraction of the full canvas the particles are packed into. Set it proportional "
                        "to relative sample size when comparing several montages side by side, so how full "
                        "each looks is a fair comparison"
                    )
                    ui.button(
                        "Regenerate scaled montage" if scaled_montage_path.is_file() else "Generate scaled montage",
                        on_click=generate_scaled_montage,
                    ).tooltip(
                        "Builds a montage where the packed area reflects the amount of data, rather than "
                        "always filling the same canvas"
                    )
                    if scaled_montage_path.is_file():
                        ui.button(
                            "Save scaled montage as…",
                            on_click=lambda: save_copy_as(
                                scaled_montage_path,
                                "scaled montage",
                                _filtered_save_name(
                                    _scaled_montage_save_name(scaled_info.get("rel_scale")), active_filter
                                ),
                            ),
                        ).tooltip("Copy the scaled montage image to a location of your choice")

            async def export_to_ecotaxa() -> None:
                image = await image_for_existing_project(project_dir)
                if image is None:
                    return
                set_status("Building EcoTaxa export…", busy=True)
                command = docker_client.export_to_ecotaxa_command(
                    project_dir,
                    docker_client.stats_filename(project_dir),
                    ecotaxa_filename,
                    image=image,
                    filter_variable=active_filter,
                )
                exit_code, lines = await run_streamed_to_log(command)
                if exit_code == 0:
                    set_status("EcoTaxa export created", busy=False)
                    await refresh_results(project_dir)
                else:
                    report_failure(lines, "EcoTaxa export failed", image)

            async def save_ecotaxa_export_as() -> None:
                destination = await _choose_save_location(
                    project_dir, _filtered_save_name("ecotaxa_export.zip", active_filter)
                )
                if destination is None:
                    return
                try:
                    await nicegui_run.io_bound(shutil.copy, ecotaxa_path, destination)
                except OSError as e:
                    ui.notify(f"Couldn't save EcoTaxa export: {e}", type="negative")
                    return
                ui.notify(f"EcoTaxa export saved to {destination}", type="positive")

            with ui.row().classes("items-center gap-2"):
                if ecotaxa_path.is_file():
                    ui.label(str(ecotaxa_path)).classes("font-mono text-xs text-gray-500 break-all")
                    ui.button("Regenerate EcoTaxa export", on_click=export_to_ecotaxa)
                    ui.button("Save EcoTaxa export as…", on_click=save_ecotaxa_export_as).tooltip(
                        "Copy the EcoTaxa export zip to a location of your choice"
                    )
                else:
                    ui.button("Export to EcoTaxa…", on_click=export_to_ecotaxa).tooltip(
                        "Bundle particle images and stats into a zip file ready to import into "
                        "https://ecotaxa.obs-vlfr.fr/"
                    )

            try:
                px_size = docker_client.pixel_size(project_dir)
                if docker_client.supports_recent_cli(pinned):
                    summary = await nicegui_run.io_bound(
                        docker_client.summarize_stats,
                        project_dir,
                        docker_client.stats_filename(project_dir),
                        px_size,
                        active_filter,
                        docker_client.image_for_version(pinned),
                    )
                else:
                    raise docker_client.StatsSummaryError(
                        f"this needs PyOPIA {docker_client.MIN_RECENT_CLI_VERSION} or newer - "
                        f"this project was processed with v{pinned}"
                    )
            except (*_STATS_READ_ERRORS, docker_client.StatsSummaryError) as e:
                ui.label(f"Couldn't compute summary statistics: {e}").classes("text-sm text-red")
            else:
                if summary is None:
                    # io_bound() returns None (rather than raising) if this call was
                    # cancelled or the app is shutting down - nothing to show, and no
                    # error either, since there's likely no page left to show it on.
                    return
                # images_with_particles is *not* "images processed": PyOPIA's own
                # write_stats() writes nothing at all for an image with zero
                # detections, so that case is indistinguishable from "wasn't
                # processed" using the stats file alone. Cross-checking against the
                # project's current raw file count (best effort - falls back to the
                # old wording if that count can't be read, or is smaller than
                # images_with_particles) makes that distinction clear instead of
                # reading like a processing shortfall. The first images of a run that
                # only build the background (see _images_phrase) are another reason an
                # image is missing, and are named separately.
                total_raw_files = None
                background_images = 0
                try:
                    raw_config = await nicegui_run.io_bound(docker_client.load_config, project_dir)
                    background_images = docker_client.required_background_context(raw_config)
                    raw_files_pattern = (raw_config.get("general") or {}).get("raw_files")
                    if raw_files_pattern:
                        raw_paths = await nicegui_run.io_bound(
                            docker_client.list_raw_files, project_dir, raw_files_pattern
                        )
                        total_raw_files = len(raw_paths)
                except (OSError, tomllib.TOMLDecodeError):
                    pass
                images_phrase = _images_phrase(summary.images_with_particles, total_raw_files, background_images)
                ui.label(f"{summary.particle_count} particles found {images_phrase}").classes("text-md")
                ui.label(f"d50 (median particle size): {summary.d50_microns:.1f} µm").classes("text-md")
                # The size bins are log-spaced (get_size_bins() - each ~1.18x the last), so
                # a log x-axis is what makes them appear evenly spaced, matching the data's
                # real structure - needs a numeric ("value"/"log") axis rather than a
                # "category" one, so points are given as explicit [x, y] pairs.
                chart_options = {
                    "tooltip": {"trigger": "item"},
                    "grid": {"containLabel": True},
                    "xAxis": {
                        "type": "log",
                        "name": "Diameter (µm)",
                        "nameLocation": "middle",
                        "nameGap": 30,
                    },
                    "yAxis": {
                        "type": "value",
                        "name": "Particle count",
                        "nameLocation": "middle",
                        "nameGap": 40,
                        "nameRotate": 90,
                    },
                    "series": [
                        {
                            "type": "line",
                            "symbol": "circle",
                            "data": [
                                [float(dia), float(count)]
                                for dia, count in zip(summary.dias, summary.number_distribution, strict=True)
                            ],
                        }
                    ],
                }
                # nicegui's own CSS hardcodes `.nicegui-echart { height: 16rem }`, which
                # otherwise wins over the aspect-square utility (an explicit height beats
                # aspect-ratio) - override it inline, which takes precedence over both.
                ui.echart(chart_options).classes("w-full max-w-2xl aspect-square").style("height: auto")

                async def export_size_distribution_csv() -> None:
                    destination = await _choose_save_location(
                        project_dir, _filtered_save_name("size_distribution.csv", active_filter)
                    )
                    if destination is None:
                        return
                    try:
                        await nicegui_run.io_bound(
                            docker_client.write_size_distribution_csv,
                            str(destination),
                            summary.dias,
                            summary.number_distribution,
                        )
                    except OSError as e:
                        ui.notify(f"Couldn't export size distribution: {e}", type="negative")
                        return
                    ui.notify(f"Size distribution exported to {destination}", type="positive")

                ui.button("Export size distribution as CSV…", on_click=export_size_distribution_csv).tooltip(
                    "Save the diameter/particle-count bins shown above to a CSV file"
                )

    # Published by refresh_config() each time it (re)builds the Configuration tab's
    # widgets, so the Preview tab can read current - possibly unsaved - parameter
    # values without a second, duplicate parameter-editing UI. "build_config" is None
    # whenever there's no valid, loaded config to build one from.
    config_widgets_state: dict[str, Path | Callable[[], Awaitable[dict | None]] | None] = {
        "project_dir": None,
        "build_config": None,
    }

    async def refresh_config(project_dir: Path) -> None:
        """(Re)build the Configuration tab's content from the project's current config.toml."""
        config_container.clear()
        config_widgets_state["project_dir"] = None
        config_widgets_state["build_config"] = None
        set_config_dirty(False)  # a fresh load from disk is clean by definition
        if docker_client.validate_project(project_dir) is not None:
            with config_container:
                ui.label(f"Project: {project_dir}").classes("font-mono text-sm text-gray-500 break-all")
                ui.label("No valid project selected.").classes("text-sm text-gray-500")
            return

        try:
            config = await nicegui_run.io_bound(docker_client.load_config, project_dir)
        except (OSError, tomllib.TOMLDecodeError) as e:
            with config_container:
                ui.label(f"Project: {project_dir}").classes("font-mono text-sm text-gray-500 break-all")
                ui.label(f"Couldn't read config.toml: {e}").classes("text-sm text-red")
            return
        if config is None:
            return  # io_bound cancellation guard, same reasoning as refresh_results()

        pinned = await nicegui_run.io_bound(docker_client.read_pinned_version, project_dir)
        with config_container:
            ui.label(f"Project: {project_dir}").classes("font-mono text-sm text-gray-500 break-all")
            if "PYOPIA_GUI_DOCKER_IMAGE" in os.environ:
                ui.label(f"PyOPIA image: {docker_client.PYOPIA_IMAGE} (set by PYOPIA_GUI_DOCKER_IMAGE)").classes(
                    "text-sm"
                )
            else:
                version_note = _version_note(
                    pinned,
                    chosen_versions_this_session.get(str(project_dir)),
                    docker_client.stats_filename(project_dir),
                )
                ui.label(version_note).classes("text-sm")
            general = config.get("general") if isinstance(config.get("general"), dict) else {}

            async def generate_default_config() -> None:
                confirmed, params = await _confirm_generate_config(project_dir, config)
                if not confirmed or params is None:
                    return
                classifier_enabled = params.pop("classifier_enabled")
                image = await image_for_existing_project(project_dir)
                if image is None:
                    return
                set_status("Generating default config…", busy=True)
                command = docker_client.generate_config_command(project_dir, image=image, **params)
                exit_code, lines = await run_streamed_to_log(command)
                if exit_code != 0:
                    report_failure(lines, "Generating default config failed", image)
                    return
                generated_path = project_dir / f"{params['instrument']}-config.toml"
                generated_path.replace(project_dir / "config.toml")
                if not classifier_enabled:
                    # generate-config always emits an active [steps.classifier] table,
                    # even with a blank model_path - Classify.__init__ loads a model
                    # unconditionally, so a blank path breaks pipeline construction
                    # outright. Move it out of the active steps table so the file that
                    # actually lands as config.toml never has a broken step in it.
                    written = await nicegui_run.io_bound(docker_client.load_config, project_dir)
                    written = docker_client.set_step_enabled(written, "classifier", enabled=False)
                    await nicegui_run.io_bound(docker_client.write_config, project_dir, written)
                set_status("Default config generated", busy=False)
                ui.notify("Default config generated", type="positive")
                await refresh_config(project_dir)

            with ui.row().classes("w-full justify-between items-center"):
                ui.label("General").classes("text-lg font-medium")
                generate_button = ui.button("Generate default config…", on_click=generate_default_config)
                generate_button.tooltip(
                    "Overwrite this project's config.toml with PyOPIA's own bare defaults for a chosen instrument type"
                )

            def mark_dirty(*_args: object) -> None:
                set_config_dirty(True)

            def track(element: ui.element) -> ui.element:
                element.on_value_change(mark_dirty)
                return element

            raw_files_input = track(ui.input("raw_files", value=general.get("raw_files", "")).classes("w-full"))
            pixel_size_input = track(
                ui.number("pixel_size (µm/pixel)", value=general.get("pixel_size")).classes("w-full")
            )
            ui.label(
                "⚠ Verify this matches your actual instrument/lens setup - pixel size varies per "
                "physical instrument (holo setups especially have many sub-variants) and isn't "
                "something pyopia-gui can check for you."
            ).classes("text-xs text-orange-600 -mt-3")
            log_level = general.get("log_level", "INFO")
            # PyOPIA accepts any `logging` level name (WARN, FATAL, NOTSET, ...), so a value
            # the list doesn't offer is shown as it is rather than refused.
            log_levels = _GENERAL_LOG_LEVELS if log_level in _GENERAL_LOG_LEVELS else [*_GENERAL_LOG_LEVELS, log_level]
            log_level_select = track(ui.select(log_levels, value=log_level, label="log_level"))
            log_level_select.classes("w-full")
            log_file_input = track(ui.input("log_file", value=general.get("log_file") or "").classes("w-full"))
            log_file_input.tooltip("Leave blank to log to the console instead of a file")

            ui.separator()

            with ui.row().classes("items-center gap-2"):
                ui.label("Processing steps").classes("text-lg font-medium")
                steps_spinner = ui.spinner(size="sm")
            steps_column = ui.column().classes("w-full gap-2")

            # name -> (input element, the current value's Python type - bool/int/float/str,
            # or "raw" for a list/dict/etc shown as TOML-literal text) - kept per-step so
            # save_changes() knows how to read each field back without re-guessing its type.
            step_inputs: dict[str, dict[str, tuple[ui.element, object]]] = {}
            # name -> the "Enable this step" switch shown above each step's expansion -
            # whichever table (steps vs steps_disabled) it ends up in on save follows this,
            # not which table it was originally loaded from.
            step_enabled: dict[str, ui.switch] = {}
            # name -> that step's introspected field schema (has_default/default per field) -
            # build_config_from_widgets() needs this to validate a step being enabled
            # actually has every required field filled in, not just to build the input widgets.
            step_schema_fields: dict[str, list[dict]] = {}

            steps = config.get("steps") if isinstance(config.get("steps"), dict) else {}
            disabled_steps = config.get("steps_disabled") if isinstance(config.get("steps_disabled"), dict) else {}
            # For pipeline_class lookup in build_config_from_widgets() regardless of which
            # table a step currently lives in - a step is never in both at once.
            all_steps_by_name = {**steps, **disabled_steps}

            async def load_steps() -> None:
                image = await pinned_image(project_dir)
                schema, pinned, available = await asyncio.gather(
                    nicegui_run.io_bound(docker_client.introspect_config_steps, project_dir, image=image),
                    nicegui_run.io_bound(docker_client.read_pinned_version, project_dir),
                    nicegui_run.io_bound(docker_client.list_available_versions),
                )
                docs_note = docker_client.docs_version_note(pinned, available[0] if available else None)
                steps_spinner.visible = False
                active_schema = schema.get("steps", {}) if schema else {}
                disabled_schema = schema.get("steps_disabled", {}) if schema else {}
                alternatives = schema.get("alternatives", {}) if schema else {}

                def render_step(step_name: str, step: dict, info: dict, *, enabled: bool) -> None:
                    can_toggle = step_name in _ORDER_INSENSITIVE_STEP_NAMES
                    if can_toggle:
                        switch = track(ui.switch("Enable this step", value=enabled))
                        step_enabled[step_name] = switch
                    expansion = ui.expansion(step_name).classes("w-full border rounded")
                    if not enabled:
                        expansion.classes("opacity-50")
                    options = alternatives.get(step_name, {})
                    class_names = {name: name.rsplit(".", 1)[-1] for name in options}
                    class_names.setdefault(step["pipeline_class"], step["pipeline_class"].rsplit(".", 1)[-1])
                    loaded = {step["pipeline_class"]: (step, info)}

                    def on_class_change(event: ValueChangeEventArguments) -> None:
                        # Back to the class the file has: its saved values return. Any other class
                        # starts from its own defaults, so the old class's parameters don't carry over.
                        new_step, new_info = loaded.get(event.value) or (
                            {"pipeline_class": event.value},
                            options[event.value],
                        )
                        fill(new_step, new_info)
                        mark_dirty()

                    def fill(step: dict, info: dict) -> None:
                        step_schema_fields[step_name] = info.get("fields", [])
                        all_steps_by_name[step_name] = step
                        caption = step["pipeline_class"] if enabled else f"{step['pipeline_class']} (disabled)"
                        expansion.props["caption"] = caption
                        body.clear()
                        fields = step_inputs[step_name] = {}
                        with body:
                            if info.get("summary"):
                                ui.label(info["summary"]).classes("text-sm text-gray-600")
                            if docs_url := docker_client.docs_url(step["pipeline_class"]):
                                ui.link("Documentation", docs_url, new_tab=True).classes("text-sm")
                            if "fields" in info:
                                if not info["fields"]:
                                    ui.label("No configurable options for this step.").classes("text-xs text-gray-500")
                                for field in info["fields"]:
                                    name = field["name"]
                                    current = field["current_value"]
                                    value = current if current is not None else field["default"]
                                    with ui.column().classes("w-full gap-0"):
                                        if isinstance(value, bool):
                                            element = ui.checkbox(name, value=value)
                                        elif isinstance(value, int | float):
                                            element = ui.number(name, value=value).classes("w-full")
                                        elif isinstance(value, str) or value is None:
                                            element = ui.input(name, value=value or "").classes("w-full")
                                        else:
                                            element = ui.input(name, value=_text_from_toml_value(value)).classes(
                                                "w-full"
                                            )
                                            value = "raw"
                                        if field["description"]:
                                            ui.label(field["description"]).classes("text-xs text-gray-500")
                                    track(element)
                                    fields[name] = (element, type(value) if value != "raw" else "raw")
                            else:
                                # Introspection failed for this step - fall back to bare
                                # key/value text editing rather than blocking the whole tab.
                                if "error" in info:
                                    ui.label(f"Couldn't introspect this step: {info['error']}").classes(
                                        "text-xs text-red"
                                    )
                                for name, current in step.items():
                                    if name == "pipeline_class":
                                        continue
                                    # Always TOML-literal text (strings quoted), since "raw" fields are
                                    # parsed back as TOML on save.
                                    shown = _text_from_toml_value(current)
                                    fields[name] = (track(ui.input(name, value=shown).classes("w-full")), "raw")

                    # The class-specific part (description, parameters) has its own container, so
                    # switching a step's class rebuilds just that, and nothing else on the tab.
                    with expansion:
                        if step_name in docker_client.SWITCHABLE_STEPS and len(class_names) > 1:
                            ui.select(
                                class_names, value=step["pipeline_class"], label="class", on_change=on_class_change
                            )
                        body = ui.column().classes("w-full gap-0")
                    fill(step, info)

                with steps_column:
                    if docs_note:
                        ui.label(docs_note).classes("text-sm text-orange-700")
                    for step_name, step in steps.items():
                        if not isinstance(step, dict) or "pipeline_class" not in step:
                            continue
                        render_step(step_name, step, active_schema.get(step_name, {}), enabled=True)
                    for step_name, step in disabled_steps.items():
                        if not isinstance(step, dict) or "pipeline_class" not in step:
                            continue
                        if step_name not in _ORDER_INSENSITIVE_STEP_NAMES:
                            # Shouldn't happen via this UI (only order-insensitive steps
                            # can be disabled through it) - if config.toml was hand-edited
                            # to put something else here, still show it so it isn't
                            # invisible, just without a switch (matches the "no toggle
                            # for order-sensitive steps" rule, whichever table it's in).
                            render_step(step_name, step, disabled_schema.get(step_name, {}), enabled=True)
                            continue
                        render_step(step_name, step, disabled_schema.get(step_name, {}), enabled=False)

            background_tasks.create(load_steps(), name="config-introspect")

            async def build_config_from_widgets() -> dict | None:
                """The config dict implied by the Configuration tab's current widget
                values - not necessarily what's saved to config.toml. Returns None
                (after ui.notify-ing the problem) if a "raw" TOML-literal field fails to
                parse, a required field is blank, or a blank None-defaulting field turns
                out not to be safe to omit (see `resolved_image`/verify_step_constructs
                below). Published via config_widgets_state so the Preview tab can read
                live, possibly-unsaved parameter values without a second, duplicate
                parameter-editing UI.
                """
                if pixel_size_input.value is None:
                    ui.notify(
                        "pixel_size is blank - PyOPIA needs the size of one image pixel in µm. "
                        "Enter it on the Configuration tab.",
                        type="negative",
                    )
                    return None
                updated: dict = {
                    "general": {
                        "raw_files": raw_files_input.value,
                        "pixel_size": pixel_size_input.value,
                        "log_level": log_level_select.value,
                    },
                    "steps": {},
                }
                if log_file_input.value:
                    updated["general"]["log_file"] = log_file_input.value

                def find_field(step_name: str, name: str) -> dict | None:
                    return next((f for f in step_schema_fields.get(step_name, []) if f["name"] == name), None)

                def first_missing_required_field(step_name: str, step_config: dict) -> str | None:
                    """The name of the first field with no real default (PyOPIA's own class
                    construction requires one) left blank/unset in `step_config`, or None if
                    every such field is filled. TOML also has no null type, so a required
                    field can never be written as the Python `None` a blank number input
                    produces - it must be caught here instead, before config.toml either
                    fails to write at all or ends up with a value PyOPIA can't run against.
                    """
                    for field in step_schema_fields.get(step_name, []):
                        if field["has_default"]:
                            continue
                        value = step_config.get(field["name"])
                        if value is None or value == "":
                            return field["name"]
                    return None

                # Resolved lazily (only if some step actually has a blank None-defaulting
                # field to verify) and cached here, since it's the same Docker image for
                # every step in one save/preview.
                resolved_image: str | None = None

                for step_name, fields in step_inputs.items():
                    step_config = {"pipeline_class": all_steps_by_name[step_name]["pipeline_class"]}
                    blank_none_default_fields = []
                    for name, (element, kind) in fields.items():
                        if kind is bool:
                            step_config[name] = element.value
                            continue
                        if kind == "raw":
                            try:
                                step_config[name] = _toml_value_from_text(element.value)
                            except tomllib.TOMLDecodeError as e:
                                ui.notify(f"{step_name}.{name}: {e}", type="negative")
                                return None
                            continue
                        if kind is int:
                            value = int(element.value) if element.value is not None else None
                        elif kind is float:
                            value = float(element.value) if element.value is not None else None
                        else:
                            value = element.value
                        # A blank/unset value for a field with a real default - whatever
                        # that default actually is (None, 'infer', a number, ...) - means
                        # "leave this unset", not "write this literal blank/null". PyOPIA
                        # steps guard on `is not None` (e.g. StatsToDisc's
                        # project_metadata_file) or switch on the exact string 'infer'
                        # (SilCamLoad's image_format), so writing "" instead breaks either
                        # way; omitting the key lets PyOPIA's own default actually apply.
                        field_info = find_field(step_name, name)
                        if (value is None or value == "") and field_info is not None and field_info["has_default"]:
                            if field_info["default"] is None:
                                # has_default=True/default=None is ambiguous by itself -
                                # could be genuinely optional, or a required value with no
                                # real default (see verify_step_constructs) - flagged for
                                # a real check below rather than assumed either way.
                                blank_none_default_fields.append(name)
                            continue
                        step_config[name] = value

                    switch = step_enabled.get(step_name)
                    enabled = switch is None or switch.value  # no switch = order-sensitive = always active
                    if enabled:
                        missing = first_missing_required_field(step_name, step_config)
                        if missing:
                            reason = "it can be saved" if switch is None else "this step can be enabled"
                            ui.notify(f"{step_name}.{missing} needs a value before {reason}", type="negative")
                            return None
                        if blank_none_default_fields:
                            if resolved_image is None:
                                resolved_image = await image_for_existing_project(project_dir)
                                if resolved_image is None:
                                    return None
                            kwargs = {k: v for k, v in step_config.items() if k != "pipeline_class"}
                            error = await nicegui_run.io_bound(
                                docker_client.verify_step_constructs,
                                project_dir,
                                step_config["pipeline_class"],
                                kwargs,
                                resolved_image,
                            )
                            if error:
                                fields_listed = ", ".join(blank_none_default_fields)
                                ui.notify(
                                    f"{step_name}: leaving {fields_listed} blank doesn't work here ({error})",
                                    type="negative",
                                )
                                return None
                        updated["steps"][step_name] = step_config
                    else:
                        updated.setdefault("steps_disabled", {})[step_name] = step_config
                return updated

            async def save_changes() -> None:
                updated = await build_config_from_widgets()
                if updated is None:
                    return
                try:
                    await nicegui_run.io_bound(docker_client.write_config, project_dir, updated)
                except OSError as e:
                    ui.notify(f"Couldn't save config.toml: {e}", type="negative")
                    return
                ui.notify("Configuration saved", type="positive")
                set_config_dirty(False)
                await refresh_project_state(is_project_change=False)

            config_widgets_state["project_dir"] = project_dir
            config_widgets_state["build_config"] = build_config_from_widgets

            ui.button("Save changes", on_click=save_changes).classes("mt-2")

    _EXPLORER_PAGE_SIZE = 12

    async def refresh_explorer(project_dir: Path) -> None:
        """(Re)build the Raw data explorer tab: a paginated grid of raw-image thumbnails
        for whatever `general.raw_files` currently matches.
        """
        explorer_container.clear()
        if docker_client.validate_project(project_dir) is not None:
            with explorer_container:
                ui.label(f"Project: {project_dir}").classes("font-mono text-sm text-gray-500 break-all")
                ui.label("No valid project selected.").classes("text-sm text-gray-500")
            return

        try:
            config = await nicegui_run.io_bound(docker_client.load_config, project_dir)
        except (OSError, tomllib.TOMLDecodeError) as e:
            with explorer_container:
                ui.label(f"Project: {project_dir}").classes("font-mono text-sm text-gray-500 break-all")
                ui.label(f"Couldn't read config.toml: {e}").classes("text-sm text-red")
            return
        if config is None:
            return  # io_bound cancellation guard, same reasoning as refresh_results()

        general = config.get("general") if isinstance(config.get("general"), dict) else {}
        raw_files_pattern = general.get("raw_files")

        with explorer_container:
            ui.label(f"Project: {project_dir}").classes("font-mono text-sm text-gray-500 break-all")
            if not raw_files_pattern:
                ui.label("This project's config.toml doesn't set general.raw_files yet.").classes(
                    "text-sm text-gray-500"
                )
                return

            outside_problem = docker_client.raw_files_problem(project_dir, raw_files_pattern)
            if outside_problem:
                ui.label(outside_problem).classes("text-sm text-orange-600")
                return
            # A large dataset can hold many thousands of files - list them off the event loop.
            raw_paths = await nicegui_run.io_bound(docker_client.list_raw_files, project_dir, raw_files_pattern)
            if not raw_paths:
                ui.label(f"No raw files found matching '{raw_files_pattern}'.").classes("text-sm text-gray-500")
                return

            async def clear_subset() -> None:
                current_config = await nicegui_run.io_bound(docker_client.load_config, project_dir)
                restored = docker_client.clear_raw_files_subset(project_dir, current_config)
                if restored is None:
                    return
                await nicegui_run.io_bound(docker_client.write_config, project_dir, restored)
                ui.notify("Restored the full raw_files pattern", type="positive")
                await refresh_config(project_dir)
                await refresh_explorer(project_dir)

            if raw_files_pattern == docker_client.RAW_FILES_SUBSET_FILENAME:
                original_pattern = docker_client.raw_files_original_pattern(project_dir)
                with ui.row().classes("items-center gap-2"):
                    ui.label(
                        f"⚠ Filtered to {len(raw_paths)} raw image(s) via a selected subset"
                        + (f" (originally '{original_pattern}')" if original_pattern else "")
                        + "."
                    ).classes("text-sm text-orange-600")
                    if original_pattern:
                        ui.button("Clear subset", on_click=clear_subset).props("dense")

            page_count = math.ceil(len(raw_paths) / _EXPLORER_PAGE_SIZE)
            state = {"page": 0}
            # Selected raw files for a subset, kept across page navigation within this one
            # Explorer load (reset, like `state` above, each time refresh_explorer runs) -
            # a checkbox's checked state on any given page is just `raw_path in selected`.
            selected: set[Path] = set()

            with ui.row().classes("items-center gap-2"):
                ui.label(f"{len(raw_paths)} raw files.").classes("text-sm text-gray-500")
                first_n_input = ui.number("Number of images", min=1, max=len(raw_paths), precision=0)
                first_n_input.classes("w-40")
                use_first_n_button = ui.button("Use only the first N as raw_files")
                use_first_n_button.tooltip(
                    "Narrow this project to its first N images, in order - e.g. a quick test run "
                    "against a large dataset. A button to revert appears above once applied."
                )

            with ui.row().classes("items-center gap-2"):
                previous_button = ui.button("Previous")
                next_button = ui.button("Next")
                refresh_button = ui.button("Refresh")
                refresh_button.tooltip(
                    "Reconvert every image on this page from scratch, ignoring any "
                    "already-cached thumbnails - use this after changing config.toml's "
                    "load step, since old previews from before the change won't update "
                    "on their own"
                )
                page_label = ui.label().classes("text-sm text-gray-500")

            with ui.row().classes("items-center gap-2"):
                select_all_button = ui.button("Select all on this page")
                select_all_button.tooltip("e.g. for a quick test run against just this page, rather than everything")
                clear_selection_button = ui.button("Clear selection")
                use_subset_button = ui.button("Use selected as raw_files")
                use_subset_button.tooltip(
                    "Narrow this project to just the selected images - e.g. to process a "
                    "chosen slice of a larger dataset. A button to revert appears above once applied."
                )
                selection_label = ui.label("0 selected").classes("text-sm text-gray-500")

            def update_selection_controls() -> None:
                selection_label.set_text(f"{len(selected)} selected")
                use_subset_button.set_enabled(bool(selected))

            def toggle_selected(raw_path: Path, checked: bool) -> None:
                if checked:
                    selected.add(raw_path)
                else:
                    selected.discard(raw_path)
                update_selection_controls()

            async def select_all_on_page() -> None:
                page = state["page"]
                page_paths = raw_paths[page * _EXPLORER_PAGE_SIZE : (page + 1) * _EXPLORER_PAGE_SIZE]
                selected.update(page_paths)
                update_selection_controls()
                await show_page()

            async def clear_selection() -> None:
                selected.clear()
                update_selection_controls()
                await show_page()

            async def narrow_to(ordered: list[Path], description: str) -> None:
                current_config = await nicegui_run.io_bound(docker_client.load_config, project_dir)
                new_config = docker_client.apply_raw_files_subset(project_dir, current_config, ordered)
                await nicegui_run.io_bound(docker_client.write_config, project_dir, new_config)
                ui.notify(f"raw_files narrowed to {description}", type="positive")
                await refresh_config(project_dir)
                await refresh_explorer(project_dir)

            async def use_selected_as_subset() -> None:
                if not selected:
                    return
                # Chronological (raw_paths) order, not selection-click order - chunking and
                # background-correction both depend on processing files in sequence.
                ordered = [p for p in raw_paths if p in selected]
                await narrow_to(ordered, f"the {len(ordered)} selected image(s)")

            async def use_first_n_as_subset() -> None:
                if first_n_input.value is None:
                    ui.notify("Enter how many images to use.", type="warning")
                    return
                count = int(first_n_input.value)
                if count < 1:
                    ui.notify("Enter how many images to use.", type="warning")
                    return
                if count >= len(raw_paths):
                    ui.notify(f"The project only has {len(raw_paths)} images, so all of them are already used.")
                    return
                await narrow_to(raw_paths[:count], f"the first {count} image(s)")

            progress_label = ui.label().classes("text-sm text-gray-500")
            progress_label.visible = False
            progress_bar = ui.linear_progress(value=0, show_value=False)
            progress_bar.visible = False
            grid = ui.grid(columns=4).classes("w-full gap-2")

            def update_page_controls() -> None:
                page = state["page"]
                page_label.set_text(f"Page {page + 1} of {page_count} ({len(raw_paths)} raw files)")
                previous_button.set_enabled(page > 0)
                next_button.set_enabled(page < page_count - 1)

            async def show_page(force: bool = False) -> None:
                page = state["page"]
                update_page_controls()

                page_paths = raw_paths[page * _EXPLORER_PAGE_SIZE : (page + 1) * _EXPLORER_PAGE_SIZE]
                # Ordered the same way page_paths is (not a set) - this is the order images are
                # actually sent for conversion, and each one's grid cell now fills in as soon as
                # *that* image is done, so converting out of order would visibly fill the grid
                # out of order too, even though every cell's own position stays correctly sorted.
                to_convert = (
                    list(page_paths)
                    if force
                    else [p for p in page_paths if not docker_client.thumbnail_path(project_dir, p).is_file()]
                )
                to_convert_set = set(to_convert)  # membership checks only, not iteration

                def render_cell(raw_path: Path, *, pending: bool, error: str | None) -> None:
                    """Add a raw file's current content into the calling `with cell:` block -
                    its thumbnail/error, or a spinner while it's still pending (re)conversion,
                    rather than a stale thumbnail in the process of being replaced, which could
                    otherwise look like an up to date result when it's actually about to be
                    overwritten. Always includes a selection checkbox, regardless of
                    pending/error/loaded state, so "Select all on this page" works even
                    while thumbnails are still converting.
                    """
                    checkbox = ui.checkbox(
                        value=raw_path in selected, on_change=lambda e, p=raw_path: toggle_selected(p, e.value)
                    ).props("dense")
                    checkbox.tooltip("Select this image for a raw_files subset")
                    if pending:
                        ui.spinner(size="md")
                    elif error:
                        hint = docker_client.interpret_thumbnail_error(error) or error
                        ui.icon("broken_image", size="lg").classes("text-red").tooltip(hint)
                    else:
                        thumb_path = docker_client.thumbnail_path(project_dir, raw_path)
                        if thumb_path.is_file():
                            ui.image(thumb_path).classes("w-32 h-32 object-cover rounded")
                            preview_link = ui.button("Preview →", on_click=lambda p=raw_path: use_in_preview(p)).props(
                                "dense size=sm"
                            )
                            preview_link.tooltip("Use this image on the Preview tab")
                    ui.label(raw_path.name).classes("text-xs text-gray-500 break-all text-center")

                grid.clear()
                cells: dict[Path, ui.column] = {}
                with grid:
                    for raw_path in page_paths:
                        with ui.column().classes("items-center gap-1") as cell:
                            render_cell(raw_path, pending=raw_path in to_convert_set, error=None)
                        cells[raw_path] = cell

                if to_convert:

                    def update_progress(done: int, total: int) -> None:
                        progress_bar.set_value(done / total)
                        progress_label.set_text(f"Converting raw image {done} of {total}…")

                    def update_cell(raw_path: Path, error: str | None) -> None:
                        cells[raw_path].clear()
                        with cells[raw_path]:
                            render_cell(raw_path, pending=False, error=error)

                    progress_bar.set_value(0)
                    progress_label.set_text(f"Converting raw image 0 of {len(to_convert)}…")
                    progress_bar.visible = True
                    progress_label.visible = True
                    image = await pinned_image(project_dir)
                    await docker_client.generate_thumbnails(
                        project_dir, to_convert, image=image, on_progress=update_progress, on_image_done=update_cell
                    )
                    progress_bar.visible = False
                    progress_label.visible = False

            async def go_previous() -> None:
                state["page"] -= 1
                await show_page()

            async def go_next() -> None:
                state["page"] += 1
                await show_page()

            previous_button.on_click(go_previous)
            next_button.on_click(go_next)
            refresh_button.on_click(lambda: show_page(force=True))
            select_all_button.on_click(select_all_on_page)
            clear_selection_button.on_click(clear_selection)
            use_subset_button.on_click(use_selected_as_subset)
            use_first_n_button.on_click(use_first_n_as_subset)
            update_selection_controls()

            # Converting a page of a large dataset's raw images can take a while, so it only
            # starts by itself when there's nothing to convert; otherwise the user starts it
            # (Next/Previous, Select all and Refresh load a page as well).
            first_page = raw_paths[:_EXPLORER_PAGE_SIZE]
            if all(docker_client.thumbnail_path(project_dir, p).is_file() for p in first_page):
                await show_page()
            else:
                update_page_controls()
                with grid:
                    with ui.column().classes("col-span-4 items-start gap-2"):
                        ui.label(
                            "Thumbnails aren't loaded yet - converting raw images can take a while for large datasets."
                        ).classes("text-sm text-gray-500")
                        ui.button("Load thumbnails", on_click=lambda: show_page())

    # Converting a page of raw-image thumbnails is comparatively slow (a real Docker
    # call per page) - loaded lazily, only once the Explorer tab is actually opened,
    # rather than eagerly on every project-folder change like Configuration's (much
    # cheaper, one call for the whole config) content is. Tracks which project_dir the
    # currently-shown content was loaded for, so switching tabs back and forth doesn't
    # keep reloading unnecessarily.
    explorer_state: dict[str, Path | None] = {"project_dir": None, "loaded_for": None}

    async def load_explorer_if_needed() -> None:
        project_dir = explorer_state["project_dir"]
        if tabs.value == "explorer" and project_dir is not None and explorer_state["loaded_for"] != project_dir:
            explorer_state["loaded_for"] = project_dir
            await refresh_explorer(project_dir)

    tabs.on_value_change(lambda: background_tasks.create(load_explorer_if_needed(), name="explorer-lazy-load"))

    async def choose_version_when_configuration_opens(event: ValueChangeEventArguments) -> None:
        """An unprocessed project has no version yet, and the Configuration tab shows the
        parameters of whichever version it asks - so ask first, then rebuild the tab with it."""
        project_dir = config_widgets_state["project_dir"]
        if event.value != "config" or project_dir is None or "PYOPIA_GUI_DOCKER_IMAGE" in os.environ:
            return
        if await nicegui_run.io_bound(docker_client.read_pinned_version, project_dir):
            return
        if str(project_dir) in chosen_versions_this_session:
            return
        await image_for_new_project(project_dir)
        if str(project_dir) in chosen_versions_this_session:
            await refresh_config(project_dir)

    tabs.on_value_change(choose_version_when_configuration_opens)

    async def refresh_processor_limit_if_on_process_tab() -> None:
        # The raw-file count changes with the project and with a narrowed subset (Explorer),
        # so it's re-read whenever the Process tab is opened.
        if tabs.value == "process":
            await apply_processor_limit()

    tabs.on_value_change(
        lambda: background_tasks.create(refresh_processor_limit_if_on_process_tab(), name="processor-limit-refresh")
    )

    # "run_dir" tracks the on-disk folder (project_dir / PREVIEW_DIR_NAME / <run id>)
    # holding the most recent successful preview's overlay/slice images, so it can be
    # deleted once a newer run's images have replaced it on screen - never before, so
    # a still-displayed image is never pulled out from under the browser mid-view.
    preview_state: dict[str, Path | None] = {"project_dir": None, "selected_sample": None, "run_dir": None}

    async def use_in_preview(raw_path: Path) -> None:
        preview_state["selected_sample"] = raw_path
        tabs.value = "preview"
        if preview_state["project_dir"] is not None:
            await refresh_preview(preview_state["project_dir"])

    async def refresh_preview(project_dir: Path) -> None:
        """(Re)build the Preview tab: a prompt to pick a sample image (via the Raw
        data explorer tab's "Preview →" button on any thumbnail), or the selected
        sample plus a "Run preview" button and the last result, if any.
        """
        preview_container.clear()
        if docker_client.validate_project(project_dir) is not None:
            with preview_container:
                ui.label(f"Project: {project_dir}").classes("font-mono text-sm text-gray-500 break-all")
                ui.label("No valid project selected.").classes("text-sm text-gray-500")
            return

        def go_to_explorer() -> None:
            tabs.value = "explorer"

        with preview_container:
            ui.label(f"Project: {project_dir}").classes("font-mono text-sm text-gray-500 break-all")
            sample = preview_state["selected_sample"]
            if sample is None:
                ui.label("Pick a sample image from the Raw data explorer tab first.").classes("text-sm text-gray-500")
                ui.button("Go to Raw data explorer", on_click=go_to_explorer)
                return

            ui.label(sample.name).classes("text-sm font-medium")
            thumb_path = docker_client.thumbnail_path(project_dir, sample)
            if thumb_path.is_file():
                ui.image(thumb_path).classes("w-32 h-32 object-cover rounded")

            result_container = ui.column().classes("w-full gap-2")

            def render_result(result: dict) -> None:
                result_container.clear()
                overlay_path = result.get("overlay_path")
                slice_paths = result.get("slice_paths")
                z_values = result.get("z_values")
                if overlay_path is not None:
                    preview_state["run_dir"] = overlay_path.parent
                elif slice_paths:
                    preview_state["run_dir"] = slice_paths[0].parent
                with result_container:
                    if result["background_step_skipped"]:
                        ui.label(
                            "⚠ Background correction was skipped for this preview - the project "
                            "doesn't have enough other raw files to build a real background "
                            "estimate alongside this one (it needs several images, same as a real "
                            "run would). Treat this preview's segmentation/stats as approximate."
                        ).classes("text-xs text-orange-600")
                    if slice_paths:
                        start_index = len(slice_paths) // 2
                        slice_image = ui.image(slice_paths[start_index]).classes(
                            "w-full max-w-2xl border border-gray-300"
                        )
                        depth_label = ui.label().classes("text-sm text-gray-500")

                        def show_slice(index: int) -> None:
                            slice_image.set_source(slice_paths[index])
                            if z_values:
                                depth_label.set_text(f"Depth: {z_values[index]:.2f} mm")
                            else:
                                depth_label.set_text(f"Slice {index + 1} of {len(slice_paths)}")

                        ui.slider(
                            min=0,
                            max=len(slice_paths) - 1,
                            step=1,
                            value=start_index,
                            on_change=lambda e: show_slice(int(e.value)),
                        )
                        show_slice(start_index)
                        ui.label(
                            "Raw reconstruction at each depth - dragging redraws instantly, "
                            "no particle outlines shown here."
                        ).classes("text-xs text-gray-500")
                    if overlay_path is not None and overlay_path.is_file():
                        ui.image(overlay_path).classes("w-full max-w-2xl border border-gray-300")
                        ui.label("Detected particles").classes("text-xs text-gray-500")
                    ui.label(f"{result['particle_count']} particle(s) found").classes("text-md")
                    if result["d50_microns"] is not None:
                        ui.label(f"d50 (median particle size): {result['d50_microns']:.1f} µm").classes("text-md")
                    else:
                        ui.label("d50: n/a - no particles found").classes("text-md")
                    if result["saturation"] is not None:
                        ui.label(f"Saturation: {result['saturation']:.1f}%").classes("text-md")

            async def run_preview() -> None:
                build_config = config_widgets_state["build_config"]
                if build_config is None or config_widgets_state["project_dir"] != project_dir:
                    ui.notify("Configuration is still loading - try again in a moment", type="warning")
                    return
                config = await build_config()
                if config is None:
                    return  # a bad "raw" field already notified the user, same as save_changes()
                run_button.disable()
                image = await resolve_run_image(project_dir)
                if image is None:
                    run_button.enable()
                    return

                # Real background correction needs several real raw files to seed its
                # moving-average stack - gather as many as the configured step actually
                # needs (preferring files preceding this sample, falling back to
                # following ones too if needed - see select_background_context). Falls
                # back to no context (preview_pipeline substitutes the step away
                # instead) if there aren't enough, or general.raw_files isn't set.
                context_raw_paths: list[Path] = []
                required_context = docker_client.required_background_context(config)
                if required_context > 0:
                    general = config.get("general") if isinstance(config.get("general"), dict) else {}
                    raw_files_pattern = general.get("raw_files")
                    if raw_files_pattern:
                        raw_paths = docker_client.list_raw_files(project_dir, raw_files_pattern)
                        context_raw_paths = docker_client.select_background_context(raw_paths, sample, required_context)

                set_status("Running preview…", busy=True)

                def on_preview_progress(message: str) -> None:
                    set_status(f"Running preview… {message}", busy=True)

                result = await docker_client.preview_pipeline(
                    project_dir,
                    config,
                    sample,
                    image,
                    on_progress=on_preview_progress,
                    context_raw_paths=context_raw_paths,
                )
                run_button.enable()
                if not result["ok"]:
                    message = docker_client.interpret_preview_error(result["error"]) or result["error"]
                    log.push(f"→ preview error: {message}", classes="text-yellow-300 font-bold")
                    set_status(message, busy=False)
                    ui.notify(message, type="negative")
                    return
                set_status("Preview ready", busy=False)
                old_run_dir = preview_state["run_dir"]
                render_result(result)
                if old_run_dir is not None and old_run_dir.is_dir():
                    shutil.rmtree(old_run_dir, ignore_errors=True)

            run_button = ui.button("Run preview", on_click=run_preview)
            run_button.tooltip(
                "Runs the current processing parameters - including any unsaved "
                "Configuration tab edits - against this one image only"
            )

    async def refresh_project_state(*, is_project_change: bool = True) -> None:
        """Update tab availability for the current project folder, and jump to Results
        if it already has output - opening an already-processed project should show
        whatever's available immediately, not require a fresh run to see it. This jump
        happens before Configuration's own (slower) content load, so it's never delayed
        behind it - Explorer's own content loads lazily instead, see above.

        `is_project_change` distinguishes a real project-folder change from a
        save-triggered refresh of the *same* project (`save_changes()` passes
        `is_project_change=False`) - jumping to Results, or silently clearing
        whatever sample image was picked on the Preview tab, right after clicking
        Save changes would be jarring and isn't what a save is actually for.
        """
        project_dir = Path(folder_input.value.strip()).expanduser().resolve()
        process_project_label.set_text(f"Project: {project_dir}")
        problem = docker_client.validate_project(project_dir)
        is_valid = problem is None
        project_problem_label.set_text(f"The other tabs are unavailable: {problem}" if problem else "")
        project_problem_label.set_visibility(not is_valid)
        process_tab.set_enabled(is_valid)
        config_tab.set_enabled(is_valid)
        explorer_tab.set_enabled(is_valid)
        preview_tab.set_enabled(is_valid)
        explorer_state["project_dir"] = project_dir if is_valid else None
        explorer_state["loaded_for"] = None  # force a fresh load next time Explorer is opened
        if is_project_change:
            # A sample picked in a previous project (or a previous visit to this
            # one) is no longer meaningful once the project folder changes - reset
            # it rather than let a stale selection silently persist across an
            # unrelated project.
            preview_state["project_dir"] = project_dir if is_valid else None
            preview_state["selected_sample"] = None
        elif not is_valid:
            preview_state["project_dir"] = None
            preview_state["selected_sample"] = None

        try:
            has_results = is_valid and (project_dir / docker_client.stats_filename(project_dir)).is_file()
        except _STATS_READ_ERRORS:
            has_results = False

        if has_results:
            results_tab.enable()
            await refresh_results(project_dir)
            if is_project_change:
                tabs.value = "results"
        else:
            results_tab.disable()

        if is_valid:
            await refresh_config(project_dir)
        background_tasks.create(apply_processor_limit(), name="processor-limit")  # may ask Docker, so not awaited
        await refresh_preview(project_dir)
        await load_explorer_if_needed()  # covers already being on the Explorer tab

    folder_input.on_value_change(lambda: background_tasks.create(refresh_project_state(), name="project-state"))
    background_tasks.create(refresh_project_state(), name="initial-project-state")

    async def on_create() -> None:
        project_dir = Path(folder_input.value.strip()).expanduser().resolve()
        if project_dir.exists():
            ui.notify(
                f"{project_dir} already exists - pick a new folder, or click "
                "'Run processing' if it's already a PyOPIA project.",
                type="negative",
            )
            return

        confirmed, chosen_version, instrument = await _confirm_create(project_dir)
        if not confirmed:
            return

        create_button.disable()
        log.clear()
        results_container.clear()
        with results_container:
            ui.label("No results yet - run processing first.").classes("text-sm text-gray-500")
        set_status("Creating example project…", busy=True)
        parent_dir = project_dir.parent
        parent_dir.mkdir(parents=True, exist_ok=True)
        if chosen_version:
            # Remembered so the very first "Run processing" click doesn't ask again -
            # there's nothing on disk yet for it to read this choice back from.
            chosen_versions_this_session[str(project_dir)] = chosen_version
        image = docker_client.image_for_version(chosen_version)
        command = docker_client.init_project_command(parent_dir, project_dir.name, image=image, instrument=instrument)
        exit_code, lines = await run_streamed_to_log(command)
        if exit_code == 0:
            set_status("Example project created", busy=False)
            ui.notify("Example project created", type="positive")
            await refresh_project_state()
            tabs.value = "process"
        else:
            report_failure(lines, "Failed to create example project", image)
        create_button.enable()

    current_run: dict = {"container": None, "cancelled": False}

    async def on_cancel() -> None:
        container = current_run["container"]
        if not container or not await _confirm_cancel_processing():
            return
        current_run["cancelled"] = True
        cancel_button.disable()
        set_status("Cancelling…", busy=True)
        stopped = await nicegui_run.io_bound(docker_client.stop_container, container)
        if not stopped and await nicegui_run.io_bound(docker_client.container_is_running, container):
            current_run["cancelled"] = False
            cancel_button.enable()
            ui.notify("Couldn't stop the run - check that Docker is running.", type="negative")

    async def on_run() -> None:
        project_dir = Path(folder_input.value.strip()).expanduser().resolve()
        error = docker_client.validate_project(project_dir)
        if not error:
            try:
                raw_files_pattern = (docker_client.load_config(project_dir).get("general") or {}).get("raw_files")
            except (OSError, tomllib.TOMLDecodeError):
                raw_files_pattern = None
            if isinstance(raw_files_pattern, str):
                error = docker_client.raw_files_problem(project_dir, raw_files_pattern)
        if error:
            ui.notify(error, type="negative")
            return

        token = secrets.token_hex(8)
        container_name = docker_client.new_container_name()
        holder = await nicegui_run.io_bound(run_lock.acquire, project_dir, token, container_name)
        if holder is not None:
            if not await _confirm_clear_run_lock(holder):
                return
            await nicegui_run.io_bound(run_lock.clear, project_dir)
            holder = await nicegui_run.io_bound(run_lock.acquire, project_dir, token, container_name)
            if holder is not None:
                ui.notify("Couldn't take over this project - another run just started.", type="negative")
                return

        async def keep_lock_fresh() -> None:
            while True:
                await asyncio.sleep(run_lock.HEARTBEAT_SECONDS)
                await nicegui_run.io_bound(run_lock.touch, project_dir, token)

        heartbeat = background_tasks.create(keep_lock_fresh(), name="run-lock-heartbeat")
        try:
            await run_processing(project_dir, container_name)
        finally:
            heartbeat.cancel()
            await nicegui_run.io_bound(run_lock.release, project_dir, token)

    async def run_processing(project_dir: Path, container_name: str) -> None:
        run_button.disable()
        set_status("Checking PyOPIA version…", busy=True)
        image = await resolve_run_image(project_dir)
        if image is None:
            set_status("Ready", busy=False)
            run_button.enable()
            return

        num_chunks = int(num_chunks_input.value or 1)
        strategy = strategy_select.value
        limits = await nicegui_run.io_bound(docker_client.docker_limits)
        if limits is not None and num_chunks > docker_client.max_processors(limits):
            ui.notify(
                f"Docker has memory for at most {docker_client.max_processors(limits)} processors here - "
                "processing not started.",
                type="negative",
            )
            set_status("Ready", busy=False)
            run_button.enable()
            return
        try:
            run_config = await nicegui_run.io_bound(docker_client.load_config, project_dir)
        except (OSError, tomllib.TOMLDecodeError):
            run_config = None
        classifier_problem = (
            docker_client.classifier_problem(run_config)
            or docker_client.centred_background_problem(run_config, num_chunks)
            if run_config
            else None
        )
        if classifier_problem:
            ui.notify(f"{classifier_problem} - processing not started.", type="negative", multi_line=True)
            set_status("Ready", busy=False)
            run_button.enable()
            return
        file_count = await count_raw_files(project_dir)
        if file_count is not None and num_chunks > docker_client.max_chunks_for_files(file_count):
            ui.notify(
                f"This project has {file_count} raw images, and PyOPIA needs at least two per processor, so at "
                f"most {docker_client.max_chunks_for_files(file_count)} processors can be used - "
                "processing not started.",
                type="negative",
            )
            set_status("Ready", busy=False)
            run_button.enable()
            return
        if num_chunks > 1 and await nicegui_run.io_bound(docker_client.output_uses_append, project_dir):
            # PyOPIA's own check_chunks() rejects num_chunks > 1 against append=true outright -
            # caught here, before the output folder below is cleared, so a misconfigured run
            # fails without destroying existing results for nothing.
            ui.notify(
                "Using more than one processor requires steps.output.append = false "
                "(set on the Configuration tab) - processing not started.",
                type="negative",
                multi_line=True,
            )
            set_status("Ready", busy=False)
            run_button.enable()
            return

        # Clear this project's real output folder before running, not just the UI's own
        # stale state below - PyOPIA's own per-image STATS output (used when the
        # config's output step has append=false) has no way to tell a fresh run's files
        # apart from an old run's when merging: merge-mfdata just globs every
        # *Image-D*-STATS.nc file sitting in the folder, with no freshness check at all.
        # A narrowed raw_files pattern, a removed/renamed raw image, or a run that failed
        # partway through could otherwise leave stale per-image files that silently get
        # merged into what looks like a fresh, current result. PyOPIA's own
        # conflict-rename safety net only covers the single combined -STATS.nc file,
        # not the per-image ones.
        output_dir = await nicegui_run.io_bound(docker_client.output_directory, project_dir)
        await nicegui_run.io_bound(shutil.rmtree, output_dir, ignore_errors=True)

        # Clear everything left over from a previous run, now that this one's actually
        # starting - otherwise a new run can look like it's continuing an old one, or a
        # failed rerun can leave a stale (and no longer accurate) montage/stats on the
        # Results tab.
        log.clear()
        results_container.clear()
        with results_container:
            ui.label("Processing is running…").classes("text-sm text-gray-500")
        set_status("Running processing (this can take a few minutes)…", busy=True)

        # `process --progress-file` only exists in newer PyOPIA versions - an older pinned
        # project just keeps the plain spinner.
        progress_file = (
            docker_client.PROGRESS_FILENAME
            if docker_client.supports_recent_cli(docker_client.image_version(image))
            else None
        )

        try:
            config = await nicegui_run.io_bound(docker_client.load_config, project_dir)
        except (OSError, tomllib.TOMLDecodeError):
            config = {}
        images_before_timing = docker_client.warmup_images(config, num_chunks)

        async def show_progress() -> None:
            timing_start: tuple[int, float] | None = None  # (images done, time) once warmed up
            while True:
                progress = await nicegui_run.io_bound(docker_client.read_progress, project_dir, num_chunks)
                if progress and progress[1]:
                    processed, total = progress
                    if timing_start is None and processed >= images_before_timing:
                        timing_start = (processed, time.monotonic())
                    already_done, started = timing_start or (processed, time.monotonic())
                    process_progress_bar.set_value(processed / total)
                    process_progress_bar.visible = True
                    set_status(
                        docker_client.progress_text(processed, total, time.monotonic() - started, already_done),
                        busy=True,
                    )
                await asyncio.sleep(1)

        progress_task = None
        if progress_file:
            await nicegui_run.io_bound(docker_client.clear_progress_files, project_dir, num_chunks)
            progress_task = background_tasks.create(show_progress(), name="process-progress")
        current_run.update(container=container_name, cancelled=False)
        cancel_button.enable()
        cancel_button.visible = True
        try:
            exit_code, lines = await run_streamed_to_log(
                docker_client.process_command(
                    project_dir,
                    image=image,
                    num_chunks=num_chunks,
                    strategy=strategy,
                    progress_file=progress_file,
                    container_name=container_name,
                    limits=limits,
                )
            )
        finally:
            cancel_button.visible = False
            current_run["container"] = None
            if progress_task:
                progress_task.cancel()
                process_progress_bar.visible = False
                await nicegui_run.io_bound(docker_client.clear_progress_files, project_dir, num_chunks)
        if current_run["cancelled"] and exit_code != 0:
            await nicegui_run.io_bound(shutil.rmtree, output_dir, ignore_errors=True)
            log.push("→ Processing cancelled - partial results discarded", classes="text-yellow-300 font-bold")
            set_status("Processing cancelled - partial results discarded", busy=False)
            ui.notify("Processing cancelled", type="warning")
            await refresh_project_state()
            run_button.enable()
            return
        if exit_code != 0:
            report_failure(lines, "Processing failed", image, during_processing=True)
            run_button.enable()
            return
        # With more than one processor PyOPIA exits normally even when every worker crashed at
        # start-up (the traceback is in the log), so "finished" is only believed if results exist.
        if not any(output_dir.glob("*STATS.nc")):
            report_failure(
                lines, "Processing wrote no results - PyOPIA's workers failed", image, during_processing=True
            )
            run_button.enable()
            return
        ui.notify("Processing complete", type="positive")

        # merge-mfdata combines per-image files into one - only meaningful when the
        # output step's append=false (per-image files). With the default append=true,
        # `process` already wrote the single combined file directly; there's nothing
        # to merge, and PyOPIA's own merge-mfdata raises ZeroDivisionError against an
        # empty file list rather than a no-op, so it must be skipped in that case.
        uses_append = await nicegui_run.io_bound(docker_client.output_uses_append, project_dir)
        if not uses_append:
            set_status("Merging results…", busy=True)
            merge_exit_code, merge_lines = await run_streamed_to_log(
                docker_client.merge_mfdata_command(project_dir, image=image)
            )
            if merge_exit_code != 0:
                report_failure(merge_lines, "Merging processed stats failed", image)
                run_button.enable()
                return

        # A previous montage was built from whatever stats existed before this run -
        # now that reprocessing has produced fresh stats, that montage no longer
        # necessarily matches them. Remove it rather than leave a stale one displayed;
        # the Results tab's own "Generate montage" button makes a new one on demand.
        for montage_name in MONTAGE_FILENAMES:
            (project_dir / montage_name).unlink(missing_ok=True)
            (project_dir / montage_name).with_suffix(".json").unlink(missing_ok=True)

        set_status("Done", busy=False)
        await refresh_project_state()
        run_button.enable()

    create_button.on_click(on_create)
    run_button.on_click(on_run)
    cancel_button.on_click(on_cancel)


def run() -> None:
    # NiceGUI's own default host is 0.0.0.0 (every network interface) - there's no
    # authentication of any kind, so binding to localhost only is the safe default;
    # PYOPIA_GUI_HOST opts back in for anyone who deliberately wants LAN access.
    ui.run(title="pyopia-gui", host=os.environ.get("PYOPIA_GUI_HOST", "127.0.0.1"), reload=False)


if __name__ in {"__main__", "__mp_main__"}:
    run()
