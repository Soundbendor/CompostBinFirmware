#!../../venv/bin/python
from time import sleep, time
import os

from helpers import Logging, CalibrationLoader
from drivers.DriverManager import DriverManager
from drivers.sensors.NAU7802 import NAU7802
from drivers.sensors.LidSwitch import LidSwitch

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
        output.write(
            "time,weight_g,raw_adc,weight_stddev_g,settled,healthy,lid_state\n"
        )

    while True:
        try:
            with open("../../data/weightTest.csv", "a", encoding="utf-8") as output:
                lidState = "0"
                if manager.getEvent("LidSwitch.LID_CLOSED"):
                    lidState = "-250"
                    manager.clearEvent("LidSwitch.LID_CLOSED")
                elif manager.getEvent("LidSwitch.LID_OPENED"):
                    lidState = "250"
                    manager.clearEvent("LidSwitch.LID_OPENED")

                jsonOut = manager.getJSON()
                nau = jsonOut["NAU7802"]["data"]
                output.write(
                    f"{time()},{nau['weight']},{nau['raw_adc']},"
                    f"{nau['weight_stddev']},{nau['settled']},{nau['healthy']},{lidState}\n"
                )
            sleep(0.1)
        except KeyboardInterrupt:
            manager.kill()
            break
