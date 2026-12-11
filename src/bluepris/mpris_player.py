import time

from dbus_next import BusType, DBusError, Variant
from dbus_next.aio import MessageBus
from dbus_next.service import (
    ServiceInterface,
    method,
    dbus_property,
    signal,
    PropertyAccess,
)

from .log import logger

PATH = "/org/mpris/MediaPlayer2"

BLUEZ = "org.bluez"
PLAYER_IFACE = "org.bluez.MediaPlayer1"

# Errors that mean "the object/interface we are talking to is gone".
STALE_ERRORS = {
    "org.freedesktop.DBus.Error.UnknownObject",
    "org.freedesktop.DBus.Error.UnknownMethod",
    "org.freedesktop.DBus.Error.UnknownInterface",
    "org.freedesktop.DBus.Error.UnknownProperty",
    "org.bluez.Error.DoesNotExist",
    "org.bluez.Error.NotAvailable",
}


def is_stale_error(error):
    error_type = getattr(error, "type", "") or ""
    if error_type in STALE_ERRORS:
        return True
    return any(name in str(error) for name in STALE_ERRORS)


class MprisPlayer:

    def __init__(self, manager, service, path, device_path, name):
        self.manager = manager
        self.service = service
        self.path = path
        self.device_path = device_path
        self.name = name

        self.status = "Stopped"
        self.metadata = {}

        # Position tracking (microseconds). BlueZ only reports Position
        # occasionally, so we keep the last known value plus a timestamp and
        # extrapolate while playing.
        self.position_base = 0
        self.position_ts = time.monotonic()

        self.bus = None
        self.root = None
        self.player = None

    async def start(self):
        self.bus = await MessageBus(
            bus_type=BusType.SESSION
        ).connect()

        self.root = RootInterface(self)
        self.player = PlayerInterface(self, self.device_path)

        self.bus.export(PATH, self.root)
        self.bus.export(PATH, self.player)

        await self.bus.request_name(self.service)

        await self.refresh_status()
        await self.refresh_metadata()

    async def close(self):
        if self.bus:
            try:
                await self.bus.release_name(self.service)
            finally:
                self.bus.disconnect()

    async def get_property(self, name):
        result = await self.manager.call(
            BLUEZ,
            self.path,
            "org.freedesktop.DBus.Properties",
            "Get",
            "ss",
            [PLAYER_IFACE, name],
        )
        return result[0].value

    async def resolve_path(self):
        """Find the current MediaPlayer1 object path for this device."""
        result = await self.manager.call(
            BLUEZ,
            "/",
            "org.freedesktop.DBus.ObjectManager",
            "GetManagedObjects",
            "",
            [],
        )
        objects = result[0]
        prefix = self.device_path + "/"
        candidates = sorted(
            path
            for path, interfaces in objects.items()
            if path.startswith(prefix) and PLAYER_IFACE in interfaces
        )
        if not candidates:
            return None
        if self.path in candidates:
            return self.path
        return candidates[0]

    async def recover_path(self):
        """Re-resolve the BlueZ player path. Returns True if a player exists."""
        try:
            new_path = await self.resolve_path()
        except Exception as error:
            logger.warning(
                "Could not resolve player for %s: %s", self.device_path, error
            )
            return False

        if new_path is None:
            logger.warning("No MediaPlayer1 object under %s", self.device_path)
            return False

        if new_path != self.path:
            logger.info("Player path changed: %s -> %s", self.path, new_path)
        else:
            logger.info("Player path unchanged (%s), retrying", new_path)
        self.path = new_path
        return True

    def set_path(self, path):
        """Called by the manager when BlueZ announces a (new) player path."""
        if path != self.path:
            logger.info("Player path updated: %s -> %s", self.path, path)
            self.path = path

    async def get_property_recovering(self, name):
        try:
            return await self.get_property(name)
        except Exception as error:
            if not is_stale_error(error) or not await self.recover_path():
                raise
        return await self.get_property(name)

    def get_position(self):
        """Current position in microseconds, extrapolated while playing."""
        position = self.position_base
        if self.status == "Playing":
            position += int((time.monotonic() - self.position_ts) * 1_000_000)

        length = self.metadata.get("mpris:length")
        if length is not None and position > length.value:
            position = length.value

        return max(0, int(position))

    def set_position(self, position_us, emit=True):
        """Store a known position and emit Seeked if it jumped."""
        expected = self.get_position()
        self.position_base = max(0, int(position_us))
        self.position_ts = time.monotonic()

        if emit and self.player and abs(self.position_base - expected) > 2_000_000:
            self.player.Seeked(self.position_base)

    async def refresh_position(self):
        try:
            position_ms = await self.get_property_recovering("Position")
            self.set_position(int(position_ms) * 1000)
        except Exception as error:
            logger.debug("Refreshing position of %s failed: %s", self.path, error)

    async def refresh_status(self):
        try:
            self.update_status(await self.get_property_recovering("Status"))
        except Exception as error:
            logger.warning("Refreshing status of %s failed: %s", self.path, error)

    async def refresh_metadata(self):
        try:
            track = await self.get_property_recovering("Track")
            metadata = {
                "mpris:trackid": Variant(
                    "o", PATH + "/TrackList/CurrentTrack"
                )
            }

            def get(key):
                return track[key].value if key in track else None

            title = get("Title")
            artist = get("Artist")
            album = get("Album")
            duration = get("Duration")
            number = get("Number")

            if title:
                metadata["xesam:title"] = Variant("s", title)

            if artist:
                artists = [artist] if isinstance(artist, str) else artist
                metadata["xesam:artist"] = Variant("as", artists)

            if album:
                metadata["xesam:album"] = Variant("s", album)

            if duration is not None:
                metadata["mpris:length"] = Variant(
                    "x", int(duration) * 1000
                )

            if number is not None:
                metadata["xesam:trackNumber"] = Variant(
                    "i", int(number)
                )

            self.update_metadata(metadata)
            await self.refresh_position()

        except Exception as error:
            logger.warning("Refreshing metadata of %s failed: %s", self.path, error)

    def on_properties_changed(self, changed):
        """Optional hook: manager can forward MediaPlayer1 PropertiesChanged."""
        if "Position" in changed:
            self.set_position(int(changed["Position"].value) * 1000)
        if "Status" in changed:
            self.update_status(changed["Status"].value)

    def update_status(self, value):
        mapping = {
            "playing": "Playing",
            "paused": "Paused",
            "stopped": "Stopped",
        }

        status = mapping.get(str(value).lower(), "Stopped")

        if status != self.status:
            # Freeze the extrapolated position before the state flips.
            self.position_base = self.get_position()
            self.position_ts = time.monotonic()
            if status == "Stopped":
                self.position_base = 0
            self.status = status
            if self.player:
                self.player.emit_properties_changed({
                    "PlaybackStatus": status
                })

    def update_metadata(self, metadata):
        if metadata != self.metadata:
            track_changed = bool(self.metadata)
            self.metadata = metadata
            if track_changed:
                # New track: restart from 0 until BlueZ reports a position.
                self.set_position(0)
            if self.player:
                self.player.emit_properties_changed({
                    "Metadata": metadata
                })

    async def command(self, name):
        try:
            logger.info("Calling %s on %s", name, self.path)
            try:
                await self.manager.call_player(self.path, name)
            except Exception as error:
                if not is_stale_error(error):
                    raise
                logger.warning(
                    "%s on %s failed (%s); re-resolving player",
                    name, self.path, error,
                )
                if not await self.recover_path():
                    raise
                logger.info("Retrying %s on %s", name, self.path)
                await self.manager.call_player(self.path, name)
                await self.refresh_metadata()

            status = {
                "Play": "Playing",
                "Pause": "Paused",
                "Stop": "Stopped",
            }.get(name)

            if status:
                self.update_status(status)

        except Exception as error:
            logger.error("BlueZ call %s on %s failed: %s", name, self.path, error)
            raise DBusError(
                "org.mpris.MediaPlayer2.Player.Error.Failed",
                str(error),
            ) from None


