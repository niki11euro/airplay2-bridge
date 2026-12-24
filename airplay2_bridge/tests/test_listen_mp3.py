"""Measure the live tap changes through a continuous 320-kbit/s MP3 stream."""
from array import array
import os
import random
import shutil
import struct
import subprocess
import sys
import unittest

from timeline import AuditionDelay, QUANTUM, RATE

FF = os.environ.get("FFMPEG") or shutil.which("ffmpeg")


def convert(data, input_args, output_args):
    return subprocess.run([FF, "-v", "error", *input_args, "-i", "pipe:0",
                           *output_args, "pipe:1"], input=data,
                          stdout=subprocess.PIPE, check=True).stdout


class Mp3Test(unittest.TestCase):
    @unittest.skipUnless(FF, "FFmpeg needed for MP3 transport simulation")
    def test_taps_survive_one_encoder_session(self):
        # A nonrepeating test sequence makes each position identifiable. Keep
        # the encoder and decoder running across all transitions, as on DLNA.
        taps = (0, -10, -20, -10, 0, 10, 20, 10, 0, -320, 500, 0)
        rng = random.Random(220)
        signal = [rng.randrange(-16000,16000) for _ in range((len(taps)+1)*48000)]
        pcm = b"".join(struct.pack("<ii", x*65536,x*65536) for x in signal)
        ring = AuditionDelay(320)
        raw = bytearray()
        for start in range(0,len(pcm),QUANTUM):
            i = start // RATE
            raw.extend(ring.feed(pcm[start:start+QUANTUM], taps[i-1] if i else 0))
        encoded = convert(raw, ["-f","s32le","-ar","48000","-ac","2"],
                          ["-c:a","libmp3lame","-b:a","320k","-f","mp3"])
        decoded = array("h",convert(encoded, ["-f","mp3"],["-ac","1","-ar","48000","-f","s16le"]))
        if sys.byteorder == "big":
            decoded.byteswap()

        # Measure the codec's constant priming delay once; then independently
        # search +/- 50 ms around each expected position to sample precision.
        def peak(i, lag):
            pos = (i+1)*48000 + 24000 - (320+taps[i])*48
            source = signal[pos:pos+1152:9]
            def score(offset):
                start = pos + offset
                return sum(a*b for a,b in zip(source, decoded[start:start+1152:9]))
            return max(range(lag-2400,lag+2401), key=score)
        first = peak(0,320*48)
        observed = [peak(i,first+delta*48)-first for i,delta in enumerate(taps)]
        self.assertEqual(observed, [delta*48 for delta in taps])
