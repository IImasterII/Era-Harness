"""A single, private Windows Wi-Fi interface. No wildcard or VPN fallback."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

PORT = 18762
HOME = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_QUERY = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
foreach ($nic in Get-NetAdapter -Physical | Where-Object {
    $_.Status -eq 'Up' -and [int]$_.InterfaceType -eq 71
}) {
  $profile = Get-NetConnectionProfile -InterfaceIndex $nic.ifIndex -ErrorAction SilentlyContinue
  if ($null -eq $profile -or $profile.NetworkCategory -ne 'Private') {continue}
  $addrs = Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $nic.ifIndex -AddressState Preferred
  foreach ($a in $addrs) {
    if (!$a.SkipAsSource) {
      [pscustomobject]@{ ip=$a.IPAddress; bits=[int]$a.PrefixLength; nic=[int]$nic.ifIndex;
        adapter=$nic.Name; profile=$profile.Name } |
        ConvertTo-Json -Compress
    }
  }
}
"""


@dataclass(frozen=True)
class Wifi:
    ip: str
    bits: int
    nic: int
    adapter: str = field(default="", repr=False)
    profile: str = field(default="", repr=False)

    @property
    def subnet(self):
        return ipaddress.IPv4Network((self.ip, self.bits), strict=False)

    @property
    def origin(self):
        return f"https://{self.ip}:{PORT}"

    def contains(self, value: str) -> bool:
        try:
            addr = ipaddress.IPv4Address(value)
        except ValueError:
            return False
        return addr in self.subnet and addr not in (self.subnet.network_address, self.subnet.broadcast_address)

    def connected(self) -> bool:
        """Stop on IP, mask or Windows network category change, including after sleep."""
        import psutil
        from win32com.client import Dispatch

        entries = psutil.net_if_addrs().get(self.adapter, ())
        if not any(a.address == self.ip and a.netmask == str(self.subnet.netmask) for a in entries):
            return False
        manager = Dispatch("{DCB00C01-570F-4A9B-8D69-199FDBA5723B}")
        return any(n.GetCategory() == 1 and _tag(n.GetName()) == self.profile for n in manager.GetNetworks(1))


def _tag(name):
    return hashlib.sha256(name.encode()).hexdigest()


def detect() -> Wifi:
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    output = subprocess.check_output(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _QUERY],
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=18, stderr=subprocess.DEVNULL,
    )
    networks = []
    for line in output.decode("utf-8-sig").splitlines():
        if line.strip():
            entry = json.loads(line)
            entry["profile"] = _tag(entry["profile"])
            wifi = Wifi(**entry)
            if 16 <= wifi.bits <= 30 and any(wifi.subnet.subnet_of(net) for net in HOME):
                networks.append(wifi)
    if len(networks) != 1:
        raise ValueError("Нужна одна домашняя сеть Wi-Fi с профилем «Частная» в Windows.")
    return networks[0]
