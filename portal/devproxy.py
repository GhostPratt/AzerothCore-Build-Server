#!/usr/bin/env python3
"""
A stand-in for the reverse proxy, for trying the portal before the real one
exists. Listens on localhost, forwards every request to the portal, and adds
the two headers the portal insists on: X-Forwarded-Proto: https and
X-Forwarded-For.

    python3 portal/devproxy.py                 # 127.0.0.1:8080 -> portal.host:portal.port
    python3 portal/devproxy.py --listen 9090 --to 192.168.1.126:8771

Then from your machine:  ssh -L 8080:127.0.0.1:8080 <this host>  and open
http://localhost:8080/ - browsers treat localhost as secure, so the portal's
Secure cookie works there. The portal must list this host's address (the one
it sees the connection coming from, printed at start) in
portal.trusted_proxies; take it out again when the real proxy is in place.

Localhost only, on purpose: it would otherwise let anyone on the LAN bypass
the proxy gate.
"""

from __future__ import annotations

import argparse
import http.client
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import common  # noqa: E402

HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade", "te",
       "trailer", "proxy-authenticate", "proxy-authorization"}
TARGET = ["127.0.0.1", 8771]


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: N802
        sys.stderr.write(f"{self.command} {self.path} -> {args[1] if len(args) > 1 else ''}\n")

    def forward(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["X-Forwarded-Proto"] = "https"
        headers["X-Forwarded-For"] = self.client_address[0]
        headers["Host"] = self.headers.get("Host") or f"{TARGET[0]}:{TARGET[1]}"
        try:
            conn = http.client.HTTPConnection(TARGET[0], TARGET[1], timeout=30)
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            msg = f"portal at {TARGET[0]}:{TARGET[1]} not reachable: {exc}\n".encode()
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in HOP or k.lower() == "content-length":
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        conn.close()

    do_GET = do_POST = do_HEAD = forward


def main() -> None:
    settings = common.portal_settings(common.load_raw_config())
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--listen", type=int, default=8080, help="port on 127.0.0.1 (default 8080)")
    ap.add_argument("--to", default=f"{settings['host']}:{settings['port']}",
                    help="portal host:port (default from instances.json)")
    args = ap.parse_args()
    host, _, port = args.to.rpartition(":")
    TARGET[0], TARGET[1] = host or "127.0.0.1", int(port)
    # the address the portal will see us connect from
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((TARGET[0], TARGET[1]))
        seen_as = probe.getsockname()[0]
    finally:
        probe.close()
    print(f"devproxy: http://127.0.0.1:{args.listen}/ -> {TARGET[0]}:{TARGET[1]}", flush=True)
    print(f"devproxy: the portal sees this as {seen_as} - it must be in portal.trusted_proxies",
          flush=True)
    if seen_as not in settings["trusted_proxies"]:
        print(f"WARNING: {seen_as} is not in portal.trusted_proxies yet; every page will be 403",
              flush=True)
    httpd = ThreadingHTTPServer(("127.0.0.1", args.listen), Proxy)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
