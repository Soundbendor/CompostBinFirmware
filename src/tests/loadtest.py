#!../../venv/bin/python
import os
from time import sleep, time

from drivers.DriverManager import DriverManager
from drivers.sensors.LidSwitch import LidSwitch
from drivers.sensors.NAU7802 import NAU7802
from helpers import CalibrationLoader, Logging

if __name__ == "__main__":
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    logger = Logging()
    calibration = CalibrationLoader("../CalibrationDetails.json")
    manager = DriverManager(
        NAU7802(
            calibration.get("NAU7802_CALIBRATION_FACTOR"),
            data_dir="../../data",
            fallback_file="../CalibrationDetails.json",
        ),
        LidSwitch(),
    )
    with open("../../data/weightTest.csv", "w", encoding="utf-8") as output:
        output.write("time,weight_g,raw_adc,weight_stddev_g,settled,healthy,lid_state\n")
        output.flush()
        try:
            while True:
                lid_state = "0"
                if manager.getEvent("LidSwitch.LID_CLOSED"):
                    lid_state = "-250"
                    manager.clearEvent("LidSwitch.LID_CLOSED")
                elif manager.getEvent("LidSwitch.LID_OPENED"):
                    lid_state = "250"
                    manager.clearEvent("LidSwitch.LID_OPENED")

                json_out = manager.getJSON()
                nau = json_out["NAU7802"]["data"]
                output.write(
                    f"{time()},{nau['weight']},{nau['raw_adc']},"
                    f"{nau['weight_stddev']},{nau['settled']},{nau['healthy']},{lid_state}\n"
                )
                output.flush()
                sleep(0.1)
        except KeyboardInterrupt:
            manager.kill()
