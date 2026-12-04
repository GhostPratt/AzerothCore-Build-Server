#!/usr/bin/env bash
# Put our overcast SQL into a mod-weather checkout.
#
#   weather-overcast/mod_weather_overcast.sql -> <module>/data/sql/db-world/mod_weather_overcast.sql
#
# Usage: apply-weather-overcast.sh [--dry-run] <path-to-mod-weather>
#   <path> is the module folder itself (e.g. .../modules/wow-mod-weather) or an
#   AzerothCore checkout, in which case the module is looked up under modules/.
#
# The file is generated together with weather-overcast/patch-Y.MPQ (same Light row IDs), so it
# replaces the module's copy whole rather than being diffed into it. The worldserver's updater
# keeps a hash per module SQL file and re-applies a file whose hash changed, so the new rows go
# in at the next worldserver start. Run it again after every pull of the module: a pull that
# restores the author's file makes the updater re-apply their rows instead, and overcast stops.
#
# Idempotent: safe to re-run. Exit 0 when the file is in place (or would be, with --dry-run).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/weather-overcast/mod_weather_overcast.sql"
REL="data/sql/db-world/mod_weather_overcast.sql"
DRY=0
TARGET=""
for arg in "$@"; do
  case "$arg" in
    --dry-run|-n) DRY=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) TARGET="$arg" ;;
  esac
done
[ -n "$TARGET" ] || { echo "usage: $0 [--dry-run] <path-to-mod-weather>" >&2; exit 2; }
[ -f "$SRC" ] || { echo "error: $SRC is missing" >&2; exit 2; }

if [ -f "$TARGET/$REL" ]; then
  MOD="$TARGET"
else
  MOD=""
  for d in "$TARGET"/modules/*; do
    [ -f "$d/$REL" ] && [ -f "$d/src/ZoneWeather.cpp" ] && { MOD="$d"; break; }
  done
  [ -n "$MOD" ] || { echo "error: no mod-weather found at $TARGET or under $TARGET/modules" >&2; exit 2; }
fi
MOD="$(cd "$MOD" && pwd)"
DEST="$MOD/$REL"
echo "module: $MOD"
[ "$DRY" = 1 ] && echo "mode: dry-run (no files will change)"

if cmp -s "$SRC" "$DEST"; then
  echo "mod_weather_overcast.sql             skipped (already in place)"
  exit 0
fi

if [ "$DRY" = 1 ]; then
  echo "mod_weather_overcast.sql             would replace (rows differ)"
else
  cp "$SRC" "$DEST"
  echo "mod_weather_overcast.sql             replaced"
fi
echo "next: restart the worldserver (the updater re-applies the file), then set Weather.Overcast = 1"
echo "      in mod_weather.conf once players have weather-overcast/patch-Y.MPQ in WoW/Data/."
