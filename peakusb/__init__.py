"""PCAN-USB on macOS, Linux and Windows.

    peakusb.open_bus(500_000)            python-can Bus using the right driver for this OS
    can.Bus(interface="peakusb", ...)    the libusb driver as a python-can interface
    peakusb.PCANUSB(...)                 the libusb driver directly
"""
from .bittiming import BitTiming, calc, exact_rates, parse_bitrate, parse_timing
from .bus import PCANUSB, CanError, DeviceNotFound, list_devices
from .link import Link, default_interface, open_bus
from .protocol import BUS_OFF, ERROR_ACTIVE, ERROR_PASSIVE, ERROR_WARNING, Event, Message

__all__ = ["PCANUSB", "Link", "open_bus", "default_interface", "BitTiming", "Message", "Event",
           "CanError", "DeviceNotFound", "calc", "exact_rates", "parse_bitrate", "parse_timing",
           "list_devices", "ERROR_ACTIVE", "ERROR_WARNING", "ERROR_PASSIVE", "BUS_OFF"]
