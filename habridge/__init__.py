"""ha-bridge-py: a dependency-free Python reimplementation of ha-bridge.

It emulates a Philips Hue bridge over SSDP/UPnP so Amazon Alexa can discover
and control it locally, and forwards each virtual light/switch to real HTTP
backends (ha-bridge style on_url / off_url / dim_url templates).

Only the Python standard library is used.

Functions:
    (none — this package marker only exposes ``__version__``)
"""

__version__ = "0.1.0"