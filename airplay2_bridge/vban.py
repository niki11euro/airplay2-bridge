"""PCM to VBAN. No listener and no persistent audio storage."""
import socket
import struct
import time

from directnetwork import LOOPBACK

HEADER = struct.Struct("<4sBBBB16sI")
PACKET = 128 * 8


class Output:
    def __init__(self, stream, port, destination=LOOPBACK):
        self.target = (destination, port)
        self.stream = stream.encode("ascii")
        if not 1 <= len(self.stream) <= 16:
            raise ValueError("Invalid stream name")
        self.sequence = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.sock.bind((LOOPBACK, 0))
        self.begin()

    def boundary(self):
        self.buffer = b""
        self.last = None

    def begin(self):
        self.boundary()
        self.sent = self.drops = self.gaps = 0
        self.max_gap = 0.

    def summary(self):
        return (f"VBAN packets sent {self.sent}, UDP errors {self.drops}, "
                f"send gaps >=100 ms {self.gaps} (max {1000*self.max_gap:.1f} ms)")

    def send(self, data):
        if not data:
            return
        data = self.buffer + data
        size = len(data) - len(data) % PACKET
        self.buffer = data[size:]
        previous = self.sent
        for i in range(0, size, PACKET):
            # rate index 3 = 48 kHz, 128 frames, 2 channels, 32-bit signed LE.
            header = HEADER.pack(b"VBAN", 3, 127, 1, 3, self.stream, self.sequence)
            try:
                self.sock.sendto(header + data[i:i+PACKET], self.target)
            except OSError:
                self.drops += 1
            else:
                self.sent += 1
            self.sequence = (self.sequence + 1) & 0xFFFFFFFF
        if self.sent > previous:
            now = time.monotonic()
            if self.last is not None and now - self.last >= .1:
                self.gaps += 1
                self.max_gap = max(self.max_gap, now - self.last)
            self.last = now

    def close(self):
        self.sock.close()
