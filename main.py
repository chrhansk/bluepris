#!/usr/bin/env python3

import asyncio
import logging

from bluez_manager import BlueZManager


async def main():
    manager = BlueZManager()

    await manager.connect()

    logging.info(
        "Bluetooth MPRIS bridge running. "
        "Waiting for connected devices."
    )

    await asyncio.get_running_loop().create_future()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
