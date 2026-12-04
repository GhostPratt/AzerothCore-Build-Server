-- Take `.account password` away from players, so the portal is the only
-- place a game password can be set and its rules (portal/game.py) cannot be
-- bypassed from in game. Permission 225 lives in role 199 "Player Commands",
-- which every security level inherits, so this removes it from GMs too: an
-- administrator still has `account set password` (permission 229, role 196)
-- from the console or in game. Run against acore_auth, then `.reload rbac`
-- on each running worldserver; a session that was already logged in keeps
-- its cached permissions until it logs in again.
DELETE FROM rbac_linked_permissions WHERE id = 199 AND linkedId = 225;
