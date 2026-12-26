#!../venv/bin/python

"""
Will Richards, Oregon State University, 2023

Detection Loop for all Binsight Devices

Records data when the lid is opened and then closed
"""

import os
import signal
from time import sleep

from drivers.MainController import MainController
from helpers import Logging


def _handle_sigterm(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def main():
    # Change our current working directory to this file so our relative paths still work no matter where this file was called from
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    signal.signal(signal.SIGTERM, _handle_sigterm)

    # Create the instance of our controller
    controller = MainController()
    
    # Register a callback for when the lid is closed so we can sample our data
    while(True):
        try:
            controller.handleCallbacks()
            sleep(0.05)
           
        # On keyboard interrupt we want to cleanly exit
        except KeyboardInterrupt:
            controller.kill()
            break

if __name__ == "__main__":
    logger = Logging(verbose=True)
    main()
