from __future__ import annotations

import asyncio
import logging
from datetime import date

from src.peer_network.service import PeerNetworkService
from src.public_gateway.billing import billing_month_start
from src.public_gateway.billing_devices import (
    BillingPeerPermissionRequired, DeviceBillingSnapshot, UnavailableBillingDevice,
    billing_peer_reply, combine_device_billing, load_device_billing,
)
from src.public_gateway.usage_stats import BillingDevice, PublicGatewayUsageStore


LOGGER = logging.getLogger(__name__)


async def workspace_device_billing(
    store: PublicGatewayUsageStore, peer: PeerNetworkService, selected_month: str | None, *, task_day: date | None = None,
) -> dict:
    start = task_day.replace(day=1) if task_day is not None else billing_month_start(selected_month, date.today())
    month = start.isoformat()[:7]
    date_text = task_day.isoformat() if task_day is not None else None
    period = date_text or month
    local = BillingDevice(peer.identity.peer_id, peer.store.settings.display_name)
    directory = peer.chat.devices if peer.chat is not None and peer.chat.scope is not None else {}
    lan_devices = peer.store.lan_devices
    devices = {row.peer_id: BillingDevice(row.peer_id, row.name) for row in directory.values()}
    for peer_id in lan_devices:
        devices.setdefault(peer_id, BillingDevice(peer_id, peer.store.grants[peer_id].name))
    slots = asyncio.Semaphore(6)
    deadline = asyncio.get_running_loop().time() + 18

    async def read_device(device: BillingDevice) -> DeviceBillingSnapshot | UnavailableBillingDevice:
        if device.id not in lan_devices and not directory[device.id].online:
            return UnavailableBillingDevice(device.id, device.name, "offline")
        try:
            async with asyncio.timeout_at(deadline), slots:
                if peer.connections.status(device.id) != "connected":
                    async with asyncio.timeout(10):
                        await peer.connect(device.id)
                        await peer.connections.wait_connected(device.id)
                async with asyncio.timeout(6):
                    response = (await peer.connections.billing_day(device.id, date_text) if date_text is not None
                                else await peer.connections.billing_month(device.id, month))
                    reply = billing_peer_reply.validate_python(response)
            if isinstance(reply, BillingPeerPermissionRequired):
                return UnavailableBillingDevice(device.id, device.name, "permission_required")
            snapshot = reply.snapshot
            if snapshot.month != month or snapshot.detailDate != date_text:
                raise ValueError("The device returned a different billing period.")
            return snapshot
        except (OSError, RuntimeError, ValueError) as exc:
            LOGGER.warning("Unable to read billing for peer %s: %s", device.id, exc)
            reason = "unavailable" if peer.connections.status(device.id) == "connected" else "offline"
            return UnavailableBillingDevice(device.id, device.name, reason)

    local_snapshot, remote_results = await asyncio.gather(
        asyncio.to_thread(load_device_billing, store, period, detailed=task_day is not None),
        asyncio.gather(*(read_device(device) for device in devices.values())),
    )
    snapshots = [(local, local_snapshot)]
    unavailable = []
    for device, result in zip(devices.values(), remote_results, strict=True):
        if isinstance(result, UnavailableBillingDevice):
            unavailable.append(result)
        else:
            snapshots.append((device, result))
    return combine_device_billing(start, snapshots, unavailable)
