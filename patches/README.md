# patches

Local patches for the installs acbuild builds.

**The panel applies these.** Each install's card has a *Patches* row: *choose* lists what is in
`catalog.json` (plus any loose `.patch` file here) with a switch per patch, and the *Apply
patches* build step puts the selected ones in and takes deselected ones out. The scripts below
do the same by hand and are kept for use outside the panel.

## catalog.json

One entry per patch: `file` (relative to this folder), `title`, `description`, and where it goes:
nothing for a core diff, `module` for a diff in `modules/<module>`, `module` + `to` to copy the
file whole to that path. `replaces` lists earlier revisions (see `legacy/`); `hidden` keeps a
file out of the panel. A `.patch` saved here without an entry is offered as a core diff.

Patches from GhostPratt/azerothcore-wotlk, generated against fork `master`
(commit 0781768d0, 2026-09-29). Combined branch: `azcoregp`.

| File | Source branch | Files touched |
|---|---|---|
| `castitemcombatspell-item-uaf.patch` | `fix/castitemcombatspell-item-uaf` | Player.cpp |
| `spell-weaponitem-uaf.patch` | `fix/spell-weaponitem-uaf` | Player.h, PlayerUpdates.cpp, Unit.cpp, Spell.cpp, Spell.h |
| `azcoregp-uaf-fixes.patch` | both (`azcoregp`) | union of the above |
| `legacy/castitemcombatspell-item-uaf.v1.patch` | first commit only | Player.cpp (older acbuild copy) |

## Apply

```sh
./apply-uaf-fixes.sh /path/to/repo            # apply both, skip what is already there
./apply-uaf-fixes.sh --dry-run /path/to/repo  # report only
```

Or by hand, from the repo root:

```sh
git apply --3way /opt/acbuild/patches/azcoregp-uaf-fixes.patch
```

## Regenerate

From the azerothcore-wotlk checkout with the `fork` remote:

```sh
git diff fork/master...fork/fix/castitemcombatspell-item-uaf > castitemcombatspell-item-uaf.patch
git diff fork/master...fix/spell-weaponitem-uaf              > spell-weaponitem-uaf.patch
git diff fork/master..azcoregp                               > azcoregp-uaf-fixes.patch
```

## mod-weather overcast skies (`weather-overcast/`)

Not a git patch: two generated files that belong together (same Light row IDs, 2539-2560).

| File | What it is |
|---|---|
| `weather-overcast/patch-Y.MPQ` | client patch players put in `WoW/Data/` |
| `weather-overcast/mod_weather_overcast.sql` | the module's row list for that patch (the repo's copy is for another client) |
| `weather-overcast/SHA256SUMS` | hashes of both, for the download page |

Built 2026-11-20 from a stock 3.3.5a enUS client with the module's `tools/build_overcast.py`
(StormLib at `~/tools/stormlib/lib/libstorm.so`). Named `patch-Y`, not `patch-Z`, because
ChromieCraft's client ships its own `patch-Z.mpq`; neither that nor their HD patches
(Patch-F/G/H/S/T/X) contain lighting tables, so this patch needs no rebuild for them.

```sh
./apply-weather-overcast.sh --dry-run /path/to/azerothcore-wotlk   # or the module folder itself
./apply-weather-overcast.sh /path/to/azerothcore-wotlk
```

It copies the SQL over the module's `data/sql/db-world/mod_weather_overcast.sql` (the panel's
Apply patches step does the same when the patch is selected for the install). The updater
hashes module SQL files and re-applies a changed one at the next worldserver start, so a restart
loads the rows. Then set `Weather.Overcast = 1`.

**When applying by hand, re-run after every pull of the module** (the panel does this itself). A pull (or acbuild's "discard local changes") that
restores the author's file makes the updater re-apply their rows, and overcast silently stops.
The replaced file is a modified tracked file, so a pull that changes it upstream stops with a
conflict instead of fast-forwarding.

**Rebuild both files** (never just one) when a client patch players use gains a lighting table
(`Light`, `LightParams`, `LightIntBand`, `LightFloatBand`), or the module's builder changes:

```sh
STORMLIB=~/tools/stormlib/lib/libstorm.so python3 <module>/tools/build_overcast.py \
  --client /opt/wowclient [--patch other-patch.MPQ ...] \
  --out weather-overcast/patch-Y.MPQ --sql weather-overcast/mod_weather_overcast.sql
(cd weather-overcast && sha256sum mod_weather_overcast.sql patch-Y.MPQ > SHA256SUMS)
```

Publishing: the download page (`portal/content/download.txt`) links to
`portal/static/patches/patch-Y.MPQ`, which is a *copy* (the static server refuses symlinks out of
its folder, and `*.MPQ` is gitignored there). After a rebuild, copy the new file over it and
update the size and SHA-256 written on the page.
