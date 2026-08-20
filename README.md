# iostattop

A `top`-style curses monitor for Linux block-device I/O — the numbers `iostat -x`
prints, but live, sorted, and filtered to just the disks, partitions, or LVM
volumes you care about.

```
iostattop   read:  1.09 GB/s   write:  1.09 GB/s   IOPS:  42.8k
5 shown  filter disk,part,lvm  summary  idle hidden (10)  sort TOTAL/s desc  every 1s   15:22:04
DEVICE                       TYPE    IOPS  TOTAL/s   await aqu-sz
nvme0n1                      disk   42.8k    2.18G    0.02   0.68
nvme0n1p3                    part   42.8k    2.18G    0.02   0.68
OSVG-home                    lvm    42.8k    2.18G    0.01   0.61
OSVG-root                    lvm     23.0    91.9K    0.13   0.00
q quit  <-/-> sort  R reverse  p pause  v view  i idle  +- rate  h help
```

Press `v` for the detailed view, which adds the read/write breakdown beside each
total:

```
DEVICE         IOPS     r/s     w/s  TOTAL/s   READ/s  WRITE/s   await r_await w_await
nvme0n1       43.5k   6.15k   37.3k    2.21G    1.11G    1.10G    0.02    0.04    0.01
nvme0n1p3     43.5k   6.15k   37.3k    2.21G    1.11G    1.10G    0.02    0.04    0.01
```

## Running it

A single self-contained file, `iostattop.py`. Pure standard library — no
dependencies, no `sysstat` needed. Run it directly:

```sh
./iostattop.py                  # from this directory
python3 iostattop.py            # or without the executable bit
```

Or install it as a command:

```sh
pip install --user .            # then just: iostattop
```

## Columns

| Column              | Meaning                                                        |
| ------------------- | -------------------------------------------------------------- |
| `DEVICE`            | Display name. LVM volumes show as `VG-LV`, not `dm-N`.          |
| `TYPE`              | `disk`, `part`, `lvm`, `dm`, `md`, `loop`, `zram`, `rom`        |
| `IOPS`              | Combined operations per second — the sum of `r/s` and `w/s`     |
| `r/s`, `w/s`        | Read and write IOPS (completed requests per second)             |
| `TOTAL/s`           | Combined throughput — the sum of `READ/s` and `WRITE/s`         |
| `READ/s`, `WRITE/s` | Read and write throughput, auto-scaled to K/M/G                 |
| `await`             | Combined latency — the request-weighted mean of the two below   |
| `r_await`, `w_await`| Mean time in ms a request took, queueing plus service           |
| `aqu-sz`            | Average queue depth over the interval                           |

These are computed exactly as `iostat -x` computes them, and have been verified
to agree with it device-for-device over the same sampling window.

`await` is the one total that is **not** a sum. `r_await` and `w_await` are
already per-request means, so adding them would be meaningless — 900 reads at
1 ms and 100 writes at 11 ms average 2 ms, not 12 ms. It is computed as
`(Δms_read + Δms_write) / (Δreads + Δwrites)`, matching the plain `await`
column older versions of `iostat` printed.

The header line totals **physical disks only**, deliberately excluding
partitions and LVM — otherwise one 2 GB/s write would be counted three times as
it passes down through `OSVG-home`, `nvme0n1p3` and `nvme0n1`. So the header
will not equal the sum of the rows, and it does not change when you filter. Its values sit in fixed-width
fields, so the labels stay put rather than sliding as the numbers change
magnitude between refreshes.

