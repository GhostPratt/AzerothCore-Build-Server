-- Kadiya's Bag of Fire: 36-slot general-purpose bag.
-- Built on unused stock item 965 (Deprecated Red Linen Sack) so the client, which takes
-- icons from its own Item.dbc, shows an icon without a client patch.
-- Also removes the earlier custom entry 90001, which had no icon for that reason.
-- Safe to re-run. item_template is read at worldserver start.
UPDATE `item_template` SET
  `name` = 'Kadiya''s Bag of Fire', `description` = '', `Quality` = 4, `ItemLevel` = 80,
  `RequiredLevel` = 0, `ContainerSlots` = 36, `bonding` = 0, `BuyPrice` = 0, `SellPrice` = 0,
  `Flags` = 0, `maxcount` = 0  -- stock row is flagged deprecated (unusable) and unique
WHERE `entry` = 965;
DELETE FROM `item_template_locale` WHERE `ID` = 965;
DELETE FROM `item_template` WHERE `entry` = 90001;
DELETE FROM `item_dbc` WHERE `ID` = 90001;
