#!../../venv/bin/python
from time import sleep
from pathlib import Path
import os
import multiprocessing

from helpers import Logging
from drivers.DriverManager import DriverManager
from drivers.sensors.SoundController import SoundController

if __name__ == "__main__":
    # Change our current working directory to this file so our relative paths still work no matter where this file was called from
    path = Path(__file__)
    os.chdir(path.parent.absolute().parent.absolute())

    logger = Logging()
    soundControllerQueue = multiprocessing.Queue()
    manager = DriverManager(SoundController(soundControllerQueue, muted=False))
    while True:
        try:
            manager.setEvent("SoundController.RECORD")
            while manager.getEvent("SoundController.RECORD"):
                sleep(0.2)

            result = soundControllerQueue.get()
            audio = result.get("audio") if isinstance(result, dict) else None
            samples = getattr(audio, "size", 0) if audio is not None else 0
            print(f"Captured {samples} in-memory samples at {result.get('sample_rate')} Hz")
        except KeyboardInterrupt:
            break

    manager.kill()
    exit(0)