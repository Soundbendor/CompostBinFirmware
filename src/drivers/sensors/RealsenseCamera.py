""" "
Will Richards, Oregon State University, 2024

Abstraction layer for the D405/D401 Intel Realsense depth camera
"""

import logging
from multiprocessing import Event
from time import gmtime, strftime, time

import numpy as np
from PIL import Image
import pyrealsense2 as rs

from drivers.DriverBase import DriverBase


def _build_jet_lut_rgb() -> np.ndarray:
    xp = (0.0, 0.125, 0.375, 0.625, 0.875, 1.0)
    v = np.linspace(0.0, 1.0, 256)
    r = np.rint(np.interp(v, xp, (0.0, 0.0, 0.0, 1.0, 1.0, 0.5)) * 255.0).astype(
        np.uint8
    )
    g = np.rint(np.interp(v, xp, (0.0, 0.0, 1.0, 1.0, 0.0, 0.0)) * 255.0).astype(
        np.uint8
    )
    b = np.rint(np.interp(v, xp, (0.5, 1.0, 1.0, 0.0, 0.0, 0.0)) * 255.0).astype(
        np.uint8
    )
    return np.stack((r, g, b), axis=1)


_JET_LUT_RGB = _build_jet_lut_rgb()


def _scale_depth_to_uint8(depth_image: np.ndarray, alpha: float = 0.03) -> np.ndarray:
    return np.clip(np.rint(np.abs(depth_image) * alpha), 0, 255).astype(np.uint8)


def _colorize_depth_rgb(depth_image: np.ndarray, alpha: float = 0.03) -> np.ndarray:
    return _JET_LUT_RGB[_scale_depth_to_uint8(depth_image, alpha=alpha)]


def _save_rgb_jpeg(rgb_image: np.ndarray, output_path: str) -> None:
    Image.fromarray(np.ascontiguousarray(rgb_image), mode="RGB").save(
        output_path, format="JPEG", quality=95
    )


