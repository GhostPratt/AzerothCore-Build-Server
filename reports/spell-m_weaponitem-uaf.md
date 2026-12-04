# Use-after-free: `Spell::m_weaponItem` dangles into weapon-skill update

**Status:** diagnosed, unfixed. Not filed upstream.
**Found:** 2026-09-29 on azbotsprod (gamehost).
**Severity:** hard crash, worldserver SIGSEGV. Observed roughly every 3 days under load.
**Upstream fix already exists, unmerged:** [azerothcore#23166](https://github.com/azerothcore/azerothcore-wotlk/pull/23166).

---

## 1. Summary

`Spell` caches a bare `Item*` (`m_weaponItem`) at cast-check time and hands it to
`Player::UpdateCombatSkills()` during proc handling. Anything that destroys the
player's equipped weapon between those two points leaves the pointer dangling, and
the weapon-skill update dereferences it.

The window is not small in practice, because `Spell::DoAllEffectOnTarget()` runs the
spell's damage — including the target's death and every script hook that fires from
it — *before* it runs the procs that consume `m_weaponItem`.

This is upstream AzerothCore code. It is present on current master (`5c87f70`,
2026-09-23) and dates to #7135 (2021) / the QAston proc system #11079 (2022).

## 2. Environment

| | |
|---|---|
| realm | azbotsprod |
| core | `mod-playerbots/azerothcore-wotlk` @ `7f12e89ee` (branch `Playerbot`) |
| local core changes | `SmartScript.cpp` (inverted-timer diagnostic), `Player.cpp` (PR #27777 patch) — neither related |
| mod-playerbots | `7bae1b5c` |
| compiler | g++ 15.2.0 (Ubuntu 15.2.0-16ubuntu1) |
| binary built | 2026-09-26 13:44:30 |
| started / crashed | 2026-09-26 13:53:18 → **2026-09-29 20:32:14** (78 h 38 m) |
| load | ~500 playerbots, `MapUpdate.Threads = 1` |
| capture | `env/dist/logs/crashes/gdb-2026-09-26-13-53-18.txt` |

## 3. Crash evidence

```
Thread 8 "worldserver" received signal SIGSEGV, Segmentation fault.

#0  Object::GetUInt32Value (this=0x7fff22f1ac00, index=61)   Object.cpp:306
#1  Item::IsBroken (this=0x7fff22f1ac00)                     Item.h:257
#2  Player::UpdateWeaponSkill (this=0x7fff46fcbec0, victim=0x7ffe74974000,
        attType=BASE_ATTACK, item=0x7fff22f1ac00)            PlayerUpdates.cpp:1024
#3  Player::UpdateCombatSkills (..., item=0x7fff22f1ac00)    PlayerUpdates.cpp:1103
#4  Unit::ProcSkillsAndReactives (isVictim=false, procFlag=4194320,
        procExtra=8388609, attType=BASE_ATTACK,
        procSpell=0x7ffec9314000, procPhase=2)               Unit.cpp:12350
#5  Unit::ProcSkillsAndAuras (actor=0x7fff46fcbec0, victim=0x7ffe74974000)  Unit.cpp:6530
#6  Spell::DoAllEffectOnTarget (this=0x7ffec9314000)         Spell.cpp:2966
#7  Spell::handle_immediate                                  Spell.cpp:4268
#8  Spell::_cast (skipCheck=true)                            Spell.cpp:4155
#9  Spell::cast (skipCheck=true)                             Spell.cpp:3905
#10 Spell::prepare                                           Spell.cpp:3752
#11 AuraEffect::HandlePeriodicTriggerSpellAuraTick           SpellAuraEffects.cpp:6242
#12 AuraEffect::PeriodicTick → AuraEffect::Update → Aura::UpdateOwner
#15 Unit::_UpdateSpells → Unit::Update → Player::Update → Map::Update
    → MapUpdateRequest::call → MapUpdater::WorkerThread
```

Line numbers are from the fork. On upstream master: `Unit.cpp:12358`,
`Spell.cpp:8054`, `Spell.h:537`; `PlayerUpdates.cpp:1024` and `Item.h:257` match.

### It is a freed `Item`, not a wild pointer

`index = 61` = `OBJECT_END(6) + 0x37` = **`ITEM_FIELD_MAXDURABILITY`**, the *first* of
the two reads in `IsBroken()`. `Object::GetUInt32Value` asserts
`index < m_valuesCount` on the line above and that assert **passed** — so the object
header was still intact while `m_uint32Values` was gone. Classic freed-object
signature, same as the crash in PR #27777.

### Single-threaded

All 13 other threads were parked in `__syscall_cancel_arch`, and the realm runs
`MapUpdate.Threads = 1`. Not a race.

### Decoded proc state

| field | value | meaning |
|---|---|---|
| `procFlag` (attacker) | `0x400010` | `PROC_FLAG_DONE_SPELL_MELEE_DMG_CLASS \| PROC_FLAG_DONE_MAINHAND_ATTACK` |
| `procVictim` | `0x100020` | `PROC_FLAG_TAKEN_SPELL_MELEE_DMG_CLASS \| PROC_FLAG_TAKEN_DAMAGE` |
| `procExtra` | `0x800001` | `PROC_EX_NORMAL_HIT \| PROC_EX_INTERNAL_CANT_PROC` |
| `procPhase` | `2` | `PROC_SPELL_PHASE_HIT` |

A melee-damage-class spell, mainhand, normal hit, hit phase — which is exactly the
gate at `Unit.cpp:12337`/`12348` that routes into `UpdateCombatSkills()`.

## 4. The defect

`Spell::CheckItems()` caches the weapon (upstream `Spell.cpp:8054`):

```cpp
m_weaponItem = unitCaster->ToPlayer()->GetWeaponForAttack(m_attackType, true);
```

and proc handling consumes it much later (upstream `Unit.cpp:12358`):

```cpp
ToPlayer()->UpdateCombatSkills(target, attType, isVictim,
                               procSpell ? procSpell->m_weaponItem : nullptr);
```

which reaches `UpdateWeaponSkill()` and dereferences it (`PlayerUpdates.cpp:1024`):

```cpp
if (item && item != tmpitem && !item->IsBroken())   // <-- UAF here
```

**The pointer was definitely valid when cached.** `GetWeaponForAttack(attType, true)`
dereferences the item twice on the way out — `item->GetTemplate()->Class` at
`PlayerStorage.cpp:515` and `item->IsBroken()` at 521 — so a stale equipment slot
would have crashed there instead.

**Nothing in `Spell` re-validates it.** Note the asymmetry: the class already keeps
`m_castItemGUID` alongside `m_CastItem` for exactly this hazard, but `m_weaponItem`
has no GUID companion.

## 5. What freed it (this server)

Verified call chain, all synchronous, all inside frame #6 (`DoAllEffectOnTarget`)
before the proc at `Spell.cpp:2966`:

```
Spell::DoAllEffectOnTarget
  └─ caster->DealSpellDamage()                          Spell.cpp:2956
       └─ Unit::DealDamage → Unit::Kill                 Unit.cpp:1246
            └─ player->RewardPlayerAndGroupAtKill()      Unit.cpp:13648
                 └─ KillRewarder → Player::GiveXP
                      └─ GiveLevel(level + 1)            Player.cpp:2469
                           └─ sScriptMgr->OnPlayerLevelChanged()   Player.cpp:2585
                                └─ [mod-playerbots] RandomBotLevelMgr::OnPlayerLevelChanged
                                     └─ ResetBot()                 RandomBotLevelMgr.cpp:829
                                          └─ PlayerbotFactory::Randomize(false)   :842
                                               └─ InitEquipment()
                                                    └─ bot->DestroyItem(INVENTORY_SLOT_BAG_0,
                                                         slot, true)   PlayerbotFactory.cpp:2386
                                                       ^ slot includes EQUIPMENT_SLOT_MAINHAND
```

`Player::DestroyItem` frees the `Item` immediately, so on return the spell's
`m_weaponItem` is dangling. Execution then continues to `ProcSkillsAndAuras` on the
same stack and reads it.

**Circumstantial confirmation.** The final 20 lines of `Playerbots.log` before the
process died are a complete `PlayerbotFactory::Randomize` run — `Initializing
equipmemt...` through `Initialization Done.` — immediately followed by:

```
[RandomBotLevelMgr] ResetBot: Bot 'Annel' - warrior at level 78 was reset to level 1.
[RandomBotLevelMgr] ComputeResetChance: For level 2 / 80 with scaling, computed chance = 0%
[RandomBotLevelMgr] OnPlayerLevelChanged: Bot 'Annel' at level 2 has reset chance 0%.
```

A **warrior** (mainhand weapon user) being re-geared via the level-change hook,
microseconds before a UAF on an equipped weapon. The log ends there because the
process died.

*Not proven:* the dump does not identify the crashing player, so I cannot show that
`0x7fff46fcbec0` is Annel. The mechanism above is verified to exist and to be
synchronous; this specific instance is inferred from adjacency.

## 6. Why this is an upstream bug, not a module bug

The destroyer here is a module. The defect is not:

1. **The same crash is reported without modules.** #23166 was hit on a different
   server while killing Kael'thas, and its author stated explicitly: *"The crash is
   unrelated to modules."*
2. **The hook is a documented extension point.** `OnPlayerLevelChanged` is core's own
   hook, fired synchronously from `GiveLevel`. Core cannot hold a raw `Item*` across
   a call that invokes arbitrary script hooks and then dereference it.
3. **Core itself destroys items on that path.** Quest turn-ins, durability, and loot
   handling all run inside kill processing.
4. **Core already solved this elsewhere.** `m_castItemGUID`, and the `GetItemByGuid()`
   re-resolution pattern.

## 7. Prior art: PR #23166 (closed, unmerged)

PkllonG, 2025-10-10 → closed 2025-11-29, labelled **"Ready to be Reviewed"**, branch
deleted. +17/−11 across 5 files. It did exactly the right thing:

- `Spell::m_weaponItem` (`Item*`) → `Spell::m_weaponItemGUID` (`ObjectGuid`)
- `Player::UpdateWeaponSkill` / `UpdateCombatSkills` take `ObjectGuid const&` instead of `Item*`
- `UpdateWeaponSkill` re-resolves with `GetItemByGuid()` and null-checks before use

Why it stalled — the only substantive review question was:

> **Nyeriah:** Do you have steps to reproduce the crash?
> **PkllonG:** I am unable to reproduce it. But if there is no PR, the server crashes
> once or twice every day.

The author opened with *"If anyone has a better approach, close this PR"*, nobody
proposed one, and it aged out.

## 8. Proposed fix

Revive #23166's approach. Reconstructing it (its branch is gone):

- `Spell.h:537` — replace `Item* m_weaponItem;` with `ObjectGuid m_weaponItemGUID;`
- `Spell.cpp:733` — initialise to `ObjectGuid::Empty`
- `Spell.cpp:8054` — store `weaponItem->GetGUID()`, else `ObjectGuid::Empty`
- `Unit.cpp:12358` — pass `procSpell->m_weaponItemGUID`
- `PlayerUpdates.cpp` — `UpdateWeaponSkill`/`UpdateCombatSkills` take `ObjectGuid const&`;
  re-resolve via `GetItemByGuid()` and skip if it returns `nullptr`

One deviation worth considering: add a `LOG_ERROR` when re-resolution fails, as in
PR #27777. #23166 fails silently, which is safe but means the destroying call is never
identified. A log line naming the player and the spell would have made this report
unnecessary.

Cost: `GetItemByGuid()` walks all inventory/bank/bag slots, but this only runs on a
successful skill-up roll (`roll_chance_f`), not per hit.

## 9. Reproduction

No reliable repro, same as #23166. What is needed is for a player's equipped weapon
to be destroyed during the damage/kill processing of a melee-damage-class spell that
they cast. Deterministic-ish recipe:

1. Write a test `PlayerScript` implementing `OnPlayerLevelChanged` that calls
   `player->DestroyItem(INVENTORY_SLOT_BAG_0, EQUIPMENT_SLOT_MAINHAND, true)`.
2. Melee a mob to exactly the XP needed to level with a melee-class ability
   (Heroic Strike, Sinister Strike) as the killing blow.
3. Expect SIGSEGV in `Item::IsBroken` via `UpdateWeaponSkill`.

That demonstrates the lifetime bug honestly without claiming the playerbots path is
the only trigger.

## 10. Frequency

azbotsprod, all on builds carrying the PR #27777 patch except the first:

| start → end | uptime | outcome |
|---|---|---|
| 09-20 19:46 → 09-22 10:12 | 38 h 26 m | SIGSEGV — `CastItemCombatSpell` UAF (pre-patch, → PR #27777) |
| 09-22 22:11 → 09-25 06:34 | 56 h 23 m | clean restart |
| 09-25 06:35 → 09-26 13:23 | 30 h 48 m | clean restart |
| 09-26 13:53 → 09-29 20:32 | 78 h 38 m | **SIGSEGV — this bug** |

166 h of patched uptime with no recurrence of the PR #27777 crash, and its guard has
never fired on either realm. azbotstest has been up ~167 h on the same build with no
crash of either kind.

## 11. Open questions

- Is `m_weaponItem` the only unguarded raw `Item*` held across spell execution? Worth
  auditing `Spell` and the proc system for siblings.
- `PlayerUpdates.cpp:1024` compares `item != tmpitem` — pointer identity between a
  possibly-stale cached pointer and a freshly fetched one. After the GUID conversion
  this becomes a GUID comparison, which is also more correct.
- #23166 leaves `ApplyEnchantment` and other in-loop callers untouched; unclear if any
  need the same treatment.
