"""
Individual component test of the realsense camera with LED ring illumination.
"""

import os
from multiprocessing import Pipe
from pathlib import Path
from time import sleep

from drivers.DriverManager import DriverManager
from drivers.sensors.LEDDriver import LEDDriver
from drivers.sensors.RealsenseCamera import RealsenseCam
from helpers import Logging

if __name__ == "__main__":
    # Change our current working directory to src/ so relative paths still work
    # no matter where this file was called from.
    path = Path(__file__)
    os.chdir(path.parent.absolute().parent.absolute())

    # Create our data folder if it doesn't exist already.
    os.makedirs("../data", exist_ok=True)

    parent_conn, child_conn = Pipe()
    logger = Logging()
    manager = DriverManager(
        RealsenseCam(child_conn),
        LEDDriver(isBootFromUpdate=False),
    )

    while True:
        try:
            print("Sending capture request!")
            manager.setEvent("LEDDriver.CAMERA")
            sleep(0.4)
            manager.setEvent("Realsense.CAPTURE")
            while manager.getEvent("Realsense.CAPTURE"):
                sleep(0.1)
            result = parent_conn.recv()
            sleep(0.4)
            manager.setEvent("LEDDriver.NONE")
            print(f"Capture complete: {result}")
            sleep(5)

        except KeyboardInterrupt:
            manager.kill()
            parent_conn.close()
            child_conn.close()
            raise SystemExit(0)
