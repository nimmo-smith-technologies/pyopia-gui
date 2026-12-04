# Using pyopia-gui

This page covers the app itself once it's installed and running - see
[Installing pyopia-gui](installing.md) if you're not there yet.

## The main screen

Once Docker's ready, pyopia-gui walks you through the stages of a processing run as
tabs - each one only usable once it's actually relevant:

1. **Project** - always available. The **Project folder** field is the folder
   pyopia-gui will create an example project in, and/or process; it starts out
   pointing at a ready-made example location. Click **Browse…** to pick a different
   folder, or type a path directly. **Create example project** downloads a small
   set of example images and a matching configuration file into it - for either a
   SilCam or a holographic (holo) instrument, your choice.
2. **Raw data explorer** - becomes available once the Project folder field points at
   a valid PyOPIA project. Browse a paginated grid of thumbnails of that project's raw
   images - see [Browsing raw data](#browsing-raw-data) below.
3. **Configuration** - becomes available once the Project folder field points at a
   valid PyOPIA project. Lets you view and edit that project's `config.toml` without
   needing a text editor - see [Editing a project's configuration](#editing-a-projects-configuration)
   below.
4. **Preview** - becomes available once the Project folder field points at a valid
   PyOPIA project. Run the current processing parameters against a single sample
   image to quickly check the effect of a change, without waiting for a full batch
   run - see [Previewing parameter effects on one image](#previewing-parameter-effects-on-one-image)
   below.
5. **Process** - becomes available once the Project folder field points at a valid
   PyOPIA project (a folder with a `config.toml`). **Run processing** runs PyOPIA
   on it - once finished, results are available on the Results tab (including
   generating a montage there, on demand - it isn't built automatically).
   **Starting a run clears the project's existing output folder first**, so old
   results are never left behind to potentially get mixed into new ones. While it
   runs, a progress bar shows how many images have been processed so far, with an
   estimate of the time remaining (needs PyOPIA 2.18.0 or newer - an older project
   just shows a spinner and the log). A
   **Processors to use** setting lets you split the run across multiple chunks for
   a speedup on a multi-core machine (requires the project's `steps.output.append`
   setting to be `false`). Each processor needs roughly 5 GB of memory (measured on
   the holographic example), so pyopia-gui limits the setting to what Docker has room
   for, and to half the project's number of images (PyOPIA needs at least two per
   processor - a note under the setting shows both limits), and caps the processing container at 80% of Docker's CPUs and memory with no
   swap, so a run that outgrows them can't take the whole computer down. A run that
   goes quiet for ten minutes is stopped, and the usual cause is a worker running
   out of memory - try fewer processors. The centred background step (available in the
   pyopia-nst build, see below) only works with one processor, so pyopia-gui won't start
   a run with more than one while it's switched on.
6. **Results** - becomes available once that project actually has results (a
   processed stats file). If you point pyopia-gui at an already-processed project,
   it jumps here automatically and shows whatever's already there - see
   [Reviewing results](#reviewing-results) below.
While a run is going, a **Cancel processing** button appears next to **Run processing**.
It asks for confirmation, then stops the run and discards what it had produced so far - a
partly processed dataset would give misleading statistics - so you can start again.

Only one run can use a project folder at a time: while a run is going, pyopia-gui keeps a
small `.pyopia_gui_running` marker in the folder, and starting another run - from a second
window, or another copy of the app - asks first, since two runs writing to the same folder
would mix their results. If the app was closed or crashed mid-run, the marker is replaced
automatically once it's gone stale; if you're sure nothing is running, **Clear and run
anyway** removes it.

Below the tabs, a **status line** shows what's currently happening, and a **log
panel** shows PyOPIA's own output in detail - useful if something goes wrong and you
want to see exactly what happened. Both stay visible no matter which tab you're on.

The pyopia-gui version is shown in the header at all times - it also checks for a
newer release and shows a link to it there if one's available - alongside an
**About** link with the license and third-party attributions. Hovering over any
element on the page shows a short explanation too.

## Trying it out

The quickest way to see pyopia-gui working:

1. Click **Create example project**, pick an instrument (SilCam or holo), and
   confirm. This downloads some example data - it can take a little while the first
   time, since it also needs to download PyOPIA's Docker image if you don't already
   have it. (Holo example data needs PyOPIA 2.18.0 or newer, so choosing holo only
   offers those versions.)
2. Switch to the **Process** tab (now enabled) and click **Run processing**.
3. Once processing finishes, pyopia-gui switches to the **Results** tab automatically.
   It shows the exact PyOPIA version that produced the results - read from the
   project's own output, so it's always an accurate record, useful if you need to
   report which version of PyOPIA your results came from - plus a **Generate montage**
   button (montages aren't built automatically) and summary statistics: particle
   count, d50 (median particle size), and a size-distribution chart. See
   [Reviewing results](#reviewing-results) below for exporting these, and filtering
   by aux data.

## Using your own data

Instead of the example project, you can point pyopia-gui at any folder that already
has a PyOPIA project set up in it (a `config.toml` file, plus your images) - type or
browse to that folder in the **Project folder** field, then use the **Raw data
explorer** tab to check the right images are there, the **Configuration** tab to
review/adjust its settings, and the **Process** tab to run it. Getting your own raw
images into a project folder in the first place currently needs to be done outside
pyopia-gui; once they're there, the **Configuration** tab (below) can generate
PyOPIA's own default `config.toml` for you rather than needing PyOPIA's command-line
tools.

Some things to check if your own folder doesn't open or work as expected:

- The config file has to be called `config.toml` and contain a `steps.output`
  section with an `output_datafile`. If the folder can't be used, the **Project**
  tab says why, under the folder field, and the other tabs stay greyed out.
- The file must be saved as plain UTF-8, without a byte-order mark - some Windows
  editors add one, and PyOPIA itself can't read such a file either.
- Docker only sees the project folder, so `general.raw_files` (and any other path in
  the config) has to point at files *inside* it, as a path relative to the folder -
  not an absolute path, and not one starting with `..`. Copy or link your images
  into the project folder if they live elsewhere.
- `pixel_size` has to be filled in on the **Configuration** tab before a config can
  be saved or previewed.

## Browsing raw data

The **Raw data explorer** tab shows a paginated grid of thumbnails for whatever raw
images the project's `config.toml` currently points at (its `general.raw_files`
setting) - a quick way to check the right data is there before processing it. Each
image's filename is shown underneath its thumbnail.

Raw instrument files aren't directly viewable image formats (SilCam's `.silc` and
holo's `.pgm` are raw sensor data, not standard images), so pyopia-gui converts them
to previewable thumbnails the same way PyOPIA's own tools would - the first time you
view a page of images this takes a few seconds, but each thumbnail is cached
afterwards, so revisiting the same page is instant. The tab opens with the thumbnails
already shown if the first page has been converted before; otherwise it shows how many
raw files there are and waits for you to click **Load thumbnails**, so opening it on a
large dataset doesn't start a long conversion you didn't ask for.

You can also narrow a project down to a chosen subset of its raw images: tick
individual thumbnails (or **Select all on this page**, handy for a quick test run
against just a few images) and click **Use selected as raw_files** to point the
project at just those. To limit a run to the start of a large dataset instead, type a
number in **Number of images** and click **Use only the first N as raw_files** - no
thumbnails or ticking needed. A banner appears while a subset is active, with a
**Clear subset** button to revert to the original pattern.

## Editing a project's configuration

The **Configuration** tab shows a project's `config.toml`, grouped into **General**
settings and one section per processing step:

- **General** - `raw_files` (which images to process), `pixel_size`, and logging
  settings. **`pixel_size` needs checking, not just trusting** - it depends on your
  specific instrument and lens setup (holo setups especially have many sub-variants
  with different values), and pyopia-gui has no way to verify it's correct for your
  actual hardware.
- **Processing steps** - one collapsible section per pipeline step (e.g.
  `segmentation`, `statextract`), each showing its actual parameters with the same
  descriptions PyOPIA's own documentation gives them - read directly from the exact
  PyOPIA version this project uses, so they're always accurate for it. If a step's
  parameters can't be read this way for some reason, its raw values are still shown
  and editable, just without descriptions. Each PyOPIA step also has a
  **Documentation** link to its page in PyOPIA's online documentation, which
  describes the latest release - if the project uses an older version, a note above
  the steps says so. Each step has an **Enable this step**
  switch above it - switching a step off keeps its settings (nothing is deleted,
  just moved aside) but leaves it out of both processing and Preview until it's
  switched back on; a disabled step shows dimmed with "(disabled)" in its caption.
  Switching a step back on and saving requires every one of its required fields to
  actually have a value - if one's still blank, **Save changes** is blocked with a
  clear message instead of producing a config that fails partway through a run.
  The `correctbackground` step also has a **class** menu, to swap how the background
  is built for another method the project's PyOPIA version offers (for example the
  centred background in the pyopia-nst build). Choosing one replaces that step's
  parameters with the new method's own defaults, and fills in nothing you haven't
  typed - a parameter with no default, such as `load_function`, has to be entered
  before you can save.

Click **Save changes** to write your edits back to `config.toml`. **Generate default
config…** overwrites it entirely with PyOPIA's own bare defaults for a chosen
instrument type (silcam, holo, or uvp) - useful for starting a new project's config
from scratch, or resetting a broken one - after a confirmation dialog, since it
discards any customisation already there. It also asks whether to **enable particle
classification** - leave it unchecked if you don't have a classifier model file
handy, and the generated config keeps the classifier step present-but-disabled
(switch it on later from the Configuration tab once you have a model path) rather
than generating a config that fails the moment you try to use it.

If a project hasn't been processed yet, it has no PyOPIA version, and the parameters
shown depend on which version it will use - so the first time you open the
**Configuration** tab for such a project, you're asked to choose one (the same choice
**Run processing** would ask for, remembered until you close the page).
The top of the tab always says which PyOPIA version the project uses and, once it has
results, how to switch: move or delete the existing processed output first (see
[Choosing (and switching) a PyOPIA version](#choosing-and-switching-a-pyopia-version)).

## Previewing parameter effects on one image

Changing a processing parameter and re-running the full pipeline over every raw
image just to see whether it helped is slow. The **Preview** tab runs the pipeline
against **one** sample image instead, using the Configuration tab's *current*
values - including edits you haven't clicked **Save changes** on yet - so you can
tweak a parameter and re-preview in a few seconds without saving or running a full
batch job.

To use it: pick a sample image from the **Raw data explorer** tab (click
**Preview →** on any thumbnail), which switches you to the Preview tab with that
image selected. Click **Run preview** to see the segmented particles outlined on
the image, along with particle count and d50 for that one image - the status line
shows real progress as it runs (which pipeline step it's on, and for holo, how many
depth slices have rendered), since a preview can take anywhere from a few seconds
to around a minute. Adjust a parameter on the **Configuration** tab, switch back,
and click **Run preview** again - no need to save first, or pick the image again.

**For holo projects**, a depth slider also appears - drag it to see the raw
reconstruction at any depth in the sample volume, redrawn instantly with no extra
waiting, since every depth was already reconstructed as part of that one preview
run. This shows the raw reconstruction only, with no particle outlines - those are
on the separate "Detected particles" image above it. A project with a very fine
depth step (`stepZ`) will make that one preview run slower, since every depth is
reconstructed and rendered up front, with no limit on how many.

If your project's config includes a background-correction step, Preview runs it
for real - background correction needs several images to build up an estimate,
so Preview quietly gathers that many real raw images from elsewhere in your
project (preferring the ones just before your chosen sample, or nearby ones if
there aren't enough) to seed it, then runs your actual sample against the result.
Only if your project doesn't have enough other raw images to draw on at all does
Preview fall back to skipping background correction entirely for that run, shown
as a caveat under the result when it happens - treat that particular preview as a
rougher sanity check, not a stand-in for reviewing real results on the
**Results** tab after a full run.

## Reviewing results

The **Results** tab shows whatever's currently on disk for a processed project -
opening pyopia-gui on an already-processed project jumps here automatically.

**Generate montage** builds an image of the detected particles (not built
automatically, since it's a separate step) - click it to see it at its full size;
**Save montage as…** copies it to a location of your choice. **Export size distribution as CSV…** saves the
diameter/particle-count bins behind the chart further down. **Export to
EcoTaxa…** bundles particle images and stats into a zip ready to import into
[EcoTaxa](https://ecotaxa.obs-vlfr.fr/). Both the montage and the EcoTaxa export
land in the project folder first (Docker can only write inside its own mounted
folder), then offer their own **Save as…** to copy elsewhere.

PyOPIA's EcoTaxa export doesn't yet work on results processed without a classifier
(such as the holo example) - pyopia-gui says so if you try it. That's a PyOPIA limitation
([pyopia#443](https://github.com/SINTEF/pyopia/issues/443)): EcoTaxa itself doesn't need
a classifier, since you classify the images there.

Both montages have the same options beside their buttons, remembered with the montage
when you reopen the project: **Canvas size** (the width and height of the image in
pixels - a larger one fits more, or bigger, particles) and **Enhance contrast** (raises
each particle's contrast, which helps with the pale particles of focused holograms). The
first montage also has **Particles**, about how many particles to spread over the canvas.

**Generate scaled montage** builds a different kind of montage, where the packed
area reflects how much data there is rather than always filling the same canvas -
useful for comparing datasets or subsets of different sizes. **Relative scale**
(0-1) is the fraction of the canvas the particles are packed into; set it
proportional to relative sample size when comparing several montages side by side,
so how full each looks is a fair comparison. It tries every particle, largest first. If
some don't fit, a warning under the montage says how many are missing - a larger
Relative scale or Canvas size gives them more room. It needs PyOPIA 2.18.0 or newer.
Both montages follow the aux-data filter above them when one is set.

Further down: particle count, d50 (median particle size), and a size-distribution
chart. PyOPIA computes these in its own container, so they appear a second or two
after the tab opens, and need a project processed with PyOPIA 2.18.0 or newer.

The particle count only covers images that were actually analysed. When a project
averages the background over the preceding images (the holo and SilCam examples do),
the first few images of a run only build that background and contribute no particles -
so on a small dataset the count can come from noticeably fewer images than the folder
holds. The line under the count says how many images were used only that way.

**Filtering by aux data**: if the project's config sets
`steps.output.auxillary_data_file` (e.g. depth or temperature, interpolated onto
each image's timestamp during processing), a **Filter by** control appears above
the montage - pick a variable, set a min/max range, and click **Apply filter** to
restrict the montage, EcoTaxa export, and summary stats/chart to particles within
that range. A banner shows while a filter's active, with a **Clear filter** button
to revert. A filtered montage/EcoTaxa export is saved under its own `-filtered`
filename, so it doesn't overwrite the full-dataset one. When you save a filtered montage,
EcoTaxa export or size-distribution CSV elsewhere, the suggested filename says what it
was filtered by (e.g. `montage-depth_5_to_10.png`).

## Choosing (and switching) a PyOPIA version

The first time a project is processed - whether created via **1. Create example
project** or pointed at your own not-yet-processed data - pyopia-gui asks which PyOPIA
version to use. From then on, that same project always reuses exactly that version,
even after newer ones are published, so reprocessing or resuming a dataset later never
silently switches versions partway through and produces inconsistent results.

To deliberately switch a project to a different version, move or delete its existing
results (the `...-STATS.nc` file named in `config.toml`'s `output_datafile`) before
clicking **Run processing** again - with no existing results to stay consistent
with, pyopia-gui asks you to choose a version again.

### The pyopia-nst build

Besides PyOPIA's own releases, the version list starts with an extra entry, marked
**(pyopia-nst build)**, which is the default: a build of PyOPIA from Nimmo Smith Technologies with changes of
its own (for example to how holograms are focused, plus a centred background step). Its
results can differ from the upstream releases - particle sizes and counts from holograms
especially - so don't compare them directly with a project processed with an upstream
version. pyopia-gui records which one a project used the same way as any other version
(the Results tab says "pyopia-nst build"), and keeps using it for that project. The
build is a fixed release chosen by each pyopia-gui release, and it isn't offered while
the list of upstream versions can't be reached.

## If something goes wrong

- **A message about the PyOPIA image** - pyopia-gui explains what it thinks went
  wrong (e.g. the image couldn't be downloaded), both as a pop-up message and directly
  in the log panel where it happened.
- **"This folder already exists"** - shown if you click **Create example project**
  pointing at a folder that's already there. Either pick a different, new folder, or
  if that folder already has a project in it, just click **Run processing**
  instead.
- For anything else, the log panel shows PyOPIA's own detailed output, which usually
  explains what happened.
