# acbuild

acbuild is a self-hosted web panel for building and running
[AzerothCore](https://www.azerothcore.org/) (World of Warcraft 3.3.5a) servers
on Linux, plus an optional player-facing portal. It manages any number of
installations on one machine - a stock core, a
[playerbots](https://github.com/mod-playerbots/mod-playerbots) fork, a test copy
of either - each with its own source tree, modules and realm, all behind one
authserver.

It is pure Python standard library: no pip, no node, no build step.
`python3 app.py` is the whole install.

## What it does

**The panel** (`app.py`, port 8770) is for the person who runs the server:

- **Build** - pull, wipe the build dir, apply local patches, cmake, make and
  install, for whichever install you pick, with the output streamed live. The
  core and every module can be pinned to a branch, tag or commit.
- **Modules** - clone, discover, pin and remove modules per install, and see
  how far each is behind its remote.
- **Config** - edit `worldserver.conf`, `authserver.conf` and the module
  `.conf` files against their `.conf.dist`, and copy settings between installs.
- **Realms** - put several worldservers behind one authserver: create the
  databases and MySQL accounts, write the connection settings and register the
  realms.
- **Services** - start and stop the authserver and worldservers, watch their
  consoles, and keep the logs (and a gdb backtrace, if enabled) when one crashes.
- **Data and accounts** - download client data, create game accounts, copy a
  character between realms, export and import a realm's databases, set the MOTD.
- **Version sets** - record the exact commits one install runs and bring another
  install to the same ones.

**The player portal** (`portal/`, port 8771) is optional and is for players:
sign-up by email, game accounts and password changes, TOTP two-factor
authentication, an armory with 3D character models, and a donation page that
takes one-time PayPal payments. It is a separate process with its own database.

## Requirements

- Linux and Python 3.10 or newer
- `git`, and everything AzerothCore itself needs to compile (cmake, clang or
  gcc, make, the MySQL and Boost development packages - see the
  [AzerothCore requirements](https://www.azerothcore.org/wiki/requirements))
- a MySQL server on the same machine, with the `mysql` and `mysqldump` clients
- optional: `gdb`, for a backtrace when a worldserver crashes
- for the portal only: a reverse proxy that terminates TLS, an SMTP account
  for sign-up mail, and - for the armory's icons and 3D models -
  [Pillow](https://pypi.org/project/pillow/) and a 3.3.5a game client folder

## Quick start

```bash
git clone <this repository> && cd acbuild
cp instances.example.json instances.json
./run.sh                 # http://127.0.0.1:8770
```

`instances.example.json` describes three example installs with placeholder
paths, addresses and names. Either edit `instances.json` by hand before
starting, or open the panel and use **Config → Installations** to remove the
examples and add your own - *Clone from git* fetches a fresh AzerothCore tree,
*Use an existing tree* adopts one already on disk. From there the usual order
is: build, create the databases, apply the realm config, start the servers.
*Order of operations on a fresh setup* below walks through it.

`instances.json` and `secrets.json` (database passwords, written by the panel
with 0600 permissions) are both ignored by git, so your own setup stays local.

## Running the panel

```bash
./run.sh                 # http://127.0.0.1:8770
./run.sh --port 9000
```

There are no user accounts in the panel: whoever can reach the port can check
out arbitrary refs and start builds. Remote access, safest first:

```bash
ssh -L 8770:127.0.0.1:8770 <your-server>     # then open http://127.0.0.1:8770
./run.sh --host 0.0.0.0 --token "$(openssl rand -hex 16)"   # LAN, needs the token
```

The token, when set, is required as `?token=…` on first load (it is then stored
in a cookie). Bind off-localhost only behind a firewall.

To have it start at boot, install the bundled systemd unit. Edit `User`,
`Group` and the two paths in `acbuild.service` to match where you put the
repository first. The unit binds to localhost; to serve the LAN, change its
`--host` and add `--token`:

```bash
sudo cp acbuild.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now acbuild
```

The player portal has its own unit and port; see *Player portal* below.

## What is in the repository

| path | what it is |
|---|---|
| `app.py`, `common.py`, `realms.py`, `services.py`, … | the panel's server |
| `static/` | the panel's single-page frontend |
| `portal/` | the player portal, its tests and its page content |
| `patches/` | optional local patches the build step can apply, with their own README |
| `version-sets/` | saved version sets (see *Matching versions between environments*) |
| `reports/` | write-ups of core bugs found while running this |
| `tools/` | helper scripts for development |
| `instances.example.json` | the example configuration |

The rest of this file is the reference: one section per part of the panel, then
the portal, then troubleshooting notes and the HTTP API.

## What the cards show

Per installation: the core repo's last commit (relative + absolute date, sha,
subject, branch), how many commits behind `origin` it is, whether the tree has
local changes, then one row per module, the build directory's state and size,
and the installed binaries with their build time.

*Check remote* runs `git fetch` only — it refreshes the "N behind" count
without touching the working tree.

## Running a build

*Build…* opens the run dialog: pick any subset of the steps, optionally
pin a version, set the job count, then run. Output streams live into the
console dock at the bottom (click the bar or press `` ` `` to expand it);
`Cancel` kills the whole process group.

- **Version** — blank means "latest on the tracked branch". Otherwise a branch
  (`test-staging`), tag (`v1.0.1`) or commit sha. Modules can be pinned
  independently.
- **Pull distinguishes untracked files from modified ones.** A modified tracked
  file really would be overwritten by the checkout, so the pull stops. An
  untracked file would not: `checkout -B` and `reset --hard` both leave it
  alone, and only `git clean -fd` deletes it — so those are reported and the
  pull continues. Treating them as blocking used to stop a pull for no reason
  *and* point at the one option that destroys them. When *Discard local changes*
  is ticked it lists exactly what `git clean -fd` will remove before running it.
- **Wipe build dir** is off by default; tick it for a clean rebuild.
- **Apply patches** puts an install's local patches into the tree, between the
  wipe and cmake. It is offered when the install has patches selected (below),
  or deselected ones still in its tree, and is on by default. Per patch it skips what is already there, applies what
  is not, and replaces an earlier revision named in `replaces`. A patch that
  neither applies nor is already in the tree fails the step, so the build stops
  rather than going out without the fix; nothing is forced in and no conflict
  markers are left behind.
- **A pull with Apply patches selected takes the patches out first** (a diff is
  reverse-applied, a copied file restored from HEAD), so they no longer block
  the checkout and *Discard local changes* is not needed for them. Any other
  modified file still stops the pull. Ticking *Discard local changes* as well
  is fine: everything is wiped, then the patches go back in. Ticking it
  *without* Apply patches removes them for good - an install can lose its
  crash fixes that way and only show it at the next crash - so the dialog says
  so in red and the log carries a warning.
- **Compile warns when a declared patch is not in the tree** and the patch step
  is not part of the run.
- One job runs at a time server-wide — a second submission queues rather than
  fighting for the same 16 cores.

Jobs and their full logs are kept in `logs/` and survive a server restart.

## Configuration

Everything lives in `instances.json`, and the **Config** button in the top bar
edits it in place — no restart, the server re-reads the file on every request.

Four tabs:

- **Installations** — one editor per install: id, label, source, build dir,
  install prefix, repo, branch, per-install job count, extra cmake flags, the
  module-discovery switch, and the declared-modules list. *Remove* takes two
  clicks and only deletes the entry — never any files.

  *Add an installation* works two ways:

  - **Clone from git** — give it a git url and where to put the source.
    *Look up* asks the remote what branches it has and which is default, so the
    `Playerbot` branch on the playerbots fork is picked from a list rather than
    remembered; *Check* confirms the destination is usable and shows the
    build/prefix paths it will derive. Then it writes the instance to the
    config and runs the pull step, which does the clone and streams into the
    console — deliberately the same step that keeps the tree up to date
    afterwards, rather than a second code path that clones.
  - **Use an existing tree** — point it at a source tree already on disk and it
    reads back the remote, branch, modules and standard paths. Point it at
    `/mnt/disks/data/azbotsprod` and it finds the `azerothcore-wotlk` checkout
    inside.

  Both check before they act. A destination that already holds files but is not
  a checkout is refused, because git will not clone into it. An unwritable
  parent is reported with the command that fixes it - common when the data
  disk's mount point is owned by root:

  ```
  /mnt/disks/data is not writable (owned by root), so the clone cannot create
  newrealm there. Create the directory as root and hand it over first:
    sudo install -d -o $USER -g $USER /mnt/disks/data/newrealm
  ```

  A missing or private repository is reported as such rather than as git's
  confusing `could not read Username ... terminal prompts disabled`, and the
  `ext::` transport — which runs a command instead of fetching a repository —
  is refused.
- **Database** — host, port, the shared auth database name, and **one account
  per pool**: `LoginDatabaseInfo`, `WorldDatabaseInfo` and
  `CharacterDatabaseInfo` each get their own user and password. They are not
  equivalent — login talks to the one database every realm shares, while world
  and characters are per realm — so separate accounts mean each is granted only
  the databases it needs:

  ```
  ac_login  ->  acore_auth
  ac_world  ->  acore_world_vanilla, acore_world_azbotsprod, acore_world_azbotstest
  ac_chars  ->  acore_characters_vanilla, acore_characters_azbotsprod, …
  ```

  Any install can override the world/characters account on its own, so a
  compromised worldserver cannot read another realm's player data.

  **Passwords live only in `secrets.json` (0600).** `instances.json` is world
  readable and meant to be shareable, so a password in it is refused on save
  with a pointer to the right place. Usernames are not secret and stay in the
  config. Every password is masked out of API responses, previews and job logs —
  it reaches the `.conf` files and nothing else.

  An older config with a single `auth.user` and one password keeps working: that
  account becomes the default for all three pools.
- **Defaults** — the shared job count, compilers, and the cmake flags every
  install gets.
- **JSON** — the raw file, for anything the forms do not cover.

*Auto-assign database names*, under Realms, derives `acore_world_<id>` and
`acore_characters_<id>` for every realm so no two can share one. Names come
from the install id, never its position in the list — an index-based default
renames a realm's databases the moment another install is removed or reordered,
which silently points a worldserver at an empty database instead of its own. It
previews the renames and warns that it changes *which* database a server uses
without renaming an existing one.
- **Backups** — every save copies the previous file into `config-backups/`
  (last 20 kept) and any of them can be restored in one click. A restore is
  itself backed up first, so it is always undoable.

Nothing is written until it validates, and the whole error list comes back at
once rather than one problem per attempt. Validation covers JSON syntax,
missing and duplicate ids, ids that would break URLs or log names, module names
that are not plain directory names, job counts, flag lists that are not lists,
and the path containment rules below. The write itself is atomic
(`os.replace`), so a reader never sees a half-written file, and a rejected save
leaves the file completely untouched.

Saving while a build is running is safe: a job keeps the settings it started
with, and the dialog says so.

You can still edit the file by hand if you prefer:

```json
{
  "id": "azbotsdev",
  "label": "Playerbots (dev)",
  "source": "/mnt/disks/data/azbotsdev/azerothcore-wotlk",
  "build":  "/mnt/disks/data/azbotsdev/azerothcore-wotlk/build",
  "install":"/mnt/disks/data/azbotsdev/azerothcore-wotlk/env/dist",
  "repo": "https://github.com/mod-playerbots/azerothcore-wotlk.git",
  "branch": "Playerbot",
  "modules": [
    { "name": "mod-eluna", "repo": "https://github.com/azerothcore/mod-eluna.git", "branch": "master" }
  ]
}
```

A module entry is cloned into `<source>/modules/<name>` if it is not there yet,
then kept at its branch on every pull, and gets its own version row and its own
version box in the run dialog. `cmake_extra` on an instance appends extra
`-D` flags to that install's configure step.

### Local patches

Fixes that are in no remote yet live in `patches/` and are applied by the
*Apply patches* build step. Each install's card has a **Patches** row; *choose*
opens the list of every patch on offer with a switch per patch, where it goes,
whether it is in that install's tree right now, and what the next build will do
with it. Saving only records the choice in `instances.json`:

```json
"patches": ["castitemcombatspell-item-uaf.patch",
            "spell-weaponitem-uaf.patch",
            "weather-overcast/mod_weather_overcast.sql"]
```

The tree changes at the next build with the step: selected patches are put in,
and **deselected ones still in the tree are taken out**, so the selection is
what the build contains.

What is on offer comes from `patches/catalog.json`:

```json
{"file": "castitemcombatspell-item-uaf.patch",
 "title": "Item destroyed by its own proc (CastItemCombatSpell)",
 "description": "Core crash fix ... Upstream PR #27777.",
 "replaces": ["legacy/castitemcombatspell-item-uaf.v1.patch"]},
{"file": "weather-overcast/mod_weather_overcast.sql",
 "module": "wow-mod-weather", "to": "data/sql/db-world/mod_weather_overcast.sql"}
```

- Without `to` it is a diff, applied with `git apply` in the core checkout, or
  in `modules/<module>` when `module` is set.
- With `to` the file is copied whole to that path in the repository. That is
  for generated files such as mod-weather's overcast rows, which belong to one
  server's own client patch: a diff against upstream's copy would stop applying the
  day upstream regenerates theirs.
- `replaces` lists earlier revisions of a diff. A tree still carrying one is
  moved to the current revision instead of being reported as a conflict.
- `hidden` keeps a file out of the list (a combined diff kept for hand use).
- **Adding a patch:** save a `.patch` or `.diff` into `patches/` and it is
  offered straight away as a core diff. Give it a catalog entry for a title, a
  description, or a module target.
- A patch for a module an install does not have is shown greyed out there.
- An install can still carry an object entry (`file`, `module`, `to`,
  `replaces`) in its own `patches` list for something only it has.

**"Already in the source"** means the committed code has the patch's content,
which is what happens once its PR is merged and the fork has synced. Such a
patch is never taken out before a pull - that would delete upstream's own code
- and can simply be switched off. `patches_dir` at the top level of
`instances.json` moves the folder; the default is `patches/` here.

### Modules you add by hand are picked up automatically

You do not have to declare a module for the panel to see it. Every directory
under `<source>/modules/` that is a git checkout (or has its own
`CMakeLists.txt`) is discovered, shown with its own version row tagged `auto`,
and pulled along with everything else — the same set cmake compiles in. So

```bash
cd /mnt/disks/data/azbotsprod/azerothcore-wotlk/modules
git clone https://github.com/azerothcore/mod-transmog.git
```

is enough: the card shows mod-transmog's last commit immediately, and the next
pull updates it. What discovery gives each module:

| module state | what pull does |
|---|---|
| on a branch tracking a remote | fetches, then fast-forwards it, saying how many commits |
| on a branch with commits of its own | fetches, then **leaves it** and says it is not fast-forwardable — it will not rewrite your work |
| on a branch tracking nothing | fetches, then leaves it alone and says so |
| detached HEAD | fetches, then **leaves it alone** and says so — it will not move a pin you set on purpose |
| declared in `instances.json` | pinned to the configured branch, and cloned from `repo` if missing |
| not a git checkout (copied in by hand) | skipped with a note, not an error |

The first row is worth calling out because it did not always work: an
undeclared module was fetched and then left where it was, so the card kept
reporting *N commits behind* immediately after a successful pull, and the log
blamed a detached HEAD that did not exist — the condition it actually tested
was only "no branch configured". The move is `git merge --ff-only`, so nothing
is ever force-reset.

Declaring a module in `instances.json` is still worth doing for the ones you
care about: that is what pins its branch regardless of what the checkout is
currently on, and what lets the panel clone it from scratch onto a new install.
Set `"discover_modules": false` on an instance to turn discovery off and manage
its modules strictly from the config.

### Removing a module

The ✕ beside a declared module asks what you actually mean, because the two are
different things:

- **Config only** — drops the declaration. The directory stays in `modules/`,
  and since AzerothCore compiles *every* directory there, declared or not, the
  module keeps being built. This is the trap: removing the declaration looks
  like removing the module and changes nothing about the build.
- **Delete from disk** — removes the directory as well, and the declaration
  with it.

Deleting is guarded, since a module checkout can be the only copy of work:

- the module's own name is required as confirmation
- the name is validated as a bare directory name and the resolved path must sit
  exactly one level under that install's `modules/`, so `../../../etc` and
  `mod-playerbots/../../src` are refused rather than resolved
- **modified files, untracked files and unpushed commits are listed and block
  the delete** until you explicitly override. A branch that tracks no remote is
  treated as entirely unpushed — reporting "0 unpushed" for a repository whose
  history exists nowhere else would be the most dangerous possible answer

Deleting the directory does not remove the module from a server that is already
built: Configure and rebuild for that.

**Do not assume the branch is `master`.** Many modules default to `main`, and a
clone with the wrong branch fails outright. The ⌕ button beside a declared
module's repository asks it which branches it has and fills in its default;
leaving the branch blank clones whatever the repository's default is. When a
clone does fail for that reason, the step says what the repository actually
offers rather than passing on git's bare *"Remote branch master not found"*:

```
https://github.com/DustinHendrickson/mod-ollama-chat.git has no branch 'master'.
It offers:
    main  (default)
Set this module's branch to 'main' under Config > Installations, or leave it
blank to take whatever the repository's default is.
```

Any module — declared or discovered — can be pinned to a branch, tag or sha for
a single run from the box in the run dialog.

**After adding a module, re-run cmake**: AzerothCore collects `modules/*` at
configure time, so a new module only enters the build on the next configure.
Steps 3–5 (cmake → make → install) are enough; a full wipe is not needed.

`defaults.cmake_args` holds the flags shared by every install (RelWithDebInfo,
static scripts and modules, all tools, PCH on).

## Editing the server config files

**Unsaved edits live in the browser** until Save posts them, so anything that
reloads or closes the editor discards them — which is indistinguishable from a
save that did not stick. Closing the dialog, clicking outside it, or switching
the instance or file dropdown now asks first when there are pending changes.

The **Conf** button edits `worldserver.conf`, `authserver.conf`, `dbimport.conf`
and any module's own config — every `.conf` that ships a `.conf.dist` beside it
is offered, so a new module's file appears without any change here.

**The form is generated from the file.** AzerothCore documents every option in
a comment block above it:

```
#
#    MaxPingTime
#        Description: Time (in minutes) between database pings.
#        Default:     30

MaxPingTime = 30
```

so the label, the help text, the default, and any `Values:` list all come from
the file being edited. Nothing in acbuild has a list of AzerothCore options —
which is the only way this survives options being added and removed every
release.

**Two comment styles are understood**, because modules do not follow the core's
format. The core uses an indented table (`#    Name` / `#        Description:`);
`mod-playerbots` writes plain comment lines straight above the option, with the
occasional `# Default: 0 (automatic)`:

```
# Enable or disable Playerbots module
AiPlayerbot.Enabled = 1
```

Both yield the same form. Current coverage: `worldserver.conf` 588 of 588
options documented in 65 sections, `authserver.conf` 36 of 36,
`playerbots.conf` 628 of 888 in 56 sections — the undocumented remainder there
being the `PremadeSpec*` talent tables, which carry no comments in the file
either — and `individualProgression.conf` 62 of 62.

Section headings are taken from the line following a rule of `#####`. The core
shouts them (`# DATABASE & CONNECTIONS`); modules title-case them
(`# Individual Progression Configuration`), so case is not required.

Widgets are chosen from what the comments say:

| in the file | in the form |
|---|---|
| `Default: 1 - (Enabled)` / `0 - (Disabled)` | a toggle |
| `Values: 0 - Ban Account` / `1 - Ban IP` | a dropdown |
| `(0 = GM only, 1 = enabled)` written into the prose | a dropdown with those labels |
| a description saying "Enable or disable" and nothing else | a toggle |
| an integer or decimal default | a number field, with `Range:` as min/max |
| a quoted default | a text field |

Four deliberate refusals, each from an option that would otherwise be
misrepresented:

- A `Values:` list is **not** a dropdown when the description says to combine
  the values — a bitmask like `Updates.EnableDatabases` would silently lose
  bits, so it keeps a number field with the values shown as help.
- A block documenting several options lists one default per option
  (`1 - (Rate.XP.Quest)`); that is not a choice list, and is recognised by the
  labels naming the block's own options.
- "Enable/Disable" in prose is **not** taken as binary when the documentation
  mentions any value above 1. `AiPlayerbot.ReviveBotWhenSummoned` says
  "Enable/Disable" and accepts 0, 1 or 2 — it becomes a three-way dropdown.
- A 0/1 pair is a toggle only when both labels are plainly on/off.
  `0 = GM only` / `1 = enabled` stays a dropdown, because a switch reading
  "enabled/disabled" would not describe what 0 means.
- **A documented range is not an enumeration.** individualProgression writes
  `13 - TBC must be completed / 0 - always available / 1-12, 14-18 - some other
  stage`: the first two are labelled values, the third is a range of eighteen.
  Read as a list that becomes a two-item dropdown for a field that takes 0-18,
  so a range anywhere in the block makes the field numeric with those bounds,
  and the labelled values become hints. The bounds are widened to include the
  default and every labelled value so none of them is unselectable.
- **A name ending in `Enable`/`Enabled`/`Disable`/`Disabled`** holding exactly
  0 or 1, with no documented alternatives, is treated as a switch. Some modules
  document nothing at all — `PlayerbotWorldPvp.Enable = 1` has no `Default:`
  line — so there is no wording to go on. Checked against every conf file here:
  12 options become toggles and nothing else changes type.
- **Every dropdown has an "Other…" entry** that turns it into a plain number
  field. A file that documents two values does not always mean only two are
  valid — `tbcRacesStartingProgression` lists 0 and 8 with no range, while its
  sibling documents 0-18 — so the listed values are offered without being
  imposed.

Values holding a password are shown masked and read-only, pointing at
Config → Database instead; a masked value sent back is refused rather than
written.

Only the lines you actually changed are rewritten — everything else, comments
included, stays byte-identical — and the previous file is copied into
`conf-backups/<install>/` first.

### Copying one install's settings to another

**Copy from…** in the editor's toolbar compares this file against the same file
on another installation and copies across what differs — with a checkbox per
setting, so you can take some and not others.

What it will not copy is the point. The settings the realm layout owns per
install are refused:

```
left alone (per install): RealmID, WorldServerPort, WorldDatabaseInfo,
CharacterDatabaseInfo, DataDir, LogsDir, PidFile, Ra.Port, SOAP.Port
```

That list is not written out by hand — it is read back from the realm writer,
so the two can never disagree: whatever *Apply realm config* sets per install
is exactly what a copy leaves alone. Copying `RealmID` would give two realms the
same id (the worldserver then drops sessions), and copying
`CharacterDatabaseInfo` would point two realms at one character database.

Options that exist on the source but not on the target — a different core
version — are listed and skipped rather than appended. The target is backed up
before anything is written.

Verified between the two playerbots installs: 40 settings copied, 540 already
matching, and all 9 per-install settings — `RealmID` 3, port 8087, the data
directory, both database lines — byte-identical afterwards.

### Moving a realm to another acbuild server

*Export* on a row of the Realms overview downloads a `.acbuild.json` bundle
(and keeps a copy in `exports/`). *Import a realm…* in the footer takes one on
the other server.

**What travels:** every conf setting that differs from the shipped
`.conf.dist`, across `worldserver.conf` and each module's own file; the module
list with repository and branch; and the realm's preferred id, name and ports.
For azbotstest that is 102 settings across 8 files in a 6.8 KB file.

Only the *differences* travel, which is what makes the bundle version
agnostic: the target applies them to whatever its own `.conf.dist` offers, and
an option that no longer exists there is reported rather than written blindly.

**What deliberately does not travel:**

- **Paths.** `source`, `build`, `install` and `DataDir` are meaningless on
  another machine, so the importer asks where the source tree should live and
  derives the rest.
- **Database credentials.** The export omits every key the realm layout owns
  per install, which is exactly the set carrying the `*DatabaseInfo` lines. The
  export endpoint then checks the finished bundle against the stored passwords
  and refuses to emit it if any appear — the boundary is verified, not just
  intended.

A verified export contains **0 stored passwords, 0 `DatabaseInfo` lines and 0
absolute paths.**

**Realm identity is reassigned, not imposed.** An id, port or name already in
use on the target is moved to the next free one and reported as an adjustment
rather than an error — importing azbotstest back onto its own server yields
realm 4, port 8088, SOAP 7881, RA 3446, name `Playerbots (test) 2`. Only
decisions the importer cannot make alone — a duplicate installation id, a
missing or unusable source path — block the import.

Import writes the installation into the config and stashes the settings in
`imports/`. Then, on the new server:

```
Pull → Configure → Compile → Install → Apply realm config
     → Apply imported settings → Create DB & users
```

**Apply imported settings** (`confimport`) is a separate step because the conf
files do not exist until the install step has created them from the `.dist`
files. It applies what exists, names what does not, and backs each file up
first. Verified on a target with only two of the eight module configs present:
88 settings applied, 14 reported as not applicable, and `RealmID`, `DataDir`
and the database lines untouched — those are *Apply realm config*'s job.

### Wiping a realm's databases

*Wipe DB* on each row of the Realms overview drops and recreates that realm's
databases, so the next start of its worldserver rebuilds them from scratch
through `Updates.AutoSetup`.

**It only ever touches that realm's own databases.** For azbotstest that is
`acore_world_azbotstest`, `acore_characters_azbotstest` and
`acore_playerbots_azbotstest`. The shared `acore_auth` is deliberately excluded:
it holds every account and the realm list, so wiping it per realm would delete
the accounts belonging to the other realms. There is a separate opt-in for it,
labelled as affecting all realms and requiring the authserver to be stopped too.

Because it cannot be undone, it asks for three things before doing anything:

- the exact installation name typed in, not just a click
- that realm's worldserver **stopped** — the schema is only rebuilt at start-up,
  so dropping it under a live server does not give a clean slate
- the admin account, which is what may drop and recreate a database

*Dump each database first* runs `mysqldump` into `db-dumps/` before dropping,
so the wipe is recoverable. The dialog shows each database's table count and
size, so you can see what you are about to lose.

Verified end to end on azbotstest: 454 MB of world data, 20 MB of characters and
77 MB of playerbots data dumped (357 MB of SQL), dropped, recreated empty, the
grants re-applied — with `acore_auth` and azbotsprod's databases untouched. On
the next start the worldserver rebuilt all 456 tables and was listening 75
seconds later.

### Keeping up with a new version

Options come and go between releases, so the editor compares your file against
the `.conf.dist` this build shipped and flags any option that no longer exists.
**Sync with this version** then rebuilds the file from that `.conf.dist` with
your values written into it:

- options no longer in the shipped file are gone
- new options arrive at their documented defaults
- every value whose option still exists is preserved
- the comments and ordering are the current release's

Rebuilding rather than patching is what makes obsolete options actually
disappear *and* new ones appear in their proper section with their comments,
rather than bolted on at the end of the file. It previews exactly what it will
remove and add before doing anything, and backs the file up first.

Both directions were verified against a real 4935-line `worldserver.conf`:

- an option no longer in the shipped file was detected and removed
- two options missing from the live file were reported as new — with their
  defaults, sections and descriptions — and adopted at those defaults

and in both cases all 11 customised values (`RealmID`, the ports, `DataDir`,
the updater mask, the database lines) survived and the rest of the file came
back byte-for-byte identical.

## Realms — every install behind one authserver

The **Realms** button shows the whole layout, exactly what applying it would
change, and the SQL it would run. It reads only, so opening it is always safe.

One authserver serves every realm; each worldserver is otherwise fully
isolated. The layout in `instances.example.json`:

| install | realm | port | world db | characters db | Updates.EnableDatabases |
|---|---|---|---|---|---|
| vanilla | 1 | 8085 | `acore_world` | `acore_characters` | **1** (owns `acore_auth`) |
| azbotsprod | 2 | 8086 | `acore_world_azbotsprod` | `acore_characters_azbotsprod` | 6 |
| azbotstest | 3 | 8087 | `acore_world_azbotstest` | `acore_characters_azbotstest` | 6 |

### Creating the databases and users

*Create DB & users* on each row of the Realms overview runs AzerothCore's
`create_mysql.sql` equivalent for that installation: its accounts, its two
databases and the shared auth database, and the grants between them. It then
**checks each account can actually reach its database**, because a grant that
silently did not apply looks identical to one that did.

It follows the upstream script's shape — unlimited resource limits and
`WITH GRANT OPTION` — with one deliberate difference: `CREATE USER IF NOT
EXISTS` plus `ALTER USER` instead of `DROP USER`. Dropping an account revokes
every grant it holds, which in a multi-realm setup means breaking the realms
that share it. A *Drop and recreate accounts* toggle on the SQL tab restores
the upstream behaviour when that is genuinely wanted.

It needs the admin account. Without one it prints the complete SQL and stops,
so you can run it as root yourself — it is safe to re-run either way.

Two more steps appear in the run dialog:

- **Apply realm config** (`realmconf`) rewrites that install's installed
  `worldserver.conf` and `dbimport.conf` — and `authserver.conf` on the auth
  owner only — key by key. Every other line stays byte-identical, the previous
  file is copied into `conf-backups/<install>/`, and re-applying an unchanged
  layout writes nothing at all.
- **Register realms** (`realmdb`) upserts one `realmlist` row per realm into the
  shared auth database. It needs that database to have been populated first —
  `realmlist` does not exist before then — and says so rather than failing
  obscurely.

Editing lives in **Config → Realms**: auth owner, client-facing address, and
per realm the id, name, port, both database names, SOAP/RA ports and DataDir.
**Config → Database** holds the connection and the credentials.

Credentials live in `secrets.json` (0600), never in `instances.json`, and are
masked out of every API response, preview and job log — the password reaches
the `.conf` files and nothing else.

### Order of operations on a fresh setup

`realmlist` does not exist until the auth database has been populated, so:

1. Set the runtime password (and admin credentials) under **Config → Database**
   and hit *Test connection*.
2. **Apply realm config** on all three installs.
3. **Apply database changes** — creates the databases and grants.
4. Populate `acore_auth` once, from the auth owner: run its `dbimport`, or
   start its authserver, which does it via `Updates.AutoSetup`.
5. **Apply database changes** again — now the realm rows land. The step detects
   the missing table and tells you this rather than failing obscurely.
6. Extract client data into each realm's DataDir, then start one authserver and
   all three worldservers.

*Reset flags* in the Realms footer clears a realm stuck invisible: a
worldserver that dies mid-start leaves `flag` 1, the authserver ORs in 2 on its
own boot, and the realm list query (`WHERE flag <> 3`) then hides it.

## Running the servers

The **Services** section at the top of the page starts and stops the shared
authserver and every install's worldserver, and shows what each is doing:
state, pid, uptime, resident memory, and whether anything is actually
listening on its port. Worldserver cards also name the realm they serve.

Servers are started detached (`setsid`) with their console output captured, so
one keeps running when acbuild is restarted or the browser is closed. Status is
derived from a state file in `run/` plus `/proc` rather than from a held
process handle, which is what makes that work.

Details that matter in practice:

- **Liveness checks identity, not just the pid.** It confirms
  `/proc/<pid>/cmdline` still refers to the same binary and that the process
  start time matches what was recorded, so a recycled pid is never reported as
  your server.
- **Stopping a worldserver is not instant and is not interrupted.** SIGTERM
  runs AzerothCore's real shutdown path, which saves every online player and
  flushes the character database, so the grace period before SIGKILL is 300s
  for a worldserver against 15s for the authserver. The request returns
  immediately and the card reports `stopping` until the process is actually
  gone — a stop that blocked an HTTP request for five minutes would be useless,
  and one that killed the server after fifteen seconds would lose player data.
  Override per install with `"stop_grace": <seconds>` in `instances.json`.
- **A worldserver gets a stdin it will never see EOF on.** Its CLI thread
  treats EOF as a shutdown request (`CliRunnable.cpp`), so a worldserver
  launched with stdin on `/dev/null` — what a naive service manager does —
  stops itself seconds after boot, with exit code 0, indistinguishable from a
  clean shutdown. acbuild gives it a FIFO opened `O_RDWR`, which has a writer
  for as long as it is open and so never reaches EOF. That also leaves the
  console usable: writing a line into `run/<install>-world.stdin` delivers a
  command to the running server.
- **Two servers configured for one port is flagged before you hit it.** Every
  install ships `WorldServerPort = 8085`, so a fresh multi-realm setup has all
  three worldservers fighting for it until the realm config is applied.
  Whichever started second would simply fail to bind.
- **A failed start is reported as a failure**, with the reason. The step waits
  ~2s and catches an immediate exit, which is exactly what an unreachable
  database produces.
- **The log panel shows the server's own log, not just stdout.** AzerothCore
  sends the interesting failures through its logger to the `Auth.log` appender
  and only the banner to stdout, so acbuild resolves the appender's path from
  the config — including the stock `LogsDir = ""` case, where the file lands in
  the working directory rather than `logs/`.
- **A server started outside acbuild is adopted, not reported as a stray.**
  Each install is launched with `-c <its own etc/…conf>`, and no two installs
  share that path, so a process carrying it is unmistakably that server whoever
  started it. The card shows it as running, tagged *started elsewhere*, and can
  stop it. Without this, tying a process to an install by the recorded pid alone
  meant a server started by hand looked stopped *and* was flagged as a rogue
  process on every card.
- **Stray detection excludes every pid the panel accounts for**, computed before
  the check runs — so one realm's worldserver is never reported as a stray on
  another realm's card. What remains flagged is a genuinely unaccounted-for
  process, which for the authserver matters because only one may serve a given
  auth database.
- **Stopping an adopted process signals the process, not its group.** One
  acbuild started is a session leader, so the group is exactly its own children;
  one started from a shell shares a group with whatever launched it.
- **A worldserver with no client data is called out** before you start it: the
  card checks its DataDir for `maps`/`dbc` and says so, because a worldserver
  without them exits during load.

Nothing here starts on boot. If you want that, a `systemd --user` unit is the
right tool; acbuild deliberately does not install one.

## Client data

The **Data** button lists the releases from
[wowgaming/client-data](https://github.com/wowgaming/client-data/releases),
downloads the version you pick, extracts it into a realm's DataDir and deletes
the archive. Each installation's DataDir is editable there as well as under
Config → Realms — it is one setting (`realm.data_dir`), written into
`worldserver.conf` by the realm config step.

It runs as a job, so progress streams into the console:

```
[ 69%] 792.0 MiB of 1.1 GiB  32.6 MiB/s  eta 10s
22284 entries, 3.0 GiB unpacked
top level: vmaps (12495), maps (5745), mmaps (3781), dbc (248), Cameras (15)
[100%] 22279 of 22284 files  3.0 GiB of 3.0 GiB
extracted 22279 files, 3.0 GiB, in 13s
```

What it is careful about:

- **Downloads resume.** The asset is ~1.2 GB and the server honours Range
  requests, so an interrupted transfer continues instead of starting over. The
  partial file is deliberately left behind on failure for that reason. If the
  server ignores the Range header it starts cleanly from scratch rather than
  appending to a partial file and producing a corrupt archive.
- **Extraction cannot write outside DataDir.** Absolute paths, `..` traversal
  and symlink entries are all refused — this is third-party input being
  unpacked with the server's own privileges. Symlink members become plain
  files.
- **The archive's shape is checked, not assumed.** It holds `maps`, `vmaps`,
  `mmaps`, `dbc` and `Cameras` at the top level with no wrapper directory, so
  it extracts straight into DataDir; an archive shaped differently is reported
  rather than scattered.
- **Free space is checked twice** — against the download, and against the
  *uncompressed* total before extracting, which is about 2.5× the archive.
- **Re-running is a no-op.** The extracted version is recorded in
  `.acbuild-clientdata.json` inside DataDir, so fetching a version that is
  already there does nothing unless you tick *force*.
- **Keep the archive** to populate several realms from one download: the next
  fetch of the same version skips the transfer entirely and just extracts.

A worldserver reads DataDir only at start-up, so restart it afterwards.

## Player portal

Game accounts are free. A separate **player portal** (`portal/`, its own
systemd unit, its own MySQL database `acore_site`) lets players sign up by
email, request or claim game accounts and change passwords, and has an
optional **donation page** that takes one-time payments through PayPal.
Nothing is sold and nothing gates access to the game. acbuild gets a
**Portal** button (game accounts, console actions and donations) and a
**Portal** card under Services.

Before it does anything, the owner has to (nothing below can be done by
acbuild itself):

1. add `db_passwords.portal` to `secrets.json` (see *Configuration*), then run
   *Create DB & users* on any install;
2. fill `portal.business_name`, `portal.contact_email` and the SMTP keys, and
   read through `portal/content/*.txt` (see *Public pages*);
3. `sudo systemctl restart acbuild` so the panel picks up `common.py`;
4. install and start `portal/acbuild-portal.service` (see *Files and processes*);
5. point the reverse proxy for `account.example.org` at
   `192.168.1.126:8771` and put the proxy's address in `portal.trusted_proxies`
   — the site is now up;
6. press **Open the portal** in the Portal view, once;
7. optionally, for donations: create a PayPal REST app (see *PayPal setup*) and
   fill `portal.paypal_client_id` and the client secret — the donation page
   opens by itself, no restart.

### What it does

A portal account (email + password) owns its game accounts: up to five
requested through the portal, plus any it claims. A game account requested
through the portal is created on the game server with `account create` and is
playable as soon as that has run, usually within a minute.

The admin can **deactivate** a game account from the Portal view. That places
a **permanent ban with the reason `Deactivated by the portal - contact
<base_url>/contact`** through the console, and *Reactivate* lifts it with
`unban account`. Nothing in the core or in `acore_auth`'s schema changes: a
ban is the one thing the login path checks besides `account_access`, so it is
the cleanest possible "deactivated". The marker reason is how the portal tells
its own bans from a GM's; only the prefix is matched, so changing the base URL
later does not orphan old bans. Bans with the earlier prefix `Subscription
inactive`, from the time game accounts needed a paid subscription, still count
as the portal's own, so the worker lifts them.

### Files and processes

- `common.py` — what `app.py` and the portal share: config and secrets
  loading, the mysql wrapper, the console command path and its scrubbing.
- `portal/portal.py` — the entry point; `web.py` the HTTP handler and pages,
  `worker.py` the one thread that issues console commands, `paypal_api.py`
  (one-time payments for the donation page), `devproxy.py` (a localhost
  stand-in for the reverse proxy while testing), `mailer.py`, `srp6.py`, `game.py`, `db.py`, `store.py`, `schema.sql`.
- `portal/acbuild-portal.service` — the unit:

```bash
sudo cp /opt/acbuild/portal/acbuild-portal.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now acbuild-portal
systemctl status acbuild-portal      # journalctl -u acbuild-portal -f for the log
```

acbuild cannot start or stop the portal (no sudo); the Portal card only shows
whether it answers on `/healthz`.

### Configuration

Non-secret settings live in `instances.json`, secrets in `secrets.json`; both
are re-read on every use, so no restart is needed after editing them.

| key | default | meaning |
|---|---|---|
| `auth.portal.user` | `""` | the portal's MySQL account; empty means "no portal" |
| `auth.portal.db` | `acore_site` | its database |
| `portal.host` / `portal.port` | `0.0.0.0` / `8771` | where the portal listens (LAN address; the proxy connects here) |
| `portal.base_url` | `""` | the public `https://` URL, used in every link and redirect |
| `portal.trusted_proxies` | `[]` | peer addresses allowed to talk to it (the reverse proxy) |
| `portal.paypal_env` | `sandbox` | `sandbox` or `live`; REST apps are separate in each |
| `portal.paypal_client_id` | `""` | the REST app's client id; only the donation page uses it |
| `portal.session_days` | `14` | sign-in cookie lifetime |
| `portal.reconcile_seconds` | `300` | how often every account is checked against `acore_auth` |
| `portal.queue_poll_seconds` | `3` | how often queued console actions are tried |
| `portal.smtp.host/port/tls/user/from` | `""`/`587`/`starttls`/`""`/`""` | the relay; `tls` is `starttls`, `ssl` or `none` |
| `portal.exempt_prefixes` | `[]` | extra account-name prefixes to treat as bots |
| `portal.support_email` | `""` | appended to every mail when set |
| `portal.business_name` | `""` | shown in the header, footer and public pages |
| `portal.contact_email` | `""` | where the contact form's messages go (falls back to `support_email`) |
| `portal.realmlist_host` | `""` | what the front page tells players to put in realmlist.wtf; empty = the first realm's public address |
| `portal.client_root` | `""` | a 3.3.5a client folder (with `Data/*.MPQ`) for the armory's 3D models and icons |

Secrets:

```json
"db_passwords": { "login": "…", "portal": "<new password for the portal account>" },
"portal": {
  "paypal_client_secret": "…",
  "smtp_password": "…"
},
"totp_master_secret": "<32 hex characters>"
```

`totp_master_secret` is the servers' `TOTPMasterSecret` (see *Game passwords
and two-factor authentication*); *Apply realm settings* writes it into every
`worldserver.conf` and the owner's `authserver.conf`.

Once `auth.portal.user` and `db_passwords.portal` are set, run *Create DB &
users* on any install: it creates `acore_site` and grants the user that one
database, in the same `CREATE USER IF NOT EXISTS … / GRANT` shape as the
realm accounts, and the Realms SQL preview shows it. With the user set but the
password missing the step refuses with a conflict, like a missing pool
password.

The portal refuses to start — with a message naming the key — only when
`base_url` or the database credentials are missing. Everything else is a
warning on start-up: without the PayPal keys everything works except the
**donation page**, which says donations are not open yet (the Portal card says
so too), without SMTP no mail goes out, and with `trusted_proxies` empty every
request but `/healthz` is refused. Adding the PayPal keys later opens
donations without a restart.

### Public pages

The portal serves them, linked from the footer of every page, with no sign-in:

| page | source |
|---|---|
| `/about` — who runs the realms, that they are free, donations, contact | `portal/content/about.txt` |
| `/download` — where to get the client and how to set it up | `portal/content/download.txt` |
| `/contact` — a form that mails `portal.contact_email` | built in |
| `/donate` — a one-time PayPal payment of $1 to $500, preset or custom, with an optional note | built in |
| `/` — the front page: pitch, feature cards, the realms, how to join | `portal/content/home.json` |

The front page is JSON rather than text because it has structure (cards and
steps); `{business_name}` and `{realmlist}` are filled in, where `{realmlist}`
is `portal.realmlist_host` or, when empty, the first realm's public address.
Its claims were written from the realm and module configuration - when a
module is added, removed or retuned, the copy should follow. Sign-in lives at
`/login`.

The text files are plain text: a line starting with `# ` is a heading, `- ` a
list item, a blank line separates paragraphs; `{business_name}`,
`{contact_email}`, `{base_url}` and `{realmlist}` are filled from the config.
They are re-read on every request, so edit and refresh.

The contact form takes a name, an email and a message (rate-limited to five an
hour per address), and sends it to `portal.contact_email` with `Reply-To` set
to the sender, so answering is a plain reply. With no SMTP configured the page
still shows the contact address as a `mailto:` link.

### The proxy contract

The portal never faces the internet itself and port 443 on this host is not
used. A reverse proxy on another machine forwards `<base_url>/` verbatim
to `192.168.1.126:8771`, and:

- only peers listed in `portal.trusted_proxies` get an answer (anything else:
  `403`); `/healthz` is the exception so acbuild can poll it over the LAN;
- `X-Forwarded-Proto: https` is required (`400` otherwise, never a redirect);
- the client address for rate limiting is the **last** entry of
  `X-Forwarded-For`, the one the proxy itself appended.

### PayPal setup

Only the donation page uses PayPal, and it needs nothing but a REST app: no
plan, no product and no webhook.

Everything exists twice at PayPal: once in the **sandbox** (fake money, test
buyer accounts) and once **live**. Start in the sandbox with
`portal.paypal_env = "sandbox"`, then repeat for live and flip the key.

1. [developer.paypal.com](https://developer.paypal.com/dashboard/) → *Apps &
   Credentials* → create a REST app. Copy its **Client ID** into
   `portal.paypal_client_id` and its **Secret** into `portal.paypal_client_secret`
   in `secrets.json`.
2. Test with a sandbox *personal* account (developer dashboard → *Testing
   Tools → Sandbox Accounts*): open `/donate`, pick an amount, sign in at
   sandbox.paypal.com as that buyer, approve, and land back on the donation
   page with a thank-you. The donation shows up in the Portal view.

   Before the public URL works, `portal/devproxy.py` stands in for the
   reverse proxy: it listens on `127.0.0.1:8080`, forwards to the portal and
   adds the headers the gate wants. Run it on this host, put the address it
   prints into `portal.trusted_proxies`, tunnel with
   `ssh -L 8080:127.0.0.1:8080 <your-server>` and open `http://localhost:8080/`.
   The return from PayPal lands on the public URL, so a donation can only be
   completed once that URL works.

A donation is a one-time payment through PayPal's Orders API: the portal
creates an order, sends the visitor to PayPal, and captures it when they land
on `/tip/return` (the routes and the table keep their first name, *tip*;
`/tip` still answers alongside `/donate`). Donations are recorded in the `tip`
table and listed, with a running total, in the Portal view. They never affect
an account's standing.

### SMTP

Mails are plain text: the verification link (valid 24 h), the reset link
(1 h, single use), and a notice when an account is deactivated or reactivated.
`portal.smtp.from` is the sender; `login()` is only attempted when
`portal.smtp.user` is set. A failed mail never blocks the action that caused
it — the sign-up page says the mail could not be sent, the worker records
`mail: …` in the account's last error.

### Opening the portal

**Portal → Open the portal** is a one-time switch. It lists every row of
`acore_auth.account`, skips bot accounts, and records the rest as
**grandfathered** (exempt: the portal leaves them alone unless the admin
deactivates one), then opens the portal. Until it is pressed, the portal's
*Request* and *Claim* pages are disabled and no reconciliation runs.

Bot accounts are those whose name is `<prefix><number>` for the
`AiPlayerbot.RandomBotAccountPrefix` of any install that has `mod-playerbots`
(read from its `playerbots.conf`, default `rndbot`) plus
`portal.exempt_prefixes`. They are never listed, never banned, and cannot be
created, claimed or linked through the portal.

GM accounts (any `account_access` row) are never deactivated by the portal
and cannot be claimed.

### How activation and deactivation work

Every game account is meant to be playable unless the admin has deactivated
it in the Portal view. *Deactivate* and *Reactivate* only write the portal's
own table and queue a **reconcile**. The worker thread picks it up within
`queue_poll_seconds`, reads `account_banned` (the same condition the
authserver uses: `active = 1` and not expired), and issues `ban account <name>
-1 <marker>` or `unban account <name>` on any running worldserver. It then
re-reads `account_banned` and believes only that — with `ShowBanInWorld = 1`
the core announces bans in-world instead of on the console, so the reply text
is not reliable. The owner of the account gets a mail when its state flips.

Every `reconcile_seconds` the same check runs for every account: a marker ban
lifted by hand comes back, a marker ban on an account that should be active
goes away. A **moderation ban** (any active ban without the marker reason) is
never touched — not lifted, and not banned over, because `BanMgr` would set
the existing temporary ban inactive to insert ours. The account shows *blocked
by moderation ban* and the portal re-checks it on later runs.

With no worldserver running, creation, password changes and bans queue as
**pending** (the Portal view lists them) and drain when one is up. A queued
creation keeps its password in `console_action.secret` for at most 24 hours,
then expires and the player is told to request again.

Errors land in the Portal view: per account (*error* column) and per console
action (with the console reply for the unexpected ones and a **Retry**).

### Worth knowing

- `ban account` from the console records `bannedby = 'Console'`
  (`cs_ban.cpp` passes the literal when there is no session) — do not rely on
  it; the marker reason prefix is the only identifier.
- The console log scrub in `common.py` covers the portal's `account create`
  and `account set password` too, whichever process issued them.
- The portal never writes `acore_auth`: creation, passwords and bans all go
  through the console; claims are checked read-only by recomputing the SRP6
  verifier from `account.salt` in `portal/srp6.py`.
- The game treats names and passwords as case-insensitive (upper-cased before
  hashing); the portal stores names upper-cased, as `acore_auth` does, and
  says so on its pages. The core itself only caps a password at 16 characters
  (`MAX_PASS_STR`); the portal's own rules are below.
- Claiming an account that was made outside the portal *after* it opened
  links it as **exempt**, like the grandfathered ones.
- A database that was created while game accounts needed a paid subscription
  keeps the unused columns `game_account.subscription_id`,
  `subscription_status`, `current_period_end`, `last_event_*`,
  `portal_account.paypal_payer_id` and the table `payment_event`. Nothing
  reads them; drop them whenever convenient.
- acbuild runs without `--token` and exposes destructive admin functions, so
  it must never be exposed through the same proxy. The portal is a separate
  process on its own port for that reason.

### Game passwords and two-factor authentication

**Password rules** live in `portal/game.py` (`validate_game_password`) and
apply wherever the portal *sets* a game password - request, change - but not
to a claim, which only proves an existing password: 10 to 16 characters,
printable ASCII without spaces, at least one digit and one punctuation
character, not on the common list, and not containing the account name, the
email address or any piece of either that is four characters or longer
(`ghost.pratt@example.com` rules out `ghost`, `pratt`, `example`). Letter
case is never required because the core upper-cases the password before
hashing. The common list is `portal/data/common-passwords.txt` (SecLists'
`xato-net-10-million-passwords-10000.txt`, upper-cased); a password is on it
as typed or once digits and punctuation are stripped from its ends, so
`Password1!` is refused. The acbuild panel's own account form is not under
these rules: it is the owner's, for GM and test accounts.

**The portal is the only place a player can change a game password.**
`portal/sql/revoke-player-account-password.sql` deletes permission 225
(`.account password`) from role 199 *Player Commands* in `acore_auth`; run it
once. Every security level inherits that role, so GMs lose the
command too - an administrator uses `account set password <name> <pw> <pw>`
(permission 229) from the console or in game, and a GM asks. After running it,
`.reload rbac` on each worldserver; sessions already logged in keep their
cached permissions until they log in again.

**Two-factor authentication** is the core's own TOTP: with `TOTPMasterSecret`
set in `authserver.conf` and every `worldserver.conf` (from
`secrets.json: totp_master_secret`), the authserver asks the 3.3.5a client for
an authenticator code after the password whenever `account.totp_secret` is set.
The portal's *Set up 2FA* button generates a 20-byte secret, shows it as a QR
code (`portal/qr.py`, a stdlib encoder) and as base32, checks a code from the
app against it (`portal/totp.py`, same algorithm and one-step window as
`TOTP.cpp`), and only then queues `account set 2fa <name> <secret>` for the
worker - the worldserver encrypts the secret with the master key and stores
it. *Turn off 2FA* asks for the portal password, not a code, and queues
`account set 2fa <name> off`; that is also the way back in when the device is
lost. The portal never reads or writes `totp_secret` beyond `IS NOT NULL`, and
the console scrub masks the secret on the `account set 2fa` line. The
authserver loads the master key at start-up and refuses to start if it is
malformed; the worldserver reads it on first use, so `.reload config` is
enough there. Changing the key later means `TOTPOldMasterSecret` in
`authserver.conf`, which re-encrypts every stored secret on the next start.

### The armory

`/armory` lists every realm's characters by name only - never the account or
anything that identifies the player - in a table sortable by level, class,
guild, honorable kills and every `character_stats` column (health, strength,
agility, crit, dodge, resilience and the rest), with a name search and paging.
A second row of tabs switches the value columns between *Character stats*
and *PvP*: honorable kills (lifetime and today), honor and arena points, the
best arena team rating, and per-character battleground totals (played, won,
win %, killing blows, deaths, kills, damage, healing) summed over
`pvpstats_players`, every one sortable. The table is wider than most
screens, so `static/scroll.js` mirrors its horizontal scrollbar above it
(no-op for a table that fits). Bots are
listed like everyone else. `/armory/<realm>/<name>` is the character sheet: race and
class portrait, the 19 equipment slots laid out like the in-game character
pane with icons, quality colours and item levels, and the saved stats.
Owners hide or show their own characters from *My game accounts* (table
`armory_optout`); a hidden character is absent from the list and its page
answers 404.

Reads go to each realm's characters and world databases with that realm's own
pool credentials, SELECT only, cached 60 s (list) and 30 s (sheet). The stats
are what the core writes to `character_stats`: that needs
`PlayerSave.Stats.MinLevel = 1` and `PlayerSave.Stats.SaveOnlyOnLogout = 0`
in every `worldserver.conf` (reloadable), so online
characters - the bots never log out - are written every `PlayerSave.Interval`
(15 min).

**PvP.** The character sheet ends with a PvP block: lifetime honorable
kills with today's and yesterday's counts, honor and arena points (all from
`characters`, written at the same saves as the stats), the character's arena
teams with team and personal rating and season/week records, and a
battleground record: matches played, won, and totals plus the last 20 matches
with killing blows, deaths, honorable kills, damage and healing. The matches
come from `pvpstats_battlegrounds` / `pvpstats_players`, which the core only
fills with `Battleground.StoreStatistics.Enable = 1` in `worldserver.conf`
(reloadable; it is off by default, so every realm needs it set). A row is written per participant when a battleground ends, so
arena matches and world PvP show up in the honorable-kill counters only. Who
killed whom is not stored anywhere by the core.

Icons come from Wowhead's icon CDN unless `portal/static/icons/<name>.png`
exists; `tools/import_icons.py <folder of Interface/Icons>` makes those from a
client's extracted icon files (Pillow decodes BLP). The armory pages allow
images from `wow.zamimg.com` in their content-security policy; everything
else keeps the strict one.

**The 3D model** is built from a 3.3.5a client's own files, not from any
third party (Wowhead stopped serving model files in 2026). Set
`portal.client_root` to a folder holding `Data/*.MPQ` (a plain copy of the
client; `/opt/wowclient`). `portal/mpq.py` reads the archives in the
client's load order, `m2.py` the models and skins, `blp.py` the textures
(through Pillow), `charmodel.py` assembles the character - race model, body
texture composited from skin, face, hair and the armour's texture regions
per CharSections/ItemDisplayInfo, geosets per CharHairGeosets,
CharacterFacialHairStyles and the items' geoset groups, helm/shoulder/weapon
models on their attachment bones, the Stand animation - and `gltf.py` writes
it as a GLB, cached under `portal/cache/models`. The page renders it with a
self-hosted three.js (`portal/static/vendor`). Building a character takes
about half a second the first time. Item icons come from the same client
through `/icons/<name>.png`, converted and cached on first use.

### Tests

```bash
python3 -m unittest discover -s portal/tests -t .   # pure functions, no MySQL or network (incl. TOTP RFC vectors, QR codewords)
python3 tools/jscheck.py                            # after editing static/app.js
```

## Planned

Saved for later, in rough order:

- a **dbimport** step, so the auth database can be populated from the panel
  (currently the one manual step between applying realm config and registering
  the realms)

## Console and accounts

The **Console** button opens the running worldserver's own console. Anything you
could type at the server terminal works — `server info`, `playerbots status`,
`.server shutdown` — with the reply shown inline, scrollback from the server's
output, up/down for command history, and live polling so output the server
produces on its own appears too.

Commands reach the server through the stdin FIFO acbuild already gives each
worldserver, so **nothing here touches a database directly**: account creation,
GM levels and everything else go through the server's own command handler, with
its validation, permissions and logging.

An **Accounts** form sits under the console for the two common jobs:

```
account create <username> <password>
account set gmlevel <username> <level> <realm>
```

This is also how the *first* account is made — the console needs no
credentials, which is the only way to bootstrap one. Levels are 0 player,
1 moderator, 2 game master, 3 administrator; realm `-1` means all realms. Level
4 is the console's own and the server refuses to grant it, so the form stops at
3.

Two things worth knowing:

- **The console's CLI echoes what it reads**, and acbuild captures that to
  `logs/worldserver.console.log` — so `account create name secret` would leave
  the password in that file in clear. After every command acbuild blanks the
  secret-bearing arguments out of the log in place, matching the command line
  rather than the password text (a short password would otherwise match
  innocent output). The replacement is the same length and written at a fixed
  offset, so the server appending to the file at the same time is unaffected.
  It also scrubs commands typed at the real terminal, not just acbuild's.
- Account names and passwords are checked before being sent: the parser splits
  on spaces and a newline would start a second command, so whitespace is
  refused rather than escaped.

## Copying a character between realms

The **Chars** button lists the characters on a realm — name, level, race,
class, the account that owns it, hours played — and copies one to another
realm.

The copy is done by the two servers, through their consoles:

```
pdump write <file> <character>       # on the source realm
pdump load  <file> <account> [newname]  # on the target realm
```

`pdump` is a top-level command, a sibling of `character` rather than a
subcommand of it (`cs_character.cpp` registers `character`, `levelup` and `pdump`
side by side), and it exists because a character is not a row. It is spread over roughly a
hundred tables, and its items, mail, pets and guild membership live in guid
spaces the target realm has already allocated to something else. PlayerDump
walks that graph, reassigns every guid as it writes, and refuses a dump it
cannot validate — which is why acbuild drives it instead of moving rows itself.
The original character is left alone, and the copy arrives with a new guid.

What acbuild adds around those two commands:

- **The dump file never has a path.** `PlayerDump.DisallowPaths` is on by
  default, and the server rejects any filename containing `/` — it then opens a
  bare name relative to its own working directory. acbuild launches each
  worldserver with `cwd = <install>/bin`, so the dump lands there and is
  `shutil.move`d to the target's `bin` between the two commands. The name is
  `acbuild-<source>-<character>-<timestamp>.dump`, unique because
  `PlayerDump.DisallowOverwrite` is also on.
- **Both worldservers must be running**, since both commands go through a
  console. The panel says which one is not.
- **A character that is online is refused.** A dump is taken from the database,
  so anything not yet saved would be missing from the copy. Log it out, or run
  `saveall` on the source console, first.
- **The account defaults to the one that already owns the character**, and can
  be changed. Accounts live in the shared auth database, so the same login
  owns the copy on the target realm — but that account may be full there
  (playerbots fill accounts to the cap), so the panel lets you name another
  one. The listing resolves account names through the login credentials,
  because the characters account cannot read `acore_auth`.
- **The name is not kept unless you ask for it.** This surprised me, so it is
  worth stating plainly: `pdump load` uses the name you pass only when that
  name is free on the target. With no name, or a name already taken, the
  loader clears it and builds one from the dumped name plus the copy's new
  guid in hex — `Pobas` became `Pobas5DD` — and sets `at_login = 1` so the
  player must rename at first login. Nothing fails; you simply get a
  different name. The panel says so before you copy, and afterwards reports
  the name the server actually created rather than the one you asked for.
- **A full account is caught before the dump is written.** PlayerDump refuses
  a load once the destination account holds ten characters on that realm, and
  that ten is hardcoded in the core rather than read from
  `CharactersPerRealm`:

  ```cpp
  // PlayerDump.cpp
  uint32 charcount = AccountMgr::GetCharactersCount(account);
  if (charcount >= 10)
      return DUMP_TOO_MANY_CHARS;
  ```

  So the panel counts against the same number, shows `holds N of 10` beside
  the account field, and refuses early instead of writing a dump the target
  would reject.
- **Differing world databases are a warning, not a block.** If the two installs
  do not share a world database — vanilla and a playerbots fork, say — items,
  quests or spells the target's content does not define will not resolve. The
  copy still runs.
- **A dump that failed to load is kept** where it was written, so it can be
  looked at or loaded by hand. One that loaded is deleted from both installs.

The one database read in all of this is the listing itself — a `SELECT` of the
first 500 characters, so one can be picked from a list instead of typed from
memory. Nothing in the copy path writes to a database.

## Exporting and importing a realm's databases

Two different things travel under the word "export", and they are separate
tabs on purpose:

| | Realms → Overview | Realms → **Data** |
|---|---|---|
| carries | the *recipe* — repo, branch, modules, ports, DataDir | the *contents* — characters, world, module tables |
| size | a few KB of JSON | as big as the databases are |
| file | `<instance>.acbuild.json` | `<instance>-<stamp>.acbuild-data.tar` |

A data bundle is one uncompressed tar holding a manifest and one gzipped dump
per database:

```
azbotstest-20260904-172801.acbuild-data.tar
  manifest.json          source host, instance, realm, core revision, checksums
  characters.sql.gz
  world.sql.gz
  playerbots.sql.gz
```

Tar so it is a single file to move and can be read a member at a time; the
members are already gzipped, so the tar itself is not compressed twice.

### The dumps name no database

This is the property the whole feature rests on. `mysqldump` is given a bare
database name rather than `--databases`, so the SQL contains no
`CREATE DATABASE` and no `USE`:

```
$ tar -xOf bundle.tar characters.sql.gz | gunzip | grep -ciE '^(CREATE DATABASE|USE )'
0
```

acbuild names databases per install — `acore_characters_azbotstest` — so a
dump that pinned its own name could only ever be restored onto the machine it
came from. Without it, the same bundle restores into
`acore_characters_azbotsprod`, or onto another acbuild server entirely, and
the panel shows the mapping before it runs:

```
    characters   acore_characters_azbotstest -> acore_characters_azbotsprod
```

(The module bug in `mod-playerbots-world-pvp` that this repo carries a fix for
was exactly the opposite mistake: `USE azc_world_ashbringer;` at the top of a
migration, which is fatal on any server that does not happen to use that name.)

### Exporting

The components offered are the same databases a wipe would drop — which is the
definition of "this realm's data": its characters database, its world
database, and whatever pools its modules add (`playerbots`). The shared auth
database is listed too but never selected by default, because it holds every
realm's accounts.

Nothing is written uncompressed. mysqldump's stdout is gzipped as it arrives,
so a 300 MB world database costs its compressed size in temporary space and
nothing more:

```
    59.3 MiB of SQL -> 17.6 MiB gzipped (30%)
```

`--single-transaction` means the dump is a consistent snapshot even while the
realm is running; the panel says so, and points out that play *after* the dump
starts is not in it.

### Importing

A restore is destructive, so it behaves like the wipe does: it wants the
installation's own name typed as confirmation, and it refuses to run while the
realm's worldserver is up — a restore underneath a live server leaves it
serving caches of rows that no longer exist.

Before anything is touched, every component's checksum is verified against the
manifest:

```
STEP: check the bundle before touching anything
    characters.sql.gz: 949.3 KiB checksum ok
```

That ordering matters. Checking only as the SQL is applied would mean a
damaged bundle is detected *after* half of it has landed in the database.

Then, unless told otherwise:

- **the current contents are dumped first**, gzipped into `db-dumps/` as
  `<database>.<stamp>.prerestore.sql.gz`
- **the existing tables are dropped** — the tables, not the database, because
  the per-pool grants are attached to the database name and dropping it would
  take them with it. Turn this off to leave tables the bundle does not contain
  in place, which is what you want when this realm runs a module the source
  did not.

Restoring the auth database is possible and loudly warned about: it is shared,
so it replaces every realm's accounts and the realm list, not just this one's.

**Version drift is a note, not a blocker.** The restored data brings the
source's `updates` table with it, so on the next start the updater applies
whatever this install has that the source did not. That direction works;
restoring newer data onto an older core does not, and the panel says which way
it is looking at:

```
NOTE: this install is on core 47960183b, the bundle came from 413bea61a.
```

### Moving a bundle between servers

Download it from the Data tab, then upload it on the other acbuild — or just
drop the file into that server's `imports/`, which the tab reads as well as
its own `data-exports/`. An upload is refused unless the name ends in
`.acbuild-data.tar` **and** a manifest can be read out of it, and it is written
to a `.part` file that is only renamed into place once that check passes, so a
half-finished or wrong upload never appears as a restorable bundle. Bundles are
addressed by file name within those two folders only — a name that tries to
climb out (`../instances.json`) does not resolve.

### Checking the frontend without a JS engine

acbuild needs no node, deno or quickjs, which also means a server running it
may have no JS engine at all, so `static/app.js` cannot be parsed before it is
served. That matters more than it
sounds: the file is one 3,700-line SPA, and appending a `const` whose name is
already taken at top level is a `SyntaxError` that stops the **entire** file
from running. The page then renders nothing, which looks exactly like the
server being down.

`python3 tools/jscheck.py` covers the mistakes that actually happen when
appending to it:

- unbalanced brackets
- a top-level name declared twice (the failure above)
- a call to something nothing declares - a rename that missed a reference

Run it after every edit to `static/app.js`. It is not a parser and will not
catch a genuine type error, but it catches the class of bug that takes the
whole panel down.

### The address a realm advertises is not the address it binds

The worldserver listens on `0.0.0.0`, so it starts perfectly while handing
clients an address that leads nowhere. `realmlist.address` /
`realmlist.localAddress` are what the authserver gives the client after login,
and nothing validates them. The symptom is precise and misleading: the client
logs in, the realm list appears, the realm looks online, and connecting to it
hangs — because the client is dialling a machine that is not there.

A DHCP lease moving is enough to cause it. In the case that prompted the check,
the host moved from `192.168.1.210` to `192.168.1.126` and every realm kept
advertising the old one.

The Realms view now checks this. Every realm's advertised address is compared
against the addresses this host actually answers on (`ip -4 -o addr show`), and
a mismatch is raised as a conflict:

```
realm 3 (azbotstest) advertises address 192.168.1.210, which is not an address
this host has (127.0.0.1, 192.168.1.126). Clients will log in, see the realm,
and fail to connect to it.
```

`127.0.0.1` is warned about separately — it is a local address, so a naive
check passes it, but it only reaches a client running on the server itself.
That matters because `127.0.0.1` is acbuild's own fallback when no
`realm_address` is set. Hostnames are left alone: they resolve wherever the
client resolves them.

### Local and outside clients get different addresses

`realmlist` carries two of them, and they are not interchangeable
(`Realm::GetAddressForClient`):

```cpp
if (clientAddr.is_v4() && IsInNetwork(LocalAddress, LocalSubnetMask, clientAddr))
    realmIp = *LocalAddress;      // same subnet as the server
else
    realmIp = *ExternalAddress;   // everyone else, including the internet
```

So `localAddress` is the LAN one and `address` is what anybody outside that
subnet is handed. Putting the LAN address in both is the second way to produce
a client that logs in and then stalls at the realm list — this time only for
players coming from the internet, while everyone on the LAN is fine:

```
realm 3 (azbotstest) uses the same private address 192.168.1.126 for both local
and outside clients, so anyone connecting over the internet is handed an
address that cannot be routed to.
```

A public address or hostname in `address` is expected and is never warned
about; a **private** one that is not this host's is.

Outside players also need the worldserver port forwarded, not just 3724. A
quick check from the server itself, if the router does hairpin NAT:

```
$ timeout 4 bash -c 'cat </dev/null >/dev/tcp/<public-ip>/8087' && echo forwarded
```

### The config is not what the authserver reads

`realmlist` is, and nothing writes it until **Register realms** runs. A config
that is correct but unregistered looks right in every view and still strands
players, so the Realms view compares the two and says so:

```
realm 3 (azbotstest) is registered with address '192.168.1.126' -> '203.0.113.10'
- the authserver serves the table, not the config, so run Register realms to apply it
```

A realm missing from `realmlist` entirely is called out the same way.

The address can be set globally as `realm_address` **and** per realm as
`realm.address` / `realm.local_address`, and the per-realm value wins — so
changing only the global one silently does nothing if the realms pin their own.
Both are editable under Config. After changing it, run **Register realms**; the
authserver re-reads `realmlist` every `RealmsStateUpdateDelay` seconds (20 by
default) and `RealmList::UpdateRealm` replaces the address in place, so no
restart is needed.

## The MOTD, and what the modules let players do

**Realms → MOTD** edits the message every player sees as they log in, per realm,
with a preview and a generated list of the commands the installed modules
actually give players.

### Where it lives

Not in a config file. The MOTD is a row in the **auth** database's `motd`
table, keyed by `realmid`, and the query behind it is:

```sql
SELECT text FROM motd WHERE realmid = ? OR realmid = -1 ORDER BY realmid DESC
```

So realm -1 is the default every realm falls back to, and a realm's own row
wins. The panel shows which of the two a realm is currently serving, and says
so when a realm has no row of its own yet.

`@` separates the lines the client renders (`Acore::Tokenize(motd, '@')`), so
the editor works in real lines and joins them on save. Colour is the client's
own escape, `|cffffd000text|r`, and the preview renders it against a dark chat
frame so it can be judged before everyone sees it.

### Writing goes through the server

`server set motd <realmId> <locale> <text>` does the `REPLACE INTO motd`
itself, so acbuild never writes the table — same rule as accounts and character
copies. Reading is a plain `SELECT`.

**The useful part, and its trap.** That command takes an explicit realm id and
writes to the *shared* auth database, so any running worldserver can set any
realm's MOTD — including one whose own server is down. But the handler then
does this unconditionally:

```cpp
LoginDatabase.CommitTransaction(trans);
sMotdMgr->SetMotd(strMotd, localeConstant);   // regardless of which realm was written
```

A borrowed server would therefore start serving the *other* realm's text until
it restarted. So when acbuild borrows a console it follows up with
`reload motd`, which re-reads that server's own row and puts its MOTD back. The
panel says which console it used and why, and that the target realm picks the
new text up when it next starts.

With no worldserver running at all there is nothing to borrow, and the panel
says so rather than falling back to writing the table.

### Which commands players can actually use

`modcommands.py` reads the module sources, because nothing else knows. The
`command` table in the world database carries help text and a legacy `security`
column that the modern command system does not consult — on this install it has
**zero** rows with `security = 0`, while the modules do in fact give players
twelve commands. The security level in the C++ registration is what governs, so
that is what gets parsed:

```cpp
static ChatCommandTable t = { { "info", HandleInfo, SEC_PLAYER, Console::No } };
ChatCommandBuilder village("village", fn, SEC_PLAYER, Console::No);
```

Both shapes are in use across the modules here, and nested tables are followed
so a command comes out with its full path (`playerbots account link`). On
azbotstest that finds 12 player, 23 gamemaster and 4 administrator commands.
**Insert player commands** drops a generated draft into the editor, listing only
what a plain player may run, grouped by module — a starting point to edit, not a
finished notice.

## Modules that keep their own schema

`mod-playerbots` adds a database through a `*DatabaseInfo` line, which the
realm layout understands and grants per install. `mod-guild-village` does
something different and worth recognising: it keeps its tables in a **separate
schema on the world connection**, named by its own setting.

```ini
GuildVillage.Database.Name = customs
GuildVillage.Database.AutoCreate = 1
```

Nothing in acbuild's realm layout knows about that schema, and the world
account is granted only its own world database, so the module cannot create it
and cannot use it. The failure is loud but misleading — hundreds of

```
[1142] SELECT command denied to user 'world_test'@'localhost' for table 'gv_guild'
```

with one line much earlier explaining why:

```
[customs] Failed to create database schema 'customs'.
```

`AutoCreate` cannot help: creating a schema needs a privilege the per-pool
account does not have, and should not be given.

**The schema has to be per realm.** Left at the default, every realm on the box
shares one `customs`, so two realms would share one set of guild villages. The
name is a per-install conf value, so give each realm its own and grant that
realm's world account on it:

```sql
CREATE DATABASE IF NOT EXISTS `acore_customs_azbotstest`
  DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
GRANT ALL PRIVILEGES ON `acore_customs_azbotstest`.* TO 'world_test'@'localhost';
```

then set `GuildVillage.Database.Name` to match in the Conf editor. The module
brings up its own 26 tables on the next start.

Doing that exposed a second problem in the module, fixed in
[PR #7](https://github.com/Old-Man-Warcraft/mod-guild-village/pull/7): its
shipped SQL hardcodes `customs`, so the setting only worked at its default —
qualified statements went to a schema the account could not touch, while one
unqualified statement created `gv_loot` in the *world* database instead.

A third hardcoded name in the same module has *not* been fixed:
`base/023_gv_expedition_member_watch.sql` seeds join times with

```sql
FROM `acore_characters`.`guild_member` gm
```

which names the stock characters database. That statement runs on the world
connection, so on a multi-realm box it is denied (the world account has no
rights there) and, on a box where it were permitted, it would read *another
realm's* characters. It is a one-time seed of an otherwise empty table, so the
failure is a single logged error and nothing more, but it means the seed never
happens. Fixing it properly means doing that seed in C++ through
`CharacterDatabase` rather than in SQL run on the world connection.

**A related trap in that module worth knowing about**: its updater calls
`MarkApplied` unconditionally after an asynchronous `DirectExecute`, so files
whose statements all failed are still recorded in `gv_updates` as applied and
never retried. A transient permission problem therefore becomes a permanently
half-installed schema — the tables are missing and the updater believes it is
finished. Clearing the bogus rows from `gv_updates` is what makes it try again.

## Matching versions between environments

Two installs drift. A module gets pulled on the testbed, prod is rebuilt a week
later off whatever `HEAD` happened to be, and a bug you fixed on one is still
live on the other. The **Versions** button reads the commit every repository is
on and pulls the other environment to the same ones, so what you tested is what
you build.

It is only hashes. Nothing is moved until you press the button, and the build
steps already knew how to take an exact commit — `ref` for the core and
`module_refs` per module — so matching is just a pull carrying those.

### The flow

1. Pick a **source** — another installation (read live) or a saved set — and a
   **target**, then Compare.
2. The table shows every repository with what the target is on, what the source
   is on, and one of: `same`, `differs`, `missing`, `extra`, `no commit`.
3. **Pull *target* to match** submits a normal pull job carrying the pinned
   commits. Build and install separately when you are happy with it.

### What it does not touch

- **`extra`** — a module on the target that the source does not have is left
  alone, not deleted. `mod-ollama-chat` on prod but not test stays put.
- **`no commit`** — a module copied in by hand rather than cloned has no commit
  to match, so the target keeps whatever it has. Worth knowing this is how you
  find out: `mod-multibot-bridge` turned out to be a plain directory on test
  and a real checkout on prod.
- **`missing`** — a module the source has and the target does not is cloned
  during the pull, but only if a repo url is recorded; otherwise it is raised as
  a blocker rather than silently skipped.

### Saved version sets

Capture an install's commits under a name and they are kept in
`version-sets/<name>.versions.json`. That gives you a known-good combination to
come back to — match prod to *that* rather than to whatever the testbed happens
to be on today. Names are sanitised to a plain filename, so a set called
`../../etc/evil` lands as `evil.versions.json` inside the folder.

### Matching leaves repositories detached

Checking out an exact commit means detached HEAD rather than a branch. That is
what a pin is, and it dovetails with how pull treats an undeclared module: a
later plain pull sees a detached HEAD and leaves it alone instead of moving it
on. To go back to following a branch, declare one or check it out.

## When a worldserver crashes

acbuild records the exit code, so `-11` is a SIGSEGV and `-9` an OOM kill —
worth checking first, because they mean completely different things.

By default a crash leaves **nothing** to work with. AzerothCore has no Linux
crash handler (`WITH_COREDEBUG=OFF`, no SIGSEGV handler), the soft
`RLIMIT_CORE` is 0 so no core is written, and `kernel.core_pattern` pipes to
apport, which discards cores from binaries that came from no package. The
Server.log appender also truncates on every start (mode `w`), so restarting
destroys the evidence — acbuild copies the logs aside into `logs/crashes/`.

### Running under gdb

Turn it on per installation — **Config → Installations → Run servers under
gdb** — and acbuild starts that install's servers the way AzerothCore's own
startup-scripts do:

```
gdb -x <script> --batch --args <binary> -c <conf>
```

The script's commands after `run` execute only when the program stops, which
in batch mode means it died on a signal, so a crash writes a fully symbolised
`logs/crashes/gdb-<timestamp>.txt` — 180 frames across 46 threads in testing,
with `file:line` throughout, because the build is `RelWithDebInfo`. No root,
no `core_pattern`, nothing to install beyond gdb.

Two details make it work with the rest of the panel:

- **`--args` is deliberate.** It puts the binary and `-c <conf>` into *gdb's*
  argv, so adoption, liveness and stray detection — all of which recognise a
  server by its command line — keep working untouched.
- **Stopping goes through the console, not a signal.** gdb is the tracer and
  swallows SIGTERM; `handle SIGTERM nostop noprint pass` did not get it
  through in testing, and the server simply never shut down. Under gdb acbuild
  sends `server shutdown 1` instead, which is the server's own graceful path
  and saves every online player. Verified: pools close cleanly and the service
  returns to `stopped`. Outside gdb the signal path is unchanged.

A third detail, learned the hard way: **the pid acbuild tracks under gdb is
gdb's**, and the server underneath is a separate process that still carries the
binary and `-c <conf>` on its command line. Stray detection therefore reported
the very process acbuild had started as an unaccounted-for worldserver:

```
Another worldserver process is running outside acbuild (pid 1550899).
```

`services.owned_pids()` now returns both pids for a service, and the stray
sweep excludes both. The check itself is unchanged — excluding only gdb's pid
still finds the inferior, so nothing has been blinded.

The cost is that gdb sits in front of the process, so leave it off unless you
are chasing something.

## When a module will not build

Two failures worth recognising, both seen with third-party playerbots modules
and neither caused by acbuild:

**A header that is not found, though it is right there.**

```
mod_playerbot_world_pvp.cpp:48:10: fatal error: 'BotActivityRegistry.h' file not found
```

The file on disk was `src/Botactivityregistry.h`. The include and the filename
differ in case, which works on Windows and macOS and fails on ext4. Fixing it
upstream is a rename; locally a symlink beside the real file resolves it and,
being untracked, survives pulls without blocking them. clang names the problem
exactly: `non-portable path to file ... differs in case from file name on disk`.

**An undefined loader symbol.**

```
undefined reference to `Addmod_playerbots_world_pvpScripts()'
```

AzerothCore builds that symbol from the module's **directory name**
(`modules/CMakeLists.txt`: *"Determine the loader function
Add##${NameOfDirectory}##Scripts()"*). The module defined
`Addmod_playerbot_world_pvpScripts` — singular — because its code is written for
a directory called `mod-playerbot-world-pvp`, while its repository is named
`mod-playerbots-world-pvp`. A default clone therefore lands in a directory that
does not match its own code.

The fix is to use the directory the code expects. Declare the module under that
name in `instances.json` and keep the repository URL as it is — the panel clones
`repo` into `modules/<name>`, so the two do not have to agree:

```json
{ "name": "mod-playerbot-world-pvp",
  "repo": "https://github.com/TopHatMan/mod-playerbots-world-pvp.git",
  "branch": "main" }
```

Re-run **Configure** after any such rename: the loader is generated at configure
time, so `make` alone will keep linking against the old symbol.

## Modules that add a database

A fork can add database pools of its own. `mod-playerbots` adds a fourth:
`DATABASE_PLAYERBOTS = 8` in its core, a `PlayerbotsDatabaseInfo` connection in
the module's own config file, and its own SQL tree.

acbuild reads the `DATABASE_*` enum out of **each install's own source tree**
rather than assuming the core's three, and finds each pool's connection option
by scanning that install's config files. So:

| | vanilla | playerbots installs |
|---|---|---|
| `Updates.EnableDatabases` (worldserver) | 6 | **14** |
| dbimport on the auth owner | 7 | 15 |
| databases per realm | world, characters | world, characters, **playerbots** |

Writing 6 on a playerbots build looks harmless and quietly stops that database
ever being created — which is exactly how it failed here.

The module's database is named per install (`acore_playerbots_<id>`), not the
`acore_playerbots` the module's own docs use. That single fixed name is right
for one server; with two playerbots realms on one MySQL it would mean the two
sharing one set of bot data. Set `realm.extra_dbs.playerbots` to override it.

The pool inherits that install's characters account unless given its own under
Config → Database, and the connection option is written into the module's file
(`modules/playerbots.conf`) as well as `dbimport.conf`, which needs it to open
the pool.

### MySQL tuning for playerbots

Not something acbuild changes — it needs root and affects the whole server —
but the module's documentation recommends, in `my.cnf`:

```
[mysqld]
skip-log-bin                    # 75-90% fewer disk writes; safe without replication
innodb_buffer_pool_size = 4G    # about half of system RAM
innodb_io_capacity = 500
innodb_io_capacity_max = 2500
transaction_isolation = READ-COMMITTED
```

## Traps this encodes

These are the ones that have actually bitten a running setup:

- `CMAKE_INSTALL_PREFIX` is always `<source>/env/dist`. The Docker default
  `/env/dist` fails at install time with *"file cannot create directory"* and
  bakes the wrong `_CONF_DIR` into the binaries. `instances.json` is validated
  on load: build dir and install prefix must live inside that instance's own
  source tree, so a typo can never point the wipe step at another install.
- Install is `make install`, never `make -jN install` — the parallel form races
  on RPATH rewriting and dies with *"RPATH_CHANGE could not write new RPATH"*.
- Configuring a build dir that was set up for a different source tree is
  refused instead of silently building the wrong install.
- After `make install`, any `*.conf.dist` without a matching `*.conf` is copied
  once. Existing configs are never overwritten.
- Running as root is refused: it would leave root-owned files in the build and
  install trees.
- `Updates.EnableDatabases` is a bitmask (1 auth, 2 characters, 4 world) that
  gates the updater per pool. Two processes migrating the shared auth database
  race, so exactly one install keeps bit 1 and every worldserver gets 6.
  `dbimport.conf` ships as 7 and is set to 6 on every install except the auth
  owner.
- `RealmID` must equal the `realmlist.id` the client selected. The worldserver
  looks itself up with `WHERE id = {}` and drops the session on a mismatch —
  which presents as "stuck at Logging in to game server", not as an error.
- The realmlist row must exist *before* a worldserver's first start.
  `LoadRealmInfo()` returns a bool that its call site ignores, so a missing row
  boots the server with an empty realm name and unresolved addresses instead of
  failing cleanly. Realm rows are refused rather than half-written when the
  layout has conflicts.
- `DataDir` is always written absolute. It defaults to `"."` — resolved against
  the process working directory — and cannot be corrected by a config reload,
  so a service started from the wrong cwd silently loads another realm's data.
- **A password is quoted in the MySQL option file acbuild writes.** An
  unquoted value stops at the first `#` — it starts a comment — and also loses
  surrounding whitespace, so a password like `aa#bb` silently becomes `aa`. The
  only symptom is an access-denied error indistinguishable from a wrong
  password. Backslash and double-quote are escaped for the same reason.
- Realm name, world DB, characters DB, DataDir, realm id and all three ports
  are checked for collisions across every realm before anything is written.
  Each one breaks a multi-realm setup silently rather than loudly.

## API

| method | path | purpose |
|---|---|---|
| `GET`  | `/api/state` | instances, versions, build/install state, job list |
| `POST` | `/api/jobs` | `{instance, steps[], ref, module_refs{}, discard_local, jobs}`; `charcopy` also takes `{character, target_instance, new_name, account}`; `dataexport` takes `{components[]}` and `dataimport` `{bundle, components[], confirm, skip_backup, keep_extra_tables}` |
| `GET`  | `/api/jobs/<id>?from=N` | job summary + log slice |
| `GET`  | `/api/jobs/<id>/events?from=N` | SSE log stream |
| `GET`  | `/api/jobs/<id>/raw` | full log as text |
| `POST` | `/api/jobs/<id>/cancel` | SIGTERM then SIGKILL the process group |
| `POST` | `/api/instances/<id>/fetch` | `git fetch` only |
| `GET`  | `/api/config` | current config, parse/validation errors, backup list |
| `POST` | `/api/config` | `{text}` or `{config}` — validate, back up, atomic write |
| `POST` | `/api/config/probe` | `{path}` — read a tree's remote, branch and modules |
| `POST` | `/api/config/probe-remote` | `{url}` — a git url's branches and default branch |
| `POST` | `/api/config/probe-target` | `{path}` — is this usable as a new source tree |
| `POST` | `/api/config/restore` | `{name}` — restore one backup |
| `GET`  | `/api/realms` | the realm layout, pending conf changes and SQL (reads only) |
| `GET`/`POST` | `/api/secrets` | credential status; store or clear per-pool and per-install passwords |
| `POST` | `/api/config/autoname` | preview (or `{apply:true}`) collision-free database names |
| `POST` | `/api/modules/preview` | `{instance, name}` — size, git state, what would be lost |
| `POST` | `/api/modules/delete` | `{instance, name, confirm, remove_declaration?, force?}` |
| `POST` | `/api/db/test` | check both accounts, report what each can do |
| `POST` | `/api/realms/reset-flags` | clear a realm stuck at flag 3 |
| `POST` | `/api/realms/wipe-preview` | `{instance, include_auth?}` — what a wipe would drop, with sizes |
| `GET`  | `/api/realms/export` | `?instance=&download=1` — portable realm bundle |
| `POST` | `/api/realms/import/preview` | `{bundle, id, source}` — adjustments and blockers |
| `POST` | `/api/realms/import` | same body — writes the installation and stashes its settings |
| `GET`  | `/api/services` | server state, pid, uptime, memory, port, logs, strays |
| `GET`  | `/api/conf/files` | every editable .conf per install |
| `GET`  | `/api/conf` | `?instance=&file=` — parsed options, docs, types, version drift |
| `POST` | `/api/conf` | `{instance, file, changes}` — write only the changed lines |
| `POST` | `/api/conf/sync` | preview (or `{apply:true}`) a rebuild from the shipped .dist |
| `POST` | `/api/conf/copy` | `{from, to, file, only?, apply?}` — copy settings between installs |
| `GET`  | `/api/clientdata` | per-install DataDir state, installed version, free space |
| `GET`  | `/api/clientdata/releases` | release list (cached 1h; `?refresh=1` to force) |
| `POST` | `/api/services/<key>/start\|stop\|restart` | process control (`key` is `<install>-auth` or `<install>-world`) |
| `GET`  | `/api/console` | `?instance=&from=` — console scrollback, or new output since a cursor |
| `POST` | `/api/console` | `{instance, command}` — run one command, return the reply |
| `POST` | `/api/accounts` | `{instance, username, password, gmlevel, realm_id}` |
| `POST` | `/api/characters` | `{instance}` — the realm's characters, for the copy picker |
| `POST` | `/api/characters/slots` | `{instance, account}` — how many characters that account holds on that realm |
| `GET`  | `/api/data` | `?instance=` — the realm's databases with sizes, plus the bundles on disk |
| `GET`  | `/api/data/download` | `?name=` — stream one bundle |
| `POST` | `/api/data/upload` | `?name=` with the tar as the body — lands in `imports/` |
| `POST` | `/api/data/import/preview` | `{instance, bundle}` — the mapping, blockers and version drift |
| `POST` | `/api/data/delete` | `{name}` — remove a bundle |
| `GET`  | `/api/versions` | `?instance=` — the commits an install is on, plus the saved sets |
| `POST` | `/api/versions/capture` | `{instance, name}` — save those commits as a named set |
| `POST` | `/api/versions/compare` | `{from_instance｜from_set, to}` — per-repo diff and a ready-made pull plan |
| `POST` | `/api/versions/delete` | `{name}` — remove a saved set |
| `GET`  | `/api/motd` | `?instance=` — the realm's MOTD, the shared default behind it, and its lines |
| `POST` | `/api/motd` | `{instance, text}` — set it through a running server's `server set motd` |
| `GET`  | `/api/motd/commands` | `?instance=` — every command the modules add, by security level, plus a draft MOTD |
| `POST` | `/api/accounts/gmlevel` | `{instance, username, gmlevel, realm_id}` |
| `POST` | `/api/accounts/info` | `{instance, username}` — the server's `account info` |
| `GET`  | `/api/services` | …plus a `portal` field: the Portal card's state (configured, reachable, open, pending, worlds running) |
| `GET`  | `/api/portal` | whether the portal is open, its health, every game account with its state, the last 50 console actions and 30 donations |
| `POST` | `/api/portal/enable` | register every existing game account (bots skipped) and open the portal; once |
| `POST` | `/api/portal/exempt` | `{id, exempt}` — mark a game account exempt (left alone by the portal) or not, then reconcile |
| `POST` | `/api/portal/force` | `{id, mode}` — `force_inactive` deactivates the account, `none` reactivates it (`force_active` is accepted and means the same as `none`), then reconcile |
| `POST` | `/api/portal/link` | `{id, email\|null}` — link a game account to a portal account, or unlink |
| `POST` | `/api/portal/retry` | `{action_id}` — queue a failed console action again |
| `POST` | `/api/portal/reconcile` | ask the portal's worker for a full reconciliation now |
| `POST` | `/api/portal/reset-email` | `{email}` — have the portal mail that account a password reset link |

## License

acbuild is free software under the [GNU Affero General Public License v3.0](LICENSE).
The files in `patches/` are changes to AzerothCore and its modules, which are
under the same license. `portal/static/vendor/` holds three.js (MIT, see the
notice in that folder), and `portal/data/common-passwords.txt` comes from
SecLists (MIT).
