
#!/usr/bin/env python3

import argparse
import asyncio
import logging

from dbus_next import BusType, Message, MessageType, DBusError, Variant
from dbus_next.aio import MessageBus
from dbus_next.service import (
    ServiceInterface,
    method,
    dbus_property,
    PropertyAccess,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)

BLUEZ = "org.bluez"
PLAYER = "org.bluez.MediaPlayer1"
DEVICE = "org.bluez.Device1"
PROPERTIES = "org.freedesktop.DBus.Properties"
OBJECT_MANAGER = "org.freedesktop.DBus.ObjectManager"

MPRIS_NAME = "org.mpris.MediaPlayer2.bluezbridge"
MPRIS_PATH = "/org/mpris/MediaPlayer2"


def unwrap(value):
    return value.value if hasattr(value, "value") else value


class BlueZBridge:

    def __init__(self):
        self.system_bus = None
        self.session_bus = None

        self.players = {}
        self.devices = {}
        self.path = None
        self.status = "Stopped"
        self.metadata = {}

        self.player_interface = None
        self.refresh_lock = asyncio.Lock()

    async def refresh_metadata(self):
        if not self.path:
            return

        try:
            result = await self.call(
                BLUEZ,
                self.path,
                PROPERTIES,
                "Get",
                "ss",
                [PLAYER, "Track"],
            )

            track = unwrap(result[0])

            metadata = {
                "mpris:trackid": Variant(
                    "o",
                    "/org/mpris/MediaPlayer2/TrackList/CurrentTrack"
                )
            }

            def get(key):
                return unwrap(track[key]) if key in track else None

            title = get("Title")
            artist = get("Artist")
            album = get("Album")
            genre = get("Genre")
            number = get("TrackNumber")
            duration = get("Duration")

            if title:
                metadata["xesam:title"] = Variant("s", title)

            if artist:
                metadata["xesam:artist"] = Variant(
                    "as", [artist]
                )

            if album:
                metadata["xesam:album"] = Variant("s", album)

            if genre:
                metadata["xesam:genre"] = Variant(
                    "as", [genre]
                )

            if number is not None:
                metadata["xesam:trackNumber"] = Variant(
                    "i", int(number)
                )

            if duration is not None:
                # BlueZ reports milliseconds; MPRIS uses microseconds.
                metadata["mpris:length"] = Variant(
                    "x", int(duration) * 1000
                )

            self.update_metadata(metadata)

        except Exception:
            logging.exception("Cannot read track metadata")

    def update_metadata(self, metadata):
        if metadata != self.metadata:
            self.metadata = metadata

            logging.info(
                "Track metadata updated: %s - %s",
                metadata.get("xesam:artist", Variant("as", [])).value,
                metadata.get("xesam:title", Variant("s", "")).value,
            )

            if self.player_interface:
                self.player_interface.emit_properties_changed({
                    "Metadata": self.metadata
                })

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

        reply = await self.system_bus.call(msg)

        if reply.message_type == MessageType.ERROR:
            raise RuntimeError(
                f"{reply.error_name}: {reply.body}"
            )

        return reply.body

    async def install_match(self, rule):
        await self.call(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "AddMatch",
            "s",
            [rule],
        )

    async def connect(self):
        self.system_bus = await MessageBus(
            bus_type=BusType.SYSTEM
        ).connect()

        self.session_bus = await MessageBus(
            bus_type=BusType.SESSION
        ).connect()

        # Subscribe to BlueZ object and property changes.
        await self.install_match(
            "type='signal',sender='org.bluez',"
            "interface='org.freedesktop.DBus.ObjectManager'"
        )

        await self.install_match(
            "type='signal',sender='org.bluez',"
            "interface='org.freedesktop.DBus.Properties',"
            "member='PropertiesChanged',"
            "path_namespace='/org/bluez'"
        )

        self.system_bus.add_message_handler(
            self.handle_signal
        )

        # Export MPRIS interfaces.
        self.player_interface = PlayerInterface(self)

        self.session_bus.export(
            MPRIS_PATH, RootInterface()
        )

        self.session_bus.export(
            MPRIS_PATH, self.player_interface
        )

        await self.session_bus.request_name(MPRIS_NAME)

        await self.refresh_objects()

        logging.info("MPRIS service registered")
        logging.info("Automatic BlueZ player discovery enabled")

    async def refresh_objects(self):
        async with self.refresh_lock:
            try:
                result = await self.call(
                    BLUEZ,
                    "/",
                    OBJECT_MANAGER,
                    "GetManagedObjects",
                )

                objects = result[0]

                new_devices = {}
                new_players = {}

                for path, interfaces in objects.items():

                    if DEVICE in interfaces:
                        props = interfaces[DEVICE]
                        new_devices[path] = {
                            key: unwrap(value)
                            for key, value in props.items()
                        }

                    if PLAYER in interfaces:
                        new_players[path] = True

                self.devices = new_devices
                self.players = new_players

                await self.select_player()

            except Exception:
                logging.exception(
                    "Failed to discover BlueZ players"
                )

    async def select_player(self):
        available = []

        for player_path in self.players:

            device_path = player_path.split("/avrcp/")[0]
            device = self.devices.get(device_path, {})

            if device.get("Connected", False):
                available.append(player_path)

        available.sort()

        # Keep the existing selection if it is still available.
        if self.path in available:
            return

        old_path = self.path
        self.path = available[0] if available else None

        if old_path != self.path:
            self.metadata = {}

            if self.path:
                logging.info(
                    "Selected AVRCP player: %s", self.path
                )
                await self.refresh_status()
                await self.refresh_metadata()
            else:
                logging.info("No connected AVRCP players")

            self.emit_mpris_changes()

    async def refresh_status(self):
        if not self.path:
            return

        try:
            result = await self.call(
                BLUEZ,
                self.path,
                PROPERTIES,
                "Get",
                "ss",
                [PLAYER, "Status"],
            )

            self.update_status(unwrap(result[0]))

        except Exception:
            logging.exception("Cannot read playback status")

    def update_status(self, value):
        mapping = {
            "playing": "Playing",
            "paused": "Paused",
            "stopped": "Stopped",
        }

        new_status = mapping.get(
            str(value).lower(), "Stopped"
        )

        if self.status != new_status:
            self.status = new_status
            logging.info("Playback status: %s", self.status)

            if self.player_interface:
                self.player_interface.emit_properties_changed({
                    "PlaybackStatus": self.status
                })

    def emit_mpris_changes(self):
        if self.player_interface:
            self.player_interface.emit_properties_changed({
                "PlaybackStatus": self.status,
                "CanPlay": self.path is not None,
                "CanPause": self.path is not None,
                "CanGoNext": self.path is not None,
                "CanGoPrevious": self.path is not None,
                "CanControl": self.path is not None,
            })

    def handle_signal(self, message):
        if message.message_type != MessageType.SIGNAL:
            return

        if message.interface == OBJECT_MANAGER:
            asyncio.create_task(self.refresh_objects())
            return

        if message.interface != PROPERTIES:
            return

        if message.member != "PropertiesChanged":
            return

        if len(message.body) != 3:
            return

        interface, changed, invalidated = message.body

        if interface == DEVICE:
            asyncio.create_task(self.refresh_objects())
            return

        if interface == PLAYER and message.path == self.path:
            if "Status" in changed:
                self.update_status(
                    unwrap(changed["Status"])
                )

            if "Track" in changed:
                asyncio.create_task(self.refresh_metadata())

    async def command(self, name):
        if not self.path:
            raise DBusError(
                "org.mpris.MediaPlayer2.Player.Error.Failed",
                "No connected Bluetooth AVRCP player",
            )

        try:
            await self.call(
                BLUEZ,
                self.path,
                PLAYER,
                name,
            )

            expected = {
                "Play": "Playing",
                "Pause": "Paused",
                "Stop": "Stopped",
            }

            if name in expected:
                self.update_status(expected[name])

        except Exception as error:
            logging.exception("BlueZ command failed")

            raise DBusError(
                "org.mpris.MediaPlayer2.Player.Error.Failed",
                str(error),
            )