Rates are 1024-based (`K` = 1024 bytes), matching what `iostat` labels `kB/s`.
Cells are colour-coded against thresholds you set in the config file; see
[Configuration](#configuration). Out of the box latency turns yellow past 20 ms
and red past 100 ms and queue depth does the same at 8 and 32, but nothing is
green until you configure thresholds yourself.

## Summary vs detailed

`v` toggles between the two views; `-o/--view {summary,detailed}` picks the one
you start in.

**Summary** (the default) shows the totals only —
`DEVICE TYPE IOPS TOTAL/s await aqu-sz`. It answers "which device is busy, and
is it hurting" in six columns, and holds a full row down to about 46 columns
wide. **Detailed** adds the read/write breakdown beside each total, for when
you need to know *which* direction is responsible; it wants 96 columns to show
everything and starts dropping columns below that.

If you are sorted on a column the summary view is about to remove, the sort
rolls up to the total that replaces it — `READ/s` or `WRITE/s` becomes `TOTAL/s`,
`r/s` or `w/s` becomes `IOPS`, either await becomes `await` — so you never end up
in the summary view with nothing highlighted.

## Pausing

`p` freezes the display when something interesting appears and you do not want
the next refresh to erase it. While frozen:

- **Sampling and `--csv` carry on as normal.** Pause stops the screen, not the
  sampler. If it stopped the sampler the kernel counters would keep
  accumulating, and the first interval after resuming would average across the
  whole pause — smearing away the very spike you stopped to look at. It also
  means a `--csv` log stays an even series while you inspect.
- **`space` steps one sample** and stays frozen, so you can walk forward an
  interval at a time. If nothing newer has arrived yet, the next sample to land
  is shown the moment it does.
- **Sorting, scrolling, `v` and `i` all still work** on the frozen frame — that
  is the point of stopping on it.
- **`p` again resumes**, showing current data rather than leaving the stale
  frame up until the next tick.

The status line carries a red `PAUSED` marker and the age of what is on screen,
because a frozen screen full of quiet devices otherwise looks exactly like a
quiet machine:

```
 PAUSED 5s   4 shown  filter disk,part,lvm  summary  idle hidden (11)  sort TOTAL/s desc
```

### Pausing during a bounded run

`-n`/`--duration` keep counting while paused — they bound sampling, not viewing.
But **reaching the limit while paused does not exit.** Being ejected mid-thought
is exactly what pausing is meant to prevent, so the frozen frame is held open
and the run is marked complete:

```
 PAUSED 6s - COMPLETE   4 shown  filter disk,part,lvm  summary  ...
run complete  p or q to exit  <-/-> sort  v view  i idle
```

Sampling and logging stop at the limit either way, so `--duration 10m` means
exactly ten minutes of CSV however long you then spend looking at the last
frame. Sorting, `v` and `i` still work on the held frame; `p` or `q` ends it,
since there is nothing live left to resume to.

An unpaused run still exits on its own the moment the limit is reached.

## Sorting

`←`/`→` move the sort column the way `top` does, and the column being sorted on
is highlighted in the header so you can always see which one it is.

Every sort target is a real, visible column, and exactly one header is
highlighted at any time — so every arrow press visibly moves the highlight by
one. Arrows walk the columns in the order they appear on screen and only stop on
columns that are actually visible: at narrow widths, where low-priority columns
have been dropped, they are skipped rather than being invisibly selectable.

Each column carries its own natural direction: rates sort busiest-first, names
and types A–Z. `R` flips the current one.

To start on a particular column, `-s/--sort` takes any of `name, type, iops, r,
w, total, rb, wb, await, rawait, wawait, aqu` (default `total`, the `TOTAL/s`
column), and `-r/--reverse` flips the direction:

```sh
iostattop -s iops            # busiest by operation count, not bytes
iostattop -s rb              # start sorted by READ/s, busiest first
iostattop -s wawait          # start sorted by write latency
iostattop -s name -r         # device name, Z-A
```

## Configuration

Optional, read from `$XDG_CONFIG_HOME/iostattop.cfg` or `~/.config/iostattop.cfg`.
`iostattop.cfg.example` in this directory is a documented starting point. Point
somewhere else with `--config PATH`, or skip it with `--no-config`.

```ini
[options]                    # startup defaults; command line still wins
interval = 2
view     = detailed
type     = disk,lvm

[thresholds]                 # GLOBAL - every device
latency.warn    = 20
latency.crit    = 100
iops.warn       = 5000
iops.crit       = 20000
throughput.warn = 100M
throughput.crit = 1G

[thresholds.type.disk]       # BY TYPE - every physical disk
latency.warn = 10

[thresholds.glob.OSVG-*]     # BY GLOB - name or kernel name
latency.warn = 5
latency.crit = 25
```

**Startup defaults.** Every key under `[options]` matches a command-line option.
Precedence is command line, then the file, then the built-in default.

**Colour thresholds.** Below warning is green, at or above warning is yellow, at
or above critical is red. Green means "measured against a limit *you* set, and
under it" — so a metric only goes green if your config file gives it thresholds.
Columns you say nothing about keep their default colour.

Four families, each covering a total and the split columns beside it:

| Family       | Columns                       | Units                      |
| ------------ | ----------------------------- | -------------------------- |
| `latency`    | `await`, `r_await`, `w_await` | ms — `20`, `20ms`, `1.5s`  |
| `throughput` | `TOTAL/s`, `READ/s`, `WRITE/s`| bytes/s, 1024-based — `100M`, `1G` |
| `iops`       | `IOPS`, `r/s`, `w/s`          | ops/s — `5000`, `20k`      |
| `queue`      | `aqu-sz`                      | plain number               |

`latency` and `queue` keep the bounds they were hardcoded to before this was
configurable (20/100 ms and 8/32). Those built-ins still raise a *warning*, but
they never paint anything green — with no config file at all the display looks
exactly as it did before thresholds existed. `throughput` and `iops` have no
defaults and stay uncoloured entirely until you say what "busy" means for your
hardware.

Note that `type` scopes are coarse: `disk` covers solid-state and mechanical
drives alike, so on a mixed machine a limit tight enough for an NVMe fires
constantly on a SATA drive. Scope by glob where the hardware differs.

**Scopes merge per key**, broadest to narrowest — global, then type, then each
matching glob in file order. A glob rule that sets only a warning still inherits
its critical from the global section. `off` clears an inherited threshold:

```ini
[thresholds.glob.samba-*]    # a share on a mechanical drive; slow is normal
latency.warn = off
latency.crit = 500
```

## CSV output

`--csv PATH` appends every sample to a file while the display carries on as
normal. `--no-tui` drops the display for cron and systemd; it is implied when
stdout is not a terminal.

```sh
iostattop --csv io.csv                 # watch and record at the same time
iostattop --csv io.csv --no-tui -i 5   # headless, every 5 seconds
iostattop --csv-help                   # the column reference, with units
```

### Bounding a run

By default it runs until interrupted. `-n/--samples N` stops after N samples;
`--duration TIME` stops after a wall-clock span (`30s`, `10m`, `2h`, `1d`, or a
bare number of seconds). They are mutually exclusive — giving both is an error,
since the two disagree the moment an interval slips. Both work in the display as
well as headless.

```sh
iostattop -n 30                              # watch 30 refreshes, then exit
iostattop --csv io.csv --no-tui -n 60        # exactly 60 samples
iostattop --csv io.csv --no-tui --duration 10m
```

A sample due exactly on the deadline is still taken, so `--duration 4s` at the
default 1s interval gives four samples, and `--duration 3s -i 2` gives one.
Sampling is scheduled against the start of the run rather than the previous
sample, so a long capture keeps its cadence instead of drifting later by however
long each collection took.

### Streaming to stdout

`--csv -` writes the stream to stdout instead of a file, for pipelines. It
implies `--no-tui`, since a display and a CSV stream cannot share the same
output. Progress messages go to stderr so they never contaminate the stream, and
a consumer closing the pipe early exits quietly:

```sh
iostattop --csv - -n 5 | column -t -s,
iostattop --csv - --duration 1m | your-ingest
```

### Layout

Each interval writes one `system` row of whole-machine totals followed by one
`device` row per matching device:

```
timestamp,scope,device,type,interval_sec,iops,reads_per_sec,writes_per_sec,total_bytes_per_sec,...
2026-08-20T06:34:41-05:00,system,,,1,35877.427,0,35877.427,2195152658.883,...
2026-08-20T06:34:41-05:00,device,nvme0n1,disk,1,35877.427,0,35877.427,2195152658.883,...
2026-08-20T06:34:41-05:00,device,OSVG-root,lvm,1,0,0,0,0,...
```

**Values are raw and unscaled** — bytes per second, operations per second,
milliseconds — never `2.07G` or `KB/s`. `--csv-help` prints every column with
its units. `interval_sec` is the measured window the rates were averaged over,
so a sample is self-describing even if the cadence slips.

**Quoting is RFC 4180**, via the standard library's `csv` module: fields are
quoted only when they contain a comma, a double quote or a line break, and an
embedded double quote is escaped by doubling it. Lines end with `\n` rather than
the RFC's `\r\n`, since this is a Linux-only tool and `^M` in `less` helps
nobody. Anything can read it, including `csv.DictReader` with no arguments.

Some deliberate choices about what lands in the file:

- **Every device matching the filter is logged**, whether idle or not, so the
  series has no gaps. Hiding idle devices is a display setting.
- **The file does not follow the display.** All columns are written regardless
  of summary or detailed view, and pressing `i`, `v` or an arrow key changes
  what you see without adding a row or disturbing the cadence.
- **`--csv` appends**, writing the header only into a new or empty file, so
  restarts and repeated cron runs accumulate one continuous series.
- Latency and queue depth are blank on `system` rows: they are per-device
  properties and cannot be meaningfully summed across disks.
- The file is flushed every sample, so `tail -f` works and a kill loses at most
  the interval in progress.

## Limiting what you see

Filters are set at launch. `--type` picks device classes, and the two glob
options narrow it further. Globs match both the display name and the kernel
name, so `-I 'OSVG-*'` and `-I 'dm-0'` both work.

```sh
iostattop -t lvm                     # only LVM logical volumes
iostattop -t disk                    # only physical disks
iostattop -t part -I 'nvme0n1p*'     # only that disk's partitions
iostattop -I 'OSVG-*'                # only volumes in the OSVG volume group
iostattop -t all -e 'loop*,sr*,zram*'
iostattop -t lvm --list              # check what a filter matches, then exit
```

Devices with no I/O in the last interval are hidden by default. `-a` shows them
from the start; `i` toggles it while running.

Everything else:

```
-i, --interval SECONDS   refresh interval (default 1.0)
-s, --sort COLUMN        name, type, iops, r, w, total, rb, wb, await, rawait,
                         wawait, aqu (default: total)
-o, --view MODE          summary (default) or detailed
-r, --reverse            flip the sort direction
-a, --show-idle          include devices with no I/O
    --no-color           disable colour
-l, --list               print matching devices and exit
-n, --samples N          take N samples then exit
    --duration TIME      run this long then exit (30s, 10m, 2h); excludes -n
    --csv PATH           also append every sample to PATH as CSV ('-' = stdout)
    --no-tui             log without the display (implied when not a tty)
    --csv-help           describe the CSV columns and units, then exit
    --config PATH        use PATH instead of ~/.config/iostattop.cfg
    --no-config          ignore the config file entirely
```

## Keys

| Key                | Action                                            |
| ------------------ | ------------------------------------------------- |
| `q`                | Quit                                              |
| `↑`/`↓`, `j`/`k`   | Scroll one line                                   |
| `PgUp`/`PgDn`      | Scroll one page                                   |
| `Home`/`End`       | Jump to first/last device                         |
| `←`/`→`, `,`/`.`   | Move the sort column (highlighted in the header)  |
| `R`                | Reverse sort order                                |
| `p`                | Freeze the display (sampling and --csv carry on)  |
|                    | Once a bounded run is complete, `p` or `q` exits  |
| `v`                | Toggle detailed (read/write split) / summary      |
| `i`                | Show/hide idle devices                            |
| `+`/`-`            | Double/halve the refresh interval                 |
| `space`            | Refresh now; while frozen, step one sample        |
| `Ctrl-L`           | Force a full redraw                               |
| `h`, `?`           | Help overlay                                      |

`Esc` is deliberately *not* a quit key: ncurses hands the app the raw bytes of
any escape sequence it cannot map, so binding `Esc` would turn an unrecognised
function key into an accidental exit.

## Resizing

The table re-lays itself out on every redraw and on `SIGWINCH`. As the terminal
narrows, columns drop in priority order, and the totals outrank the split
columns they summarise — so a cramped terminal loses the breakdown but keeps the
summary. Read/write pairs always leave together, so you never see `WRITE/s`
without `READ/s` beside it. The device name column is pinned on the left.

| Width | Columns shown                                                         |
| ----- | --------------------------------------------------------------------- |
| 96+   | everything                                                            |
| 88    | drops `TYPE` and `aqu-sz`                                             |
| 80    | also drops `r_await`/`w_await`                                        |
| 70    | `DEVICE IOPS r/s w/s TOTAL/s READ/s WRITE/s await`                    |
| 60    | `DEVICE IOPS TOTAL/s READ/s WRITE/s await`                            |
| 40–50 | `DEVICE IOPS TOTAL/s await`                                           |
| 30    | `DEVICE IOPS TOTAL/s`                                                 |
| 18–24 | `DEVICE TOTAL/s`                                                      |

## Untrusted input

Device names are not labels we control. They come from sysfs, set by whoever
created the mapping. LVM restricts its own names to `[a-zA-Z0-9+_.-]`, but
device-mapper in general and multipath aliases do not, so a name can carry
escape sequences, newlines or tabs.

Names are therefore sanitised once at classification, before anything else sees
them: non-printable characters become `?` and the length is capped at 64. That
matters most for `--list`, which is plain `print()` — an unsanitised name could
clear the terminal, rewrite its title, or embed a newline and forge an extra row
in the output. curses renders control characters in caret notation, so the
interactive display was never open to escape injection, but `\n` and `\t` still
moved the cursor and broke the layout.

Names that could not be a real kernel disk name are never interpolated into a
sysfs path, so a device called `../../etc/passwd` cannot walk the reader out of
`/sys/class/block`.

The program only ever reads — `/proc/diskstats`, `/sys/class/block`, and the
config file. It never writes, executes, or opens a socket, needs no privileges
beyond reading those paths, and the config format is `configparser` with
interpolation disabled, so a config file cannot smuggle in code or shell
expansion.

## Where the data comes from

`/proc/diskstats` is read directly and the deltas between successive snapshots
become the rates, so there is no dependency on `sysstat` and no output-format
parsing to break. Device classification comes from `/sys/class/block`: a
`dm/uuid` starting with `LVM-` means an LVM volume, a `partition` file means a
partition, and so on. The kernel normalises `/proc/diskstats` sectors to 512
bytes regardless of the device's real block size.

Counters that run backwards (a device destroyed and recreated under the same
name) are reported as idle for one interval rather than as negative rates, and
a device that appears mid-interval is skipped until it has a full window.

## Tests

```sh
python3 -m unittest discover -s tests
```

The source is one module, formatted to PEP 8 (verified with `pycodestyle`,
zero violations) with a docstring on every class and function.

131 tests covering the rate math against `iostat`'s definitions, formatter
column-width bounds, the adaptive layout at every width from 5 to 220, filter
glob semantics, sort-column navigation, and config parsing — including the
invariant that every sort key highlights exactly one visible header, that every
arrow press moves it, and that threshold scopes merge per key — plus a couple of
sanity checks against the real `/proc/diskstats` on the host, plus a set that
feeds hostile device names (escape sequences, newlines, path traversal) through
the display and --list paths.

## License

Copyright (C) 2026  Scott L. Fields

iostattop is free software: you can redistribute it and/or modify it under the
terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE. See the GNU General Public License for more details.

The full licence text is in [COPYING](COPYING); see also
<https://www.gnu.org/licenses/>.
