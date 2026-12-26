"""
Individual component test of the realsense camera
"""
from multiprocessing import Pipe

import os
from pathlib import Path

from helpers import Logging
from time import sleep

from drivers.sensors.RealsenseCamera import RealsenseCam

from drivers.DriverManager import DriverManager

if __name__ == "__main__":
    # Change our current working directory to this file so our relative paths still work no matter where this file was called from
    path = Path(__file__)
    os.chdir(path.parent.absolute().parent.absolute())

    # Create our data folder if it doesn't exist already
    if not os.path.exists("../data/"):
            os.mkdir("../data/")

    logger = Logging()
    parent_conn, child_conn = Pipe()
    manager = DriverManager(RealsenseCam(child_conn))

    while True:
        try:
            print("Sending capture request!")
            manager.setEvent("Realsense.CAPTURE")
            while manager.getEvent("Realsense.CAPTURE"):
                sleep(0.1)
            result = parent_conn.recv()
            print(f"Capture complete: {result}")
            sleep(5)

        except KeyboardInterrupt:
            manager.kill()
            parent_conn.close()
            child_conn.close()
            raise SystemExit(0)
