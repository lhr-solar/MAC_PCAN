"""Pure-Python PCAN-USB driver for macOS (replaces MacCAN/PCBUSB). Needs: pip3 install pyusb libusb-package"""
from .bittiming import BitTiming, calc, exact_rates, parse_bitrate, parse_timing
from .bus import PCANUSB, CanError, DeviceNotFound, list_devices
from .protocol import BUS_OFF, ERROR_ACTIVE, ERROR_PASSIVE, ERROR_WARNING, Event, Message

__all__ = ["PCANUSB", "BitTiming", "Message", "Event", "CanError", "DeviceNotFound", "calc",
           "exact_rates", "parse_bitrate", "parse_timing", "list_devices",
           "ERROR_ACTIVE", "ERROR_WARNING", "ERROR_PASSIVE", "BUS_OFF"]
