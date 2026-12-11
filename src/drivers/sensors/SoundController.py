"""
Will Richards, Oregon State University, 2023

Wrapper for Microphone and Audio output to be threadified to avoid truly blocking the main thread
"""

import logging
import os
import subprocess
import time
from multiprocessing import Event, Value

from drivers.DriverBase import DriverBase
from drivers.sensors.Microphone import Microphone
from drivers.sensors.Speaker import Speaker


class SoundController(DriverBase):
    """
    Create a new SoundController device to manage our microphone and speaker

    :param soundControllerQueue: A multiprocessing.Queue used to return captured in-memory audio to the main process
    :param muted: Whether spoken prompts are initially muted
    :param record_duration: Fallback recording duration in seconds if live VAD is unavailable
    """

    def __init__(self, soundControllerQueue, muted=False, record_duration=4):
        super().__init__("SoundController")

        # Create our new mic and speaker instances
        self.microphone = Microphone(record_duration)
        self.speaker = Speaker()
        self.soundControllerQueue = soundControllerQueue
        self.alsaSoundCardNum = 0
        self.isMuted = muted

        # Set our loop time to 0.05 cause we dont need super fast looping
        self.loopTime = 0.05

        self.events = {
            "RECORD": Event(),
            "WAIT_FOR_BLUETOOTH": Event(),
            "NO_WIFI": Event(),
            "CONNECTED_TO_WIFI": Event(),
            "BLUETOOTH_STOPPED": Event(),
            "MUTED": Event(),
            "UNMUTED": Event(),
            "FAILED_TO_UPLOAD": Event(),
            "SERVER_ERROR": Event(),
            "STOP_RECORDING": Event(),
            "CLOSE_LID_TO_TARE": Event(),
        }

    """
    Mute both the speaker and microphone to avoid feedback and then initialize our microphone
    """

    def initialize(self):
        self.muteMic()
        self.muteSpeaker()
        self.speaker.initialize()
        self.microphone.initialize()
        self.initialized = True
        self.data["initialized"].value = 1

    """
    Mute the speaker attatched to the waveshare adapter
    """

    def muteSpeaker(self):
        self.speaker.muteSpeaker(self.alsaSoundCardNum)

    """
    Unmute the speaker attatched to the waveshare adapter
    """

    def unmuteSpeaker(self):
        self.speaker.unmuteSpeaker(self.alsaSoundCardNum)

    """
    Mute the mic attatched to the waveshare adapter
    """

    def muteMic(self):
        with open(os.devnull, "wb") as devnull:
            for card in range(self.alsaSoundCardNum, 8):
                try:
                    subprocess.check_call(
                        [
                            "/usr/bin/amixer",
                            "-c",
                            str(card),
                            "sset",
                            "Mic",
                            "mute",
                        ],
                        stdout=devnull,
                        stderr=subprocess.STDOUT,
                    )
                    self.alsaSoundCardNum = card
                    return
                except subprocess.CalledProcessError:
                    continue
                except FileNotFoundError:
                    logging.warning("amixer not found; unable to mute Mic.")
                    return
                except KeyboardInterrupt:
                    return
        logging.warning(
            "Unable to mute Mic on ALSA cards %d..7.", self.alsaSoundCardNum
        )

    """
    Unmute the mic attatched to the waveshare adapter
    """

    def unmuteMic(self):
        with open(os.devnull, "wb") as devnull:
            try:
                subprocess.check_call(
                    [
                        "/usr/bin/amixer",
                        "-c",
                        str(self.alsaSoundCardNum),
                        "sset",
                        "Mic",
                        "unmute",
                    ],
                    stdout=devnull,
                    stderr=subprocess.STDOUT,
                )
            except (subprocess.CalledProcessError, FileNotFoundError) as exc:
                logging.warning(
                    "Unable to unmute Mic on ALSA card %d: %s",
                    self.alsaSoundCardNum,
                    exc,
                )

    """ 
    Unmutes the speaker plays a sound and then mutes it again
    NOTE: We must mute and unmute the speaker and micophpone channels otherwise the cause huge amounts of deafening feedback

    :param clip: File path to the clip we want to play
    """

    def playClip(self, clip):
        self.unmuteSpeaker()
        self.speaker.playClip(clip)
        self.muteSpeaker()

    """
    If a capture request was recieved we want to play the audio and then record a clip until a non-silent clip is recieved
    """

    def measure(self):
        if self.events["CONNECTED_TO_WIFI"][0].is_set() and not self.isMuted:
            self.playClip("../media/connectionSuccessful.wav")
            self.events["CONNECTED_TO_WIFI"][0].clear()
        elif self.events["NO_WIFI"][0].is_set() and not self.isMuted:
            self.playClip("../media/noWifi.wav")
            self.events["NO_WIFI"][0].clear()
        elif self.events["WAIT_FOR_BLUETOOTH"][0].is_set() and not self.isMuted:
            self.playClip("../media/bluetoothEnabled.wav")
            self.events["WAIT_FOR_BLUETOOTH"][0].clear()
        elif self.events["BLUETOOTH_STOPPED"][0].is_set() and not self.isMuted:
            self.playClip("../media/bluetoothTerminated.wav")
            self.events["BLUETOOTH_STOPPED"][0].clear()
        elif self.events["MUTED"][0].is_set() and not self.isMuted:
            self.playClip("../media/muted.wav")
            self.isMuted = True
            self.events["MUTED"][0].clear()
        elif self.events["UNMUTED"][0].is_set() and self.isMuted:
            self.playClip("../media/unmuted.wav")
            self.isMuted = False
            self.events["UNMUTED"][0].clear()
        elif self.events["FAILED_TO_UPLOAD"][0].is_set() and not self.isMuted:
            self.playClip("../media/failedToUpload.wav")
            self.events["FAILED_TO_UPLOAD"][0].clear()
        elif self.events["SERVER_ERROR"][0].is_set() and not self.isMuted:
            self.playClip("../media/internalServerError.wav")
            self.events["SERVER_ERROR"][0].clear()
        elif self.events["STOP_RECORDING"][0].is_set() and not self.isMuted:
            self.playClip("../media/stopRecording.wav")
            self.events["STOP_RECORDING"][0].clear()
        if self.events["CLOSE_LID_TO_TARE"][0].is_set() and not self.isMuted:
            self.playClip("../media/closeLidToTare.wav")
            self.events["CLOSE_LID_TO_TARE"][0].clear()
        elif self.events["RECORD"][0].is_set():

            if not self.isMuted:
                self.playClip("../media/itemRequest.wav")

            # Retry microphone capture on stream/device errors; empty arrays represent
            # valid silent captures and do not re-prompt the user.
            gotRecording = False
            retries = 0

            while not gotRecording and retries < 3:

                if not self.isMuted:
                    self.playClip("../media/startRecording.wav")

                self.unmuteMic()
                audio = self.microphone.record()
                self.muteMic()

                if audio is not None:
                    gotRecording = True
                    self.soundControllerQueue.put(
                        {
                            "audio": audio,
                            "sample_rate": self.microphone.sampling_rate,
                        }
                    )
                else:
                    if not self.isMuted:
                        self.playClip("../media/itemRequest.wav")
                    retries += 1

            if not gotRecording:
                self.soundControllerQueue.put(
                    {
                        "audio": None,
                        "sample_rate": self.microphone.sampling_rate,
                    }
                )

            self.events["RECORD"][0].clear()

    """
    Shutdown our microphone and speaker
    """

    def kill(self):
        self.microphone.kill()
        self.speaker.kill()

    """
    Add TranscribedText to our data dictionary that will be populated by the main thread
    """

    def createDataDict(self):
        self.data = {"TranscribedText": "", "initialized": Value("i", 0)}
        return self.data

