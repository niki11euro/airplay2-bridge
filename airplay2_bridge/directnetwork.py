"""Network endpoints for a host-networked Home Assistant OS app."""
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network
import socket

import ifaddr

LOOPBACK = str(IPv4Address(socket.INADDR_LOOPBACK))
ANY = str(IPv4Address(socket.INADDR_ANY))
# Protocol constants, never installation-specific peers. IPv4Address.is_private
# also includes reserved and documentation space, which is not an allowed LAN.
PRIVATE_LANS = tuple(IPv4Network((bytes(prefix).ljust(4, b"\0"), width))
                     for prefix, width in (((10,), 8), ((172, 16), 12), ((192, 168), 16)))
SSDP_GROUP = str(IPv4Address(bytes((239, 255, 255, 250))))  # UPnP discovery


@dataclass(frozen=True)
class SupervisorNetwork:
    host: str
    peer: str


def supervisor_network():
    """Derive both endpoints from the host's Home Assistant bridge.

    The Supervisor assigns gateway and Supervisor the first two host slots.
    https://github.com/home-assistant/supervisor/blob/main/supervisor/docker/network.py
    The ingress gate never trusts DNS, a request header or a whole subnet.
    """
    endpoints = set()
    for adapter in ifaddr.get_adapters():
        if adapter.name != "hassio":
            continue
        for item in adapter.ips:
            if not isinstance(item.ip, str):
                continue
            host = IPv4Address(item.ip)
            network = IPv4Network((host, item.network_prefix), strict=False)
            if (network.num_addresses >= 4 and host == network[1]
                    and any(network.subnet_of(lan) for lan in PRIVATE_LANS)):
                endpoints.add(SupervisorNetwork(str(host), str(network[2])))
    if len(endpoints) != 1:
        raise OSError("Expected one local Home Assistant bridge")
    return endpoints.pop()


def lan_address():
    """Ask the kernel which local IPv4 interface it would use for discovery."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((SSDP_GROUP, 1900))  # route lookup only, no packets
        return sock.getsockname()[0]
