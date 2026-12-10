import json
import logging
import os
import socket
import sys
import uuid
from csv import excel_tab
from time import time

import httpx

from drivers.DeviceKeyManager import DeviceKeyManager


TWO_HOURS_SECONDS = 7200
# TWO_HOURS_SECONDS = 20


def read_cpu_serial(cpuinfo_path: str = "/proc/cpuinfo") -> str:
    """
    Get the serial number of this specific Raspberry Pi by querying /proc/cpuinfo.
    """
    cpuserial = "0000000000000000"
    try:
        with open(cpuinfo_path, "r") as f:
            for line in f:
                if line[0:6] == "Serial":
                    cpuserial = line[10:26]
    except Exception:
        cpuserial = "ERROR000000000"

    return cpuserial


class TimeHelper:
    def __init__(self):
        self.lastTime = time()

    """
    Check to see if we have reached the two hour interval and should trigger the collection

    :return A bool representing if our 2 hour interval is up
    """

    def twoHourInterval(self) -> bool:
        currentTime = int(time())
        if (currentTime % TWO_HOURS_SECONDS) == 0 and currentTime != self.lastTime:
            self.lastTime = currentTime
            return True
        return False


"""
General wrapper for initializing logging formats and file storage
"""


class Logging:
    """
    Configure logging format and output type based on arguments passed to the program

    LOG_LEVEL overrides the default INFO or WARNING verbosity.
    An optional first command-line argument enables file output as well.

    :param verbose: Whether to include INFO messages by default.
    """

    def __init__(self, verbose=True):
        level = os.getenv("LOG_LEVEL", "INFO" if verbose else "WARNING").upper()
        handlers = [logging.StreamHandler(sys.stdout)]
        if len(sys.argv) > 1:
            handlers.append(logging.FileHandler(sys.argv[1]))

        logging.basicConfig(
            level=level,
            format=(
                "%(asctime)s [%(processName)s:%(process)d] "
                "[%(filename)s:%(funcName)s:%(lineno)d] "
                "[%(levelname)s] %(message)s"
            ),
            handlers=handlers,
            force=True,
        )


"""
Load sensor calibration details from a given file 
"""


class CalibrationLoader:
    """
    Create a new instance of our calibration data loader

    :param file: The name of the JSON file our calibration data is stored in
    """

    def __init__(self, file="CalibrationDetails.json"):
        logging.info(f"Retrieving calibration details from file: {file}")

        # Attempt to open the file and convert the contents to JSON object
        with open(file, "r") as f:
            self.data = json.load(f)
            logging.info("Succsessfully loaded calibration details!")

    """
    Retrieve the given calibration data

    :param field: The key name where the calibration data is stored
    """

    def get(self, field):
        return self.data[field]


"""
Handles requests to remote APIs (S3 and FastAPI)
"""