class RootInterface(ServiceInterface):

    def __init__(self):
        super().__init__("org.mpris.MediaPlayer2")

    @dbus_property(access=PropertyAccess.READ)
    def CanQuit(self) -> 'b':
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanRaise(self) -> 'b':
        return False

    @dbus_property(access=PropertyAccess.READ)
    def HasTrackList(self) -> 'b':
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Identity(self) -> 's':
        return "Bluetooth Audio Receiver"

    @dbus_property(access=PropertyAccess.READ)
    def DesktopEntry(self) -> 's':
        return "bluez-mpris-bridge"

    @dbus_property(access=PropertyAccess.READ)
    def SupportedUriSchemes(self) -> 'as':
        return []

    @dbus_property(access=PropertyAccess.READ)
    def SupportedMimeTypes(self) -> 'as':
        return []

    @method()
    def Raise(self):
        pass

    @method()
    def Quit(self):
        pass


class PlayerInterface(ServiceInterface):

    def __init__(self, bridge):
        super().__init__("org.mpris.MediaPlayer2.Player")
        self.bridge = bridge

    @dbus_property(access=PropertyAccess.READ)
    def PlaybackStatus(self) -> 's':
        return self.bridge.status

    @dbus_property(access=PropertyAccess.READ)
    def LoopStatus(self) -> 's':
        return "None"

    @dbus_property(access=PropertyAccess.READ)
    def Rate(self) -> 'd':
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def Shuffle(self) -> 'b':
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Metadata(self) -> 'a{sv}':
        return self.bridge.metadata

    @dbus_property(access=PropertyAccess.READ)
    def Volume(self) -> 'd':
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def Position(self) -> 'x':
        return 0

    @dbus_property(access=PropertyAccess.READ)
    def MinimumRate(self) -> 'd':
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def MaximumRate(self) -> 'd':
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def CanGoNext(self) -> 'b':
        return self.bridge.path is not None

    @dbus_property(access=PropertyAccess.READ)
    def CanGoPrevious(self) -> 'b':
        return self.bridge.path is not None

    @dbus_property(access=PropertyAccess.READ)
    def CanPlay(self) -> 'b':
        return self.bridge.path is not None

    @dbus_property(access=PropertyAccess.READ)
    def CanPause(self) -> 'b':
        return self.bridge.path is not None

    @dbus_property(access=PropertyAccess.READ)
    def CanSeek(self) -> 'b':
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanControl(self) -> 'b':
        return self.bridge.path is not None

    @method()
    async def Play(self):
        await self.bridge.command("Play")

    @method()
    async def Pause(self):
        await self.bridge.command("Pause")

    @method()
    async def PlayPause(self):
        name = (
            "Pause" if self.bridge.status == "Playing"
            else "Play"
        )
        await self.bridge.command(name)

    @method()
    async def Stop(self):
        await self.bridge.command("Stop")

    @method()
    async def Next(self):
        await self.bridge.command("Next")

    @method()
    async def Previous(self):
        await self.bridge.command("Previous")

    @method()
    async def Seek(self, offset: 'x'):
        pass

    @method()
    async def SetPosition(self, track_id: 'o', position: 'x'):
        pass

    @method()
    async def OpenUri(self, uri: 's'):
        pass


async def main():
    bridge = BlueZBridge()
    await bridge.connect()

    logging.info("Ready. Waiting for Bluetooth players.")

    await asyncio.get_running_loop().create_future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
