"""Choose free subnets, host ports and static addresses."""
from __future__ import annotations

import ipaddress
from typing import Iterable

WILDCARDS = {"", "0.0.0.0", "::"}


def overlaps(left: str, right: str) -> bool:
    a, b = ipaddress.ip_network(left, strict=False), ipaddress.ip_network(right, strict=False)
    return a.version == b.version and a.overlaps(b)


def addresses_overlap(left: str, right: str, *, dual_stack: bool = False) -> bool:
    """Do two listening addresses collide on the same port?

    Docker publishes an empty address on both families and binds explicit ones
    separately. A host process on ``::`` usually also accepts IPv4 (dual_stack).
    """
    left, right = left.strip("[]").lower(), right.strip("[]").lower()
    if left == right or "" in (left, right):
        return True
    a, b = ipaddress.ip_address(left), ipaddress.ip_address(right)
    if a.version == b.version:
        return a.is_unspecified or b.is_unspecified
    return dual_stack and any(item.version == 6 and item.is_unspecified for item in (a, b))


def pick_subnet(prefix: int, pools: Iterable[str], used: Iterable[str], version: int = 4) -> str | None:
    occupied = [n for n in (ipaddress.ip_network(value, strict=False) for value in used) if n.version == version]
    for value in pools:
        pool = ipaddress.ip_network(value, strict=False)
        if pool.version != version or prefix < pool.prefixlen:
            continue
        step = 1 << (pool.max_prefixlen - prefix)
        first, last = int(pool.network_address), int(pool.broadcast_address)
        start = first
        if value == "10.0.0.0/8" and prefix >= 13:
            # Home and office networks and VPNs cluster at the start of 10/8.
            start = int(ipaddress.ip_address("10.200.0.0"))
        for begin, end in ((start, last), (first, start - 1)):
            cursor = begin
            while cursor + step - 1 <= end:
                candidate = ipaddress.ip_network((cursor, prefix))
                clash = next((n for n in occupied if n.overlaps(candidate)), None)
                if clash is None:
                    return str(candidate)
                # Jump past the occupied block instead of testing every subnet in it.
                after = int(clash.broadcast_address) + 1
                cursor = max(cursor + step, after + (-(after - begin)) % step)
    return None


def pick_port(current: int, pool: tuple[int, int], busy, reserved: Iterable[int] = ()) -> int | None:
    """Deterministic choice from the pool: 8910 becomes 28910 when that is free."""
    low, high = pool
    size, blocked = high - low + 1, set(reserved)
    offset = current % size
    for index in range(size):
        port = low + (offset + index) % size
        if port not in blocked and not busy(port):
            return port
    return None


def move_address(address: str, old: str, new: str) -> str | None:
    """Keep the host part of a static address when its subnet changes."""
    source, target = ipaddress.ip_network(old, strict=False), ipaddress.ip_network(new, strict=False)
    value = ipaddress.ip_address(address)
    if value not in source:
        return None
    moved = ipaddress.ip_address(int(target.network_address) + int(value) - int(source.network_address))
    return str(moved) if moved in target else None


def pick_address(subnet: str, used: Iterable[str]) -> str | None:
    network = ipaddress.ip_network(subnet, strict=False)
    taken = {ipaddress.ip_address(value) for value in used if value}
    # The first host is Docker's default gateway.
    for index in range(10, min(network.num_addresses - 1, 70000)):
        candidate = network.network_address + index
        if candidate not in taken:
            return str(candidate)
    return None
