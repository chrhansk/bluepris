#!/usr/bin/env python3

import asyncio
import logging
import re

from dbus_next import BusType, Message, MessageType
from dbus_next.aio import MessageBus

from .log import logger

BLUEZ = "org.bluez"
PLAYER = "org.bluez.MediaPlayer1"
DEVICE = "org.bluez.Device1"
PROPERTIES = "org.freedesktop.DBus.Properties"
OBJECT_MANAGER = "org.freedesktop.DBus.ObjectManager"


def unwrap(value):
    return value.value if hasattr(value, "value") else value


def make_service_name(address):
    suffix = re.sub(r"[^a-zA-Z0-9_]", "_", address)
    return f"org.mpris.MediaPlayer2.bluez_{suffix}"


class BlueZManager:

    def __init__(self):
        self.bus = None
        self.devices = {}
        self.players = {}
        self.instances = {}
        self.refresh_lock = asyncio.Lock()
        self.known_ignored = set()

    async def debug_device(self, device_path, player_path=None):
        device = self.devices.get(device_path, {})

        logger.info("BLUETOOTH DEVICE")

        logger.info(f"Object path: {device_path}")

        for key, value in sorted(device.items()):
            logger.info(f"  Device.{key}: {value!r}")

        if not player_path:
            logger.info("No MediaPlayer1 object")
            return

        logger.info(f"\nAVRCP player: {player_path}")

        for prop in (
            "Status",
            "Track",
            "Name",
            "Type",
            "Subtype",
            "Browsable",
            "Searchable",
            "Equalizer",
            "Repeat",
            "Shuffle",
            "Scan",
            "Position",
            "Browsable",
            "Playlist",
        ):
            try:
                result = await self.call(
                    BLUEZ,
                    player_path,
                    PROPERTIES,
                    "Get",
                    "ss",
                    [PLAYER, prop],
                )

                logger.info(f"  Player.{prop}: {unwrap(result[0])!r}")

            except Exception:
                pass


    async def call(self, destination, path, interface, member,
                   signature="", body=None):
        msg = Message(
            destination=destination,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=body or [],
        )

        reply = await self.bus.call(msg)

        if reply.message_type == MessageType.ERROR:
            raise RuntimeError(
                f"{reply.error_name}: {reply.body}"
            )

        return reply.body

    async def connect(self):
        self.bus = await MessageBus(
            bus_type=BusType.SYSTEM
        ).connect()

        for rule in (
            "type='signal',sender='org.bluez',"
            "interface='org.freedesktop.DBus.ObjectManager'",

            "type='signal',sender='org.bluez',"
            "interface='org.freedesktop.DBus.Properties',"
            "member='PropertiesChanged',"
            "path_namespace='/org/bluez'",
        ):
            await self.call(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "AddMatch",
                "s",
                [rule],
            )

        self.bus.add_message_handler(self.handle_signal)

        await self.refresh()

    async def is_media_source(self, player_path):
        try:
            track = await self.call(
                BLUEZ,
                player_path,
                PROPERTIES,
                "Get",
                "ss",
                [PLAYER, "Track"],
            )

            track = unwrap(track[0])

            if track:
                return True

        except Exception:
            pass

        try:
            searchable = await self.call(
                BLUEZ,
                player_path,
                PROPERTIES,
                "Get",
                "ss",
                [PLAYER, "Searchable"],
            )

            return bool(unwrap(searchable[0]))

        except Exception:
            return False

    async def refresh(self):
        async with self.refresh_lock:
            try:
                result = await self.call(
                    BLUEZ, "/", OBJECT_MANAGER,
                    "GetManagedObjects"
                )

                devices = {}
                players = {}

                for path, interfaces in result[0].items():
                    if DEVICE in interfaces:
                        devices[path] = {
                            k: unwrap(v)
                            for k, v in interfaces[DEVICE].items()
                        }

                    if PLAYER in interfaces:
                        players[path] = True

                self.devices = devices
                self.players = players

                # for device_path, device in sorted(devices.items()):
                #     print(
                #         f"\nDevice: {device.get('Name', 'Unknown')} "
                #         f"({device.get('Address', 'Unknown')})"
                #     )
                #     print(f"  Connected: {device.get('Connected')}")
                #     print(f"  Paired: {device.get('Paired')}")
                #     print(f"  UUIDs: {device.get('UUIDs')}")

                #     for player_path in players:
                #         if player_path.startswith(device_path + "/"):
                #             await self.debug_device(device_path, player_path)

                await self.synchronize()

            except Exception:
                logger.exception("BlueZ discovery failed")

    async def synchronize(self):
        from .mpris_player import MprisPlayer

        available = {}

        for player_path in self.players:
            device_path = player_path.split("/avrcp/")[0]
            device = self.devices.get(device_path, {})

            if not device.get("Connected"):
                continue

            address = device.get("Address")
            if not address:
                continue

            name = device.get("Name") or address
            service = make_service_name(address)

            if not await self.is_media_source(player_path):
                if address not in self.known_ignored:
                    logging.info(
                        "Ignoring non-media device: %s (%s)",
                        name,
                        address,
                    )
                else:
                    self.known_ignored.add(address)
                continue

            available[service] = (
                player_path, device_path, name
            )

        # Remove disconnected devices.
        for service in list(self.instances):
            if service not in available:
                player = self.instances.pop(service)
                logger.info("Removing %s", service)
                await player.close()

        # Add newly connected devices.
        for service, (path, device_path, name) in available.items():
            if service in self.instances:
                continue

            player = MprisPlayer(
                self,
                service,
                path,
                device_path,
                name,
            )

            try:
                await player.start()
                self.instances[service] = player
                logger.info("Registered %s (%s)", service, name)

            except Exception:
                logger.exception("Could not register %s", service)
                await player.close()

    def handle_signal(self, message):
        if message.message_type != MessageType.SIGNAL:
            return

        if message.interface == OBJECT_MANAGER:
            asyncio.create_task(self.refresh())
            return

        if message.interface != PROPERTIES:
            return

        if message.member != "PropertiesChanged":
            return

        interface, changed, invalidated = message.body

        if interface == DEVICE:
            asyncio.create_task(self.refresh())
            return

        if interface != PLAYER:
            return

        for player in self.instances.values():
            if player.path != message.path:
                continue

            if "Status" in changed:
                player.update_status(unwrap(changed["Status"]))

            if "Track" in changed:
                asyncio.create_task(player.refresh_metadata())

            break

    async def call_player(self, path, method):
        return await self.call(
            BLUEZ, path, PLAYER, method
        )
