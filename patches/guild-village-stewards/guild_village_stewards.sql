-- Village Steward Rowan (987454, mod-guild-village) beside the guild master in each
-- racial capital. Spots checked against the navmesh: flat, walkable, clear of other spawns.
-- Safe to re-run. Takes effect on the next worldserver start.
DELETE FROM `creature` WHERE `guid` BETWEEN 7990001 AND 7990008;
INSERT INTO `creature` (`guid`, `id`, `map`, `spawnMask`, `phaseMask`, `equipment_id`, `position_x`, `position_y`, `position_z`, `orientation`, `spawntimesecs`, `wander_distance`, `MovementType`, `Comment`) VALUES
(7990001, 987454, 0, 1, 1, 0, -8888.032, 613.271, 95.408, 3.52556, 300, 0, 0, 'Guild village steward - Stormwind'),
(7990002, 987454, 0, 1, 1, 0, -5019.144, -997.963, 504.016, 2.79253, 300, 0, 0, 'Guild village steward - Ironforge'),
(7990003, 987454, 1, 1, 1, 0, 10073.002, 2198.964, 1346.750, 1.83260, 300, 0, 0, 'Guild village steward - Darnassus'),
(7990004, 987454, 530, 1, 1, 0, -4096.403, -11624.487, -138.615, 4.22370, 300, 0, 0, 'Guild village steward - Exodar'),
(7990005, 987454, 1, 1, 1, 0, 1572.855, -4293.242, 26.333, 4.38078, 300, 0, 0, 'Guild village steward - Orgrimmar'),
(7990006, 987454, 1, 1, 1, 0, -1287.425, 126.194, 131.753, 6.05629, 300, 0, 0, 'Guild village steward - Thunder Bluff'),
(7990007, 987454, 0, 1, 1, 0, 1588.287, 204.029, -55.210, 1.72788, 300, 0, 0, 'Guild village steward - Undercity'),
(7990008, 987454, 530, 1, 1, 0, 9474.500, -7342.440, 16.233, 3.14159, 300, 0, 0, 'Guild village steward - Silvermoon');
