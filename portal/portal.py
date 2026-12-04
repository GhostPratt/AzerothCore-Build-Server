#!/usr/bin/env python3
"""
acbuild-portal - the player portal for the AzerothCore realms acbuild manages.

Players sign up by email, request or claim game accounts and change
passwords. Game accounts are free; an optional donation page takes one-time
payments through PayPal. An account the admin deactivates carries a permanent
ban with a fixed marker reason, placed and lifted through a running
worldserver's console. Nothing in the core or in acore_auth's schema changes.

Standard library only. Configuration is acbuild's instances.json (`portal`
and `auth.portal`) and secrets.json (`portal`, `db_passwords.portal`); both
are re-read on every use. Run it with

    python3 portal/portal.py                    (host/port from the config)
    python3 portal/portal.py --host 127.0.0.1 --port 8771 --trust-proxy 127.0.0.1

The second form is for trying it locally: --trust-proxy adds an address to
portal.trusted_proxies for this run only.
"""

from __future__ import annotations

import argparse
import os
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import common  # noqa: E402
from portal import db, web, worker  # noqa: E402


def check_config(settings: dict, sec: dict) -> tuple[list[str], list[str]]:
    """(missing, warnings). Missing keys stop the portal; warnings only mean a
    part of it is closed - donations can be set up after the site is up."""
    missing, warnings = [], []
    missing += common.config_file_problems()
    if not settings["base_url"].startswith("https://"):
        missing.append("portal.base_url (must start with https://)")
    if not common.portal_db(common.load_raw_config(), sec):
        missing.append("auth.portal.user and secrets.json db_passwords.portal")
    if not settings["business_name"]:
        warnings.append("portal.business_name is empty - the public pages show a placeholder")
    if not (settings["contact_email"] or settings["support_email"]):
        warnings.append("portal.contact_email is empty - the contact form cannot send")
    portal_sec = sec.get("portal") or {}
    if not (settings["paypal_client_id"] and portal_sec.get("paypal_client_secret")):
        warnings.append("PayPal is not configured (portal.paypal_client_id, secrets.json "
                        "portal.paypal_client_secret) - the donation page is closed until it is")
    if not settings["smtp"]["host"]:
        warnings.append("portal.smtp.host is empty - no mail can be sent")
    return missing, warnings


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--host", help="bind address (default: portal.host from instances.json)")
    ap.add_argument("--port", type=int, help="port (default: portal.port)")
    ap.add_argument("--trust-proxy", action="append", default=[], metavar="ADDR",
                    help="also accept requests from this address (repeatable)")
    args = ap.parse_args()

    if os.geteuid() == 0:
        sys.exit("Refusing to run as root.")

    raw = common.load_raw_config()
    sec = common.load_secrets()
    settings = common.portal_settings(raw)
    missing, warnings = check_config(settings, sec)
    if missing:
        sys.exit("portal: refusing to start, configuration is incomplete:\n  - "
                 + "\n  - ".join(missing)
                 + "\nSee the 'Player portal' section of README.md.")
    for w in warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    if args.trust_proxy:
        # a one-run override: web.settings() re-reads the file, so patch the
        # loader rather than the dict
        extra = list(args.trust_proxy)
        original = common.portal_settings

        def patched(raw_cfg):
            out = original(raw_cfg)
            out["trusted_proxies"] = list(dict.fromkeys(out["trusted_proxies"] + extra))
            return out
        common.portal_settings = patched
        settings = patched(raw)
    if not settings["trusted_proxies"]:
        print("WARNING: portal.trusted_proxies is empty - every request except /healthz "
              "will be refused", file=sys.stderr)

    try:
        db.apply_schema()
    except db.Error as exc:
        sys.exit(f"portal: cannot prepare the database: {exc}")

    host = args.host or settings["host"]
    port = args.port or settings["port"]
    w = worker.Worker()
    w.start()
    httpd = ThreadingHTTPServer((host, port), web.PortalHandler)
    httpd.daemon_threads = True
    print(f"acbuild-portal serving on http://{host}:{port}/ for {settings['base_url']} "
          f"(proxies: {', '.join(settings['trusted_proxies']) or 'none'})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down", flush=True)
        w.stop.set()
        httpd.shutdown()


if __name__ == "__main__":
    main()