class RequestHandler:
    def __init__(self, dataDir="../data", key_manager: DeviceKeyManager | None = None):
        self.dataDir = dataDir
        self.serial = self._getSerial()
        self.key_manager = key_manager or DeviceKeyManager(data_dir=self.dataDir)
        self.updateAPICreds()

        logging.basicConfig(
            format="%(levelname)s [%(asctime)s] %(name)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            level=logging.DEBUG,
        )

    """
    Check to see if our bucket can communicate with the internet at all, effictvely ping 8.8.8.8
    """

    def checkNetworkConnection(self, host="8.8.8.8", port=53, timeout=3) -> bool:
        try:
            socket.setdefaulttimeout(timeout)
            socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect((host, port))
            return True
        except socket.error as ex:
            logging.error(f"Failed to connect to {host}: {ex}")
            return False

    """
    Ensure a valid API key is available from env, persisted storage, or self-enrollment
    """

    def ensureAPIKey(self, *, force_retry: bool = False):
        key = self.key_manager.ensure_api_key(
            device_id=str(self.serial),
            endpoint_url=self.endpoint,
            force_retry=force_retry,
        )
        self.apiKey = key
        return self.apiKey

    """
    Get the currently set API key
    """

    def getAPIKey(self):
        return self.ensureAPIKey()

    """
    Test method to verify our API key is functioning

    :param apiKey: Our API Key used to authenticate with our API
    """

    def sendHeartbeat(self):
        if not self.endpoint:
            logging.error("Cannot send heartbeat: API endpoint is not configured.")
            return False
        endpoint = self.endpoint + "/api/health/heartbeat"
        client = httpx.Client(verify=False)

        # Attempt to send the packet
        failed = False
        try:
            response = client.get(endpoint).json()
        except Exception as e:
            logging.error(f"Exception occurred while sending hearbeat: {e}")
            return False
            client.close()
        finally:
            client.close()

        if "is_alive" in response and response["is_alive"] == True:
            logging.info("Succsessfully recieved hearbeat!")

            return True
        else:
            logging.error("Failed to recieive heartbeat from server!")
            return False

    """
    Request that the API credentials be updated to the most recent ones stored in the environment or persisted file
    """

    def updateAPICreds(self):
        self.apiKey = self.key_manager.get_existing_key()
        endpoint = (os.getenv("ENDPOINT") or "").strip()
        self.port = (os.getenv("PORT") or "").strip() or None
        if endpoint and self.port:
            self.endpoint = f"https://{endpoint}:{self.port}"
        elif endpoint:
            self.endpoint = f"https://{endpoint}"
        else:
            self.endpoint = None

    """
    Send a secure heartbeat request to the API
    """

    def sendSecureHeartbeat(self):
        if not self.endpoint:
            logging.error("Cannot send secure heartbeat: API endpoint is not configured.")
            return False
        api_key = self.ensureAPIKey()
        if not api_key:
            logging.error("Cannot send secure heartbeat: FastAPI key unavailable.")
            return False

        endpoint = self.endpoint + "/api/health/secure_heartbeat"
        headers = {
            "token": api_key,
        }
        client = httpx.Client(verify=False)
        try:
            response = client.get(endpoint, headers=headers).json()
        except Exception as e:
            logging.error(f"Exception occurred while sending hearbeat: {e}")
            client.close()
            return False
        finally:
            client.close()

        if "is_alive" in response and response["is_alive"] == True:
            logging.info("Succsessfully recieved hearbeat!")
            return True
        else:
            logging.error("Failed to recieive heartbeat from server!")
            return False

    def sendAPIRequest(self, fileNames: dict, data: dict):
        if not self.endpoint:
            logging.error("Cannot upload scan: API endpoint is not configured.")
            return (False, -1, "Missing API endpoint")

        api_key = self.ensureAPIKey()
        if not api_key:
            logging.error("Cannot upload scan: FastAPI key unavailable.")
            return (False, -1, "Missing FastAPI key")

        endpoint = self.endpoint + "/api/scan"

        # Get current timestamp
        # Create file names for colorImage, depthImage, heatmapImage, topologyMap, and voiceRecording

        basenames = {k: os.path.basename(v) for k, v in fileNames.items()}
        headers = {
            "token": api_key,
            "accept": "application/json",
        }

        payload = {
            "colorImage": str(basenames["colorImage"]),
            "depthImage": str(basenames["depthImage"]),
            "heatmapImage": str(basenames["heatmapImage"]),
            "topologyMap": str(basenames["topologyMap"]),
            "voiceRecording": str(basenames["voiceRecording"]),
            "total_weight": float(data["NAU7802"]["data"]["weight"]),
            "weight_delta": float(data["NAU7802"]["data"]["weight_delta"]),
            "temperature": float(data["BME688"]["data"]["temperature(c)"]),
            "pressure": float(data["BME688"]["data"]["pressure(kpa)"]),
            "humidity": float(data["BME688"]["data"]["humidity(%rh)"]),
            "iaq": float(data["BME688"]["data"]["iaq"]),
            "co2_eq": float(data["BME688"]["data"]["CO2-eq"]),
            "tvoc": float(data["BME688"]["data"]["bVOC-eq"]),
            "transcription": str(data["SoundController"]["data"]["TranscribedText"]),
            "userTrigger": bool(data["DriverManager"]["data"]["userTrigger"]),
            "deviceID": str(self.serial),
            "commitID": None,
            "balena_uuid": (os.getenv("BALENA_DEVICE_UUID") or "").strip() or None,
        }
        data = {"data": json.dumps(payload)}

        file_keys = [
            "colorImage",
            "depthImage",
            "heatmapImage",
            "topologyMap",
            "voiceRecording",
        ]
        files = [("files", open(fileNames[k], "rb")) for k in file_keys]

        with httpx.Client(headers=headers, timeout=60, verify=False) as client:
            try:
                response = client.post(
                    endpoint,
                    files=files,
                    data=data,
                )
            except Exception as e:
                logging.error(f"Exception occurred while sending API request: {e}")
                return (False, -1, str(e))

            try:
                response_json = response.json()
            except ValueError:
                response_json = {}

            if isinstance(response_json, dict) and response_json.get("status") is True:
                logging.info("Data successfully uploaded!")
                return (True, response.status_code, response.text)
            else:
                logging.error(
                    "Failed to upload data to API (HTTP %s).", response.status_code
                )
                return (False, response.status_code, response.text)

    """
    Get the serial number of this specific raspberry Pi by querying /proc/cpuinfo
    """

    def _getSerial(self):
        return read_cpu_serial()
