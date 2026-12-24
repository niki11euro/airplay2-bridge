"""Execute the full test suite with network restricted to IPv4 loopback."""
from ipaddress import IPv4Address
import socket
import sys
import unittest

LOOPBACK = str(IPv4Address(socket.INADDR_LOOPBACK))


def offline(event, args):
    if event in ("socket.connect","socket.bind","socket.sendto") and args[-1][0]!=LOOPBACK:
        raise RuntimeError("The simulation must stay on loopback")


if __name__=="__main__":
    sys.addaudithook(offline)
    suite=unittest.defaultTestLoader.discover("experimental",top_level_dir=".")
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
