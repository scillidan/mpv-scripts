# mpv-scripts

Declarative sources + config groups, with an atomic rebuild.

Three layers, deliberately decoupled:

| Path | Role |
|---|---|
| `manifest.toml` | Full source definitions for `sources/` and `downloads/` |
| `configs/mpv.toml` | Global layer: names pkgs, ordered `[[conf]]` rules |
| `configs/mpv-<group>.toml` | Group patch: extra pkgs, removals, conf rules |
| `include/ input/ script-opts/ scripts/` | Local config fragments and overrides |
| `sources/` | `git clone --depth=1` destinations |
| `downloads/` | Release zips / single files, plus unpacked dirs |
| `mpvctl.py` | Validate, check, fetch, clean, rebuild |
| `.justfile` | Recipes |
| `mpvc.sh` / `mpvc.cmd` | Launchers (Linux / Windows) |

Configs only **name** manifests. Adding `configs/mpv-anime.toml` creates a
new group without touching `manifest.toml`, and vice versa.

## Quick start

```sh
cp .env.example .env      # optional; set USERHOME / MPV_DATA_ROOT
just check                # read-only preflight
just sync                 # update sources, clean, rebuild all groups
mpvc.sh video some.mkv    # or mpvc.cmd video some.mkv
```

Needs Python >= 3.11 (`tomllib`), `git`, `just`. No PyYAML, no external Python
deps. TOML was chosen over YAML for exactly this reason.

## Recipes

| Recipe | Action |
|---|---|
| `just sync` | check-config -> check-update -> fetch -> clean -> mklink |
| `just check` | read-only: config dry-run + source status (`--offline` skips network) |
| `just check-config` | validate configs/manifest, dry-run mklink, report only |
| `just check-update` | report git behind/dirty and changed downloads |
| `just clean` | remove `sources/`/`downloads/` entries no config names |
| `just fetch` | update sources and downloads only |
| `just mklink` | rebuild every group atomically, no network |
| `just status` | effective pkg/conf counts per group |

Flags pass through, e.g. `just sync --offline`, `just sync --no-clean`,
`just check --offline`, `just mklink --strict`.

## Why one `check`

`--check-update` and `--check-config` are merged into `just check`: both are
read-only and both answer "is anything stale or broken?", so one command is
friendlier. They are still available separately because they differ in cost:
`check-config` is instant and offline, `check-update` hits the network and can
fail behind a firewall. `just check` runs the cheap one first (aborts on
error), then the network one; `--offline` drops the latter. Keep
`check-config` in CI and `check` for daily use.

## sync pipeline

1. `check-config`: names, dests, `${VAR}`, conf parts, dry-run link plan,
   dst collisions, missing sources. Aborts on error.
2. `check-update`: reports status only, never blocks.
3. `fetch`: git `fetch --depth=1` + `reset --hard FETCH_HEAD` for clean repos
   (dirty repos are skipped, `rev` pins checkout detached); conditional HTTP
   for downloads; release zips unpacked into a staging dir then swapped in.
4. `clean`: removes unreferenced dirs/assets. `mpv-config@zenwarr` is
   intentionally unreferenced and gets cleaned as a demo.
5. `mklink`: rebuild each group in a staging dir under `MPV_DATA_ROOT`, then
   one `os.replace` per group, with rollback on failure.

`mklink` rebuilds `scripts/ script-modules/ script-opts/ shaders/` and the
generated `mpv.conf` / `input.conf` from scratch. User data (`watch-later`,
`screenshots`, `chapters`, `fonts`, `logs`, `_screenshot`, `cache`, `state`)
is moved into the staging dir before the swap, so nothing is lost. On Windows
`cmd /c mklink` and `cmd /c rmdir /S /Q` are used; MSYS `rm -rf` would recurse
into junctions and delete link targets.

`mklink` also links mpv's default config dir to the video group (symlink on
Linux, junction on Windows). An existing real directory is left alone.

## Config format

`[[conf]]` rules carry an explicit `order`. Lower wins; global ties precede
group ties. Effective order:

```
10  global  write mpv.conf / input.conf
20  group   include/<group>.conf, input/manga.conf
30  global  hdr-toys.conf, override, retro-shaders/all.conf
40  manga   op=default -> printf '[default]\n'
50  manga   mpv-image-config/mpv.conf + input.conf
90  manga   manga-override.conf
```

`op = write | append | default`. `parts` use `repo:` `sources:` `downloads:`
`configs:` prefixes. Order matters because `manga.conf` ends in `[silent]` and
mpv.conf duplicate keys are last-wins.

`files[].groups` narrows a file to specific groups (e.g. `save-playlist.lua`
is music-only). `files[].from = "repo"` pulls a local override instead of the
pkg dir. `remove_packages` in a group patch subtracts from the global list.

## Environment variables

Use `.env` (gitignored) for machine paths, `[vars]` in `manifest.toml` for
defaults, real environment for overrides. This is the common split: don't
commit machine paths or tokens into the config files. `${VAR}` expands in
`[vars]`, conf parts and `MPV_DATA_ROOT`. `USERHOME` falls back to `$HOME` /
`%USERPROFILE%`; `MPV_DATA_ROOT` defaults to `<USERHOME>/Usr/Data` on Linux
and `<USERHOME>/Local/Data` on Windows. `SCOOP` locates the Windows
`portable_config` junction.

## Launchers

`mpvc.sh` (POSIX sh, Linux) and `mpvc.cmd` (batch, Windows) take a group name
and forward the rest to `mpv --idle --config-dir=... --force-window
--keep-open=yes`. Both validate that `mpvc_<group>` exists, so a typo gives a
clear error. `%*` ignores `SHIFT` in cmd.exe, so `mpvc.cmd` rebuilds the
remaining args in a loop; `mpv.exe` is used because cmd's PATHEXT search is
immune to the bare-name match that breaks bash on the scoop layout.

## Caveats

- `sidebarsubtitles` needs a patch to `uosc/main.lua`. uosc comes from a zip,
  so a fresh unpack overwrites it. Keep the patch outside this repo.
- HDR Toys v2608 says external scripts are no longer needed; the helper is
  `enabled = false`.
- `hdr-toys` spans two sources: shaders from git, conf/helper from the zip.
- `Rename.lua` vs upstream `rename.lua`: case matters on Linux.
- `mpv-user-input` needs both `scripts/` and `script-modules/`; mpv <= 0.36
  uses branch `mpv-v0.36`.
- Min versions: imdb 0.33.1, autosubsync 0.33, manga-reader 0.34,
  chapter naming 0.38. thumbfast needs socat on Linux < 0.33.
- `mpv-nextfile` and similar keep settings in the `.lua` head; upstream
  updates overwrite them.
- External runtimes are not managed: ffsubsync/ffmpeg, guessit/cinemagoer,
  npm/webtorrent, Python3.