class RealsenseCam(DriverBase):
    """
    Construct a new instance of the camera
    """

    def __init__(self, controllerPipe, width=640, height=480, fps=30):
        super().__init__("Realsense")

        # Set loop time to be 0 because it will block automatically
        self.loopTime = 0.15
        self.framerate = fps
        self.camera_width = width
        self.camera_height = height

        # Realsense paramters
        self.realsense_pipeline = None
        self.realsense_config = None
        self.realsense_colorizer = None
        self.realsense_pointcloud = None
        self.realsense_align = None
        self.controllerConnection = controllerPipe

        # for dev in rs.context().query_devices():
        #     dev.hardware_reset()

        # List of events to hold
        self.events = {"CAPTURE": Event()}

    """
    Initialize our realsense camera streams for both color and depth
    """

    def initialize(self):
        self.realsense_pipeline = rs.pipeline()
        self.realsense_config = rs.config()
        self.realsense_colorizer = rs.colorizer()
        self.realsense_pointcloud = rs.pointcloud()
        self.realsense_align = rs.align(rs.stream.color)

        self.realsense_config.enable_stream(
            rs.stream.color,
            self.camera_width,
            self.camera_height,
            rs.format.bgr8,
            self.framerate,
        )
        self.realsense_config.enable_stream(
            rs.stream.depth,
            self.camera_width,
            self.camera_height,
            rs.format.z16,
            self.framerate,
        )

        try:
            self.realsense_profile = self.realsense_pipeline.start(
                self.realsense_config
            )

            # print(self.realsense_profile.get_device().query_sensors()[0].get_option_range(rs.option.exposure))
            # for option in self.realsense_profile.get_device().query_sensors()[0].get_supported_options():
            #     print(option)
            #     print(self.realsense_profile.get_device().query_sensors()[0].get_option_range(option))
            #     print("")

            # self.realsense_profile.get_device().query_sensors()[0].set_option(rs.option.enable_auto_exposure, True)
            # self.realsense_profile.get_device().query_sensors()[0].set_option(rs.option.brightness, 0)
            # #self.realsense_profile.get_device().query_sensors()[0].set_option(rs.option.contrast, 50)
            # self.realsense_profile.get_device().query_sensors()[0].set_option(rs.option.gain, 64)
            # self.realsense_profile.get_device().query_sensors()[0].set_option(rs.option.hdr_enabled, False)
            # self.realsense_profile.get_device().query_sensors()[0].set_option(rs.option.visual_preset, 5)
            # self.realsense_profile.get_device().query_sensors()[0].set_option(rs.option.exposure, 165000)
        except RuntimeError as e:
            logging.error(f"An Error occurred: {e}")
            self.initialized = False
            return

        # Turn off auto white balance to ensure the colors remain true and not "warm"
        self.realsense_profile.get_device().query_sensors()[0].set_option(
            rs.option.enable_auto_white_balance, False
        )

        logging.info("Successfully initialized realsense camera!")
        self.initialized = True
        self.data["initialized"].value = 1

    """
    Check if the CAPTURE event was triggered this cycle and if so we want to collect our depthImage, colorImage and .ply depth file
    """

    def measure(self) -> None:

        # If a capture event was triggered we want to grab the current frames from the camera
        if self.getEvent("CAPTURE").is_set():
            # If the device didn't initialize we want to clear the capture so we don't hang forever
            if not self.initialized:
                self.getEvent("CAPTURE").clear()
                return

            # Attempt to retrive the most recent frame from the realsense camera
            capSuccsess, frames = self.realsense_pipeline.try_wait_for_frames()

            if capSuccsess:
                # Actually pull the frames out of our wait attempt and verify they are valid

                aligned_frames = self.realsense_align.process(frames)

                depth_frame = aligned_frames.get_depth_frame()
                color_frame = aligned_frames.get_color_frame()

                if depth_frame and color_frame:
                    # Create the names for each of the files that will be saved
                    currentTime = time()
                    fileNames = {
                        "topologyMap": self._formatFileName("depth.ply", currentTime),
                        "depthImage": self._formatFileName(
                            "depthImage.jpg", currentTime
                        ),
                        "colorImage": self._formatFileName(
                            "colorImage.jpg", currentTime
                        ),
                    }

                    # Convert our images into array's and colorize the depth map
                    colorized = self.realsense_colorizer.process(frames)
                    depth_image = np.asanyarray(depth_frame.get_data())
                    color_image = np.asanyarray(color_frame.get_data())
                    depth_rgb = _colorize_depth_rgb(depth_image, alpha=0.03)

                    # Generate our .ply file and save our images to the disk
                    self.realsense_pointcloud.map_to(color_frame)
                    points = self.realsense_pointcloud.calculate(depth_frame)

                    # Export .ply file
                    points.export_to_ply(fileNames["topologyMap"], color_frame)

                    _save_rgb_jpeg(depth_rgb, fileNames["depthImage"])
                    # color_frame uses rs.format.bgr8; convert BGR -> RGB before saving JPEG.
                    _save_rgb_jpeg(color_image[..., ::-1], fileNames["colorImage"])
                    self.controllerConnection.send(fileNames)
                    logging.info("Captured frames successfully!")

                    # Only clear capture event on successful retrieval
                    self.getEvent("CAPTURE").clear()

                else:
                    logging.warn("Unable to retrieve frame(s)")

            else:
                logging.error("Failed to retrieve last frame")

    """
    Release RealSense pipeline on shutdown
    """

    def kill(self):
        try:
            if self.realsense_pipeline:
                self.realsense_pipeline.stop()
        except RuntimeError as e:
            logging.error(f"An error occurred: {e}")

    """
    Given a generic file name like colorImage.jpg format it to be saved in ../data/colorImage_2024-04-16--19--00-12.jpg
    """

    def _formatFileName(self, fileName: str, currentTime):
        fileNameSplit = fileName.split(".")
        outputFile = strftime(
            f"../data/{fileNameSplit[0]}_%Y-%m-%d--%H-%M-%S.{fileNameSplit[1]}",
            gmtime(currentTime),
        )
        return outputFile

    def _exportRGBD(self, points, color_image, fileNames):
        vtx = np.asanyarray(points.get_vertices())
        rgbd_tensor = np.zeros((self.camera_height, self.camera_width, 4), np.int32)

        r, g, b = color_image[:, :, 0], color_image[:, :, 1], color_image[:, :, 2]
        # For each line in the
        totalIndex = 0
        for vertical in range(self.camera_height):
            for horizontal in range(self.camera_width):
                rgbd_tensor[vertical][horizontal][0] = int(r[vertical][horizontal])
                rgbd_tensor[vertical][horizontal][1] = int(g[vertical][horizontal])
                rgbd_tensor[vertical][horizontal][2] = int(b[vertical][horizontal])
                rgbd_tensor[vertical][horizontal][3] = int((vtx[totalIndex][2] * 1000))
                totalIndex += 1
        with open(fileNames["RGBDTensor"], "wb") as f:
            np.save(f, rgbd_tensor)
