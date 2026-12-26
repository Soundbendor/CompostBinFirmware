#!../../venv/bin/python
from time import sleep
import os

from helpers import Logging, CalibrationLoader
from drivers.DriverManager import DriverManager
from drivers.sensors.NAU7802 import NAU7802

if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    logger = Logging()
    calibration = CalibrationLoader("../CalibrationDetails.json")
    manager = DriverManager(
        NAU7802(
            calibration.get("NAU7802_CALIBRATION_FACTOR"),
            data_dir="../../data",
            fallback_file="../CalibrationDetails.json",
        )
    )

    while True:
        try:
            print(manager.getJSON())
            sleep(1)
        except KeyboardInterrupt:
            manager.kill()
            break
