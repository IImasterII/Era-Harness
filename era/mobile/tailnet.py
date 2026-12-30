"""Private Tailscale IPv4 listener for Windows. Read local state only.

Field definitions: tailscale/tailscale v1.104.7, ipn/ipnstate/ipnstate.go.
Never expose the CLI output, account, DNS names or peer descriptions in diagnostics.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import psutil

from . import network

_ADAPTER = "Tailscale"
_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")
_CHROMEOS = ipaddress.IPv4Network("100.115.92.0/23")
_MAX_AGE = 15  # The server normally checks every 4–6 seconds.


def _node_ip(value) -> bool:
    if not isinstance(value, str) or value == "100.100.100.100":  # Tailscale DNS service
        return False
    try:
        addr = ipaddress.IPv4Address(value)
        return addr in _CGNAT and addr not in _CHROMEOS
    except ValueError:
        return False


def is_local_ip(value: str) -> bool:
    """Fast local check for the desktop's outgoing connection to its own bridge."""
    if not _node_ip(value):
        return False
    try:
        nic = psutil.net_if_stats().get(_ADAPTER)
        if not nic or not nic.isup:
            return False
        owners = [(name, a.netmask) for name, addrs in psutil.net_if_addrs().items()
                  for a in addrs if a.family == socket.AF_INET and a.address == value]
        return owners == [(_ADAPTER, "255.255.255.255")]
    except (OSError, RuntimeError, psutil.Error):
        return False


def _status() -> dict:
    # Use the system installation, never a namesake in PATH or the workspace.
    root = Path(os.environ.get("ProgramW6432") or os.environ["ProgramFiles"])
    cli = root / "Tailscale" / "tailscale.exe"
    if os.name != "nt" or not cli.is_absolute() or not cli.is_file():
        return {}
    raw = subprocess.check_output(
        [str(cli), "status", "--json"], cwd=cli.parent, stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return json.loads(raw)


def _address(node):
    addresses = node.get("TailscaleIPs")
    if not isinstance(addresses, list):
        return None
    ips = [ip for ip in addresses if _node_ip(ip)]
    return ips[0] if len(ips) == 1 else None


def _personal(node, owner, suffix):
    if not isinstance(node, dict):
        return False
    dns = node.get("DNSName")
    if not isinstance(dns, str) or not dns:
        return False
    host, _, domain = dns.removesuffix(".").casefold().partition(".")
    # A shared node can have the sharer's UserID. Require the correct network too.
    return (bool(host) and domain == suffix and type(node.get("UserID")) is int
            and node["UserID"] == owner and isinstance(node.get("ID"), str) and bool(node["ID"])
            and node.get("InNetworkMap") is True and node.get("Online") is True
            and not any(node.get(k) for k in ("Expired", "ShareeNode", "AltSharerUserID", "Tags")))


@dataclass(slots=True)
class Tailnet:
    ip: str = field(repr=False)
    binding: str = field(repr=False)
    _access: tuple[float, frozenset[str]] = field(repr=False)
    adapter: str = field(default=_ADAPTER, init=False)

    @property
    def origin(self):
        return f"https://{self.ip}:{network.PORT}"

    def contains(self, value: str) -> bool:
        until, allowed = self._access
        return isinstance(value, str) and time.monotonic() < until and value in allowed

    def connected(self) -> bool:
        """Refresh the immutable allowlist, never rebind the listener to a new account."""
        current = detect()
        if current is None or current.ip != self.ip or current.binding != self.binding:
            self._access = (0.0, frozenset())
            return False
        self._access = current._access
        return True


def detect() -> Tailnet | None:
    """Return a usable local adapter even before the owner's phone joins the network."""
    try:
        state = _status()
        if (not isinstance(state, dict) or state.get("BackendState") != "Running"
                or state.get("TUN") is not True or state.get("HaveNodeKey") is not True):
            return None
        tail, local = state["CurrentTailnet"], state["Self"]
        if not isinstance(tail, dict) or not isinstance(local, dict):
            return None
        owner, stable, suffix = local["UserID"], tail["StableID"], tail["MagicDNSSuffix"]
        if (type(owner) is not int or owner <= 0 or not isinstance(stable, str) or not stable
                or not isinstance(suffix, str) or not suffix):
            return None
        suffix = suffix.casefold()
        ip = _address(local)
        if (not ip or _address(state) != ip or not _personal(local, owner, suffix)
                or not is_local_ip(ip)):
            return None
        peers = state["Peer"]
        if peers is None:
            peers = {}  # The Go client can encode an empty peer map as null.
        exit_status = state.get("ExitNodeStatus") or {}
        if not isinstance(peers, dict) or not isinstance(exit_status, dict):
            return None
        allowed = {ip}
        for node in peers.values():
            if (not _personal(node, owner, suffix) or node["ID"] in (local["ID"], exit_status.get("ID"))
                    or node.get("ExitNode") is not False or node.get("ExitNodeOption") is not False):
                continue
            # Only the node's own IP. Never trust AllowedIPs, endpoints, routes or a whole subnet.
            if peer_ip := _address(node):
                allowed.add(peer_ip)
        # Stable across node key rotation and MagicDNS or device renames.
        identity = json.dumps([owner, stable, local["ID"], ip], separators=(",", ":")).encode()
        binding = hashlib.sha256(identity).hexdigest()
        return Tailnet(ip, binding, (time.monotonic() + _MAX_AGE, frozenset(allowed)))
    except (OSError, RuntimeError, subprocess.SubprocessError, KeyError, ValueError, TypeError, psutil.Error):
        return None