class RootInterface(ServiceInterface):

    def __init__(self, instance):
        super().__init__("org.mpris.MediaPlayer2")
        self.instance = instance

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
        return self.instance.name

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

    def __init__(self, instance, device_path):
        super().__init__("org.mpris.MediaPlayer2.Player")
        self.instance = instance
        self.device_path = device_path

    @dbus_property(access=PropertyAccess.READ)
    def PlaybackStatus(self) -> 's':
        return self.instance.status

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
        return self.instance.metadata

    @dbus_property(access=PropertyAccess.READ)
    def Volume(self) -> 'd':
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def Position(self) -> 'x':
        return self.instance.get_position()

    @signal()
    def Seeked(self, position) -> 'x':
        return position

    @dbus_property(access=PropertyAccess.READ)
    def MinimumRate(self) -> 'd':
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def MaximumRate(self) -> 'd':
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def CanGoNext(self) -> 'b':
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanGoPrevious(self) -> 'b':
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanPlay(self) -> 'b':
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanPause(self) -> 'b':
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanSeek(self) -> 'b':
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanControl(self) -> 'b':
        return True

    @method()
    async def Play(self):
        logger.info("Playing on device %s", self.device_path)
        await self.instance.command("Play")

    @method()
    async def Pause(self):
        logger.info("Pausing on device %s", self.device_path)
        await self.instance.command("Pause")

    @method()
    async def PlayPause(self):
        await self.instance.refresh_status()
        command = "Pause" if self.instance.status == "Playing" else "Play"
        await self.instance.command(command)

    @method()
    async def Stop(self):
        await self.instance.command("Stop")

    @method()
    async def Next(self):
        await self.instance.command("Next")

    @method()
    async def Previous(self):
        await self.instance.command("Previous")

    @method()
    async def Seek(self, offset: 'x'):
        pass

    @method()
    async def SetPosition(self, track_id: 'o', position: 'x'):
        pass

    @method()
    async def OpenUri(self, uri: 's'):
        pass
