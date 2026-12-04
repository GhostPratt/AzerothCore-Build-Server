-- The player portal's own database (acore_site). Every statement is
-- idempotent: portal.py runs this file on every start. Nothing in here
-- touches acore_auth - the portal's own state lives on this side, and a
-- deactivation is a ban placed through the worldserver console.
--
-- A database created while game accounts needed a paid subscription still has
-- the columns game_account.subscription_id / subscription_status /
-- current_period_end / last_event_*, portal_account.paypal_payer_id and the
-- table payment_event. Nothing reads them any more; they can be dropped.

CREATE TABLE IF NOT EXISTS portal_setting (
  name  VARCHAR(64) NOT NULL PRIMARY KEY,
  value TEXT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
-- rows: schema_version, enforcement_enabled ('0'/'1'), enforcement_enabled_at,
--       reconcile_requested_at

CREATE TABLE IF NOT EXISTS portal_account (
  id                 INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  email              VARCHAR(255) NOT NULL UNIQUE,
  password_hash      VARCHAR(255) NOT NULL,
  email_verified_at  DATETIME NULL,
  created_at         DATETIME NOT NULL,
  last_login_at      DATETIME NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS portal_token (
  id                INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  portal_account_id INT UNSIGNED NOT NULL,
  kind              ENUM('verify','reset') NOT NULL,
  token_hash        CHAR(64) NOT NULL UNIQUE,
  expires_at        DATETIME NOT NULL,
  used_at           DATETIME NULL,
  created_at        DATETIME NOT NULL,
  INDEX (portal_account_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS portal_session (
  token_hash        CHAR(64) NOT NULL PRIMARY KEY,
  portal_account_id INT UNSIGNED NOT NULL,
  csrf_token        CHAR(32) NOT NULL,
  ip                VARCHAR(45) NOT NULL,
  created_at        DATETIME NOT NULL,
  expires_at        DATETIME NOT NULL,
  INDEX (portal_account_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS game_account (
  id                     INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  username               VARCHAR(32) NOT NULL UNIQUE,
  acore_account_id       INT UNSIGNED NULL UNIQUE,
  portal_account_id      INT UNSIGNED NULL,
  source                 ENUM('grandfathered','portal','claimed') NOT NULL,
  exempt                 TINYINT(1) NOT NULL DEFAULT 0,
  admin_override         ENUM('none','force_active','force_inactive') NOT NULL DEFAULT 'none',
  enforcement_state      ENUM('unknown','playable','marker_banned','moderation_banned') NOT NULL DEFAULT 'unknown',
  enforcement_checked_at DATETIME NULL,
  last_error             TEXT NULL,
  created_at             DATETIME NOT NULL,
  updated_at             DATETIME NOT NULL,
  INDEX (portal_account_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS console_action (
  id                INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  game_account_id   INT UNSIGNED NULL,
  portal_account_id INT UNSIGNED NULL,
  kind              ENUM('create','setpw','reconcile','reset_email','2fa_set','2fa_off') NOT NULL,
  secret            VARCHAR(64) NULL,
  email             VARCHAR(255) NULL,
  status            ENUM('pending','running','done','failed','expired') NOT NULL DEFAULT 'pending',
  attempts          INT UNSIGNED NOT NULL DEFAULT 0,
  requested_by      ENUM('player','webhook','admin','worker') NOT NULL,
  last_error        TEXT NULL,
  console_reply     TEXT NULL,
  created_at        DATETIME NOT NULL,
  updated_at        DATETIME NOT NULL,
  finished_at       DATETIME NULL,
  INDEX (status),
  INDEX (game_account_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- added after the table existed; MODIFY to the same definition is a no-op
ALTER TABLE console_action
  MODIFY kind ENUM('create','setpw','reconcile','reset_email','2fa_set','2fa_off') NOT NULL;

CREATE TABLE IF NOT EXISTS tip (
  id                INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  order_id          VARCHAR(64) NULL UNIQUE,
  portal_account_id INT UNSIGNED NULL,
  amount            DECIMAL(8,2) NOT NULL,
  currency          CHAR(3) NOT NULL DEFAULT 'USD',
  status            ENUM('created','captured','failed','cancelled') NOT NULL DEFAULT 'created',
  payer_email       VARCHAR(255) NULL,
  capture_id        VARCHAR(64) NULL,
  message           VARCHAR(200) NULL,
  created_at        DATETIME NOT NULL,
  captured_at       DATETIME NULL,
  INDEX (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS armory_optout (
  realm             VARCHAR(32) NOT NULL,
  guid              INT UNSIGNED NOT NULL,
  portal_account_id INT UNSIGNED NOT NULL,
  created_at        DATETIME NOT NULL,
  PRIMARY KEY (realm, guid)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
