from dbus_next import BusType, DBusError, Variant
from dbus_next.aio import MessageBus
from dbus_next.service import (
    ServiceInterface,
    method,
    dbus_property,
    PropertyAccess,
)

from .log import logger

PATH = "/org/mpris/MediaPlayer2"


class MprisPlayer:

    def __init__(self, manager, service, path, device_path, name):
        self.manager = manager
        self.service = service
        self.path = path
        self.device_path = device_path
        self.name = name

        self.status = "Stopped"
        self.metadata = {}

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
            "org.bluez",
            self.path,
            "org.freedesktop.DBus.Properties",
            "Get",
            "ss",
            ["org.bluez.MediaPlayer1", name],
        )
        return result[0].value

    async def refresh_status(self):
        try:
            self.update_status(await self.get_property("Status"))
        except Exception:
            pass

    async def refresh_metadata(self):
        try:
            track = await self.get_property("Track")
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

        except Exception:
            pass

    def update_status(self, value):
        mapping = {
            "playing": "Playing",
            "paused": "Paused",
            "stopped": "Stopped",
        }

        status = mapping.get(str(value).lower(), "Stopped")

        if status != self.status:
            self.status = status
            self.player.emit_properties_changed({
                "PlaybackStatus": status
            })

    def update_metadata(self, metadata):
        if metadata != self.metadata:
            self.metadata = metadata
            self.player.emit_properties_changed({
                "Metadata": metadata
            })

    async def command(self, name):
        try:
            await self.manager.call_player(self.path, name)

            status = {
                "Play": "Playing",
                "Pause": "Paused",
                "Stop": "Stopped",
            }.get(name)

            if status:
                self.update_status(status)

        except Exception as error:
            raise DBusError(
                "org.mpris.MediaPlayer2.Player.Error.Failed",
                str(error),
            )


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
        return 0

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
        logger.info("Playing/pausing on device %s", self.device_path)
        command = (
            "Pause" if self.instance.status == "Playing"
            else "Play"
        )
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
