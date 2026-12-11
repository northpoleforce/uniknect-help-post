"""Explicitly approved HTTPS webhook delivery without DNS re-resolution or redirects."""

import http.client
import ipaddress
import os
import socket
import ssl
from urllib.parse import urlsplit


def approved_url(url):
    """The complete URL, including any token, must be approved by the operator."""
    if not isinstance(url, str) or not url or url != os.environ.get("HELP_POST_WEBHOOK_URL", ""):
        return False
    try:
        if any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
            return False
        parts = urlsplit(url)
        return bool(parts.scheme == "https" and parts.hostname and not parts.username
                    and not parts.password and "@" not in parts.netloc and not parts.fragment
                    and parts.port != 0)
    except ValueError:
        return False


def post_webhook(url, body):
    if not approved_url(url):
        raise ValueError("webhook not approved")
    parts = urlsplit(url)
    port = parts.port or 443
    addresses = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError("no address")
    for family, socktype, proto, _, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        if (family not in (socket.AF_INET, socket.AF_INET6) or not ip.is_global
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified
                or (ip.version == 6 and ip.ipv4_mapped)):
            raise ValueError("non-public address")

    class PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            family, socktype, proto, _, sockaddr = addresses[0]
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(self.timeout)
                sock.connect(sockaddr)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            except Exception:
                sock.close()
                raise

    connection = PinnedHTTPSConnection(parts.hostname, port, timeout=8, context=ssl.create_default_context())
    try:
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        connection.request("POST", path, body=body, headers={"Content-Type": "application/json; charset=utf-8"})
        response = connection.getresponse()
        return response.status
    finally:
        connection.close()
