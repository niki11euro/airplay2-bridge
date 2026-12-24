"""Experimental, manually armed companion to the Home Assistant bridge."""
import argparse
import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import sys
import time
from urllib.parse import urlsplit

from aiosendspin.client import PairingSupport
from aiosendspin.noise import Identity, FileClientPairingStore

from .companion import stored_identity
from .dlna_control import DlnaControl, _field, _validate
from .relay import player, Relay, CONTENT


def args_for(argv):
    p=argparse.ArgumentParser(description="DigitRadio 580 · Sendspin-Versuch, kein Autostart")
    p.add_argument("--description", required=True, help="Lokale UPnP-Gerätebeschreibung des Radios")
    p.add_argument("--observe-seconds", default=0, type=int, choices=range(121), metavar="0..120")
    p.add_argument("--arm", action="store_true", help="Wiedergabe für einen Test explizit zulassen")
    p.add_argument("--bind", help="Eigene IPv4 im lokalen Netz")
    p.add_argument("--server", help="Sendspin-Server als ws://IPv4:Port/sendspin")
    p.add_argument("--state-dir", type=Path, help="Eigener privater Ordner für die Testidentität")
    p.add_argument("--pair",action="store_true", help="Kopplung am Terminal starten")
    p.add_argument("--codec",choices=CONTENT,default="l16")
    p.add_argument("--output-delay-ms", type=int, metavar="0..5000")
    p.add_argument("--cold-ms", type=int, default=1600, metavar="0..5000")
    args=p.parse_args(argv)
    _validate(args.description,loopback=True)
    if args.arm:
        if not (args.server and args.bind and args.state_dir) or args.observe_seconds:
            p.error("--arm braucht --bind, --server und --state-dir, ohne --observe-seconds")
        if not (0 <= args.cold_ms <= 5000 and
                (args.output_delay_ms is None or 0 <= args.output_delay_ms <= 5000)):
            p.error("Zeitwerte außerhalb des erlaubten Bereichs")
        _validate("http://"+args.bind+"/", loopback=True)
        s=urlsplit(args.server)
        if (s.scheme != "ws" or not s.port or s.path != "/sendspin" or s.query
                or s.fragment or not args.server.startswith("ws://")):
            p.error("Lokalen Sendspin-Endpunkt angeben")
        _validate("http://" + s.netloc + "/",loopback=True)
        if args.pair and not sys.stderr.isatty():
            p.error("Kopplung nur am lokalen Terminal")
    elif args.pair:
        p.error("--pair ist nur im manuellen Versuch möglich")
    return args


async def show(code, *, grouped):
    if grouped and sys.stderr.isatty():
        print("Sendspin-Kopplung",grouped,file=sys.stderr,flush=True)


async def observe(device,seconds):
    """Report only positions and request times. Never emit metadata or media URIs."""
    state=await device._state()
    print("DigitRadio580",state,flush=True)
    if not seconds or state != "PLAYING":
        return
    t0=time.monotonic()
    uri=None
    while time.monotonic()-t0 < seconds:
        start=time.monotonic()
        result=await device._action("GetPositionInfo")
        end=time.monotonic()
        track=_field(result, "TrackURI")
        if uri is not None and uri != track:
            break
        uri=track
        position=_field(result,"RelTime")
        if not all(c in "0123456789:." for c in position) or len(position)>30:
            print("Keine verwertbare Zeitangabe")
            break
        print(round(start-t0,4),round(end-t0,4),position,flush=True)
        await asyncio.sleep(.30)


async def run(args):
    async with DlnaControl(args.description,expected_model="DigitRadio580") as device:
        if not args.arm:
            return await observe(device,args.observe_seconds)
        folder=args.state_dir
        identity=stored_identity(folder)
        store=await FileClientPairingStore.open(folder/"pairings.json")
        delayfile=folder/(args.codec+".ms")
        delay=args.output_delay_ms
        if delay is None:
            if not delayfile.exists():
                raise ValueError("Specify --output-delay-ms for this path")
            delay=float(delayfile.read_text())
        def remember(ms):
            temp=delayfile.with_suffix(".tmp")
            temp.write_text(str(float(ms)))
            os.replace(temp,delayfile)
        support=PairingSupport(pairing_code_display=show, offer_static_pairing_code=False)
        c=player(identity,store,delay_ms=delay,cold_ms=args.cold_ms,pairing=support)
        c.add_output_delay_listener(remember)
        if args.pair:
            c.open_pairing_window()
        end=asyncio.Event()
        loop=asyncio.get_running_loop()
        for sig in (signal.SIGINT,signal.SIGTERM):
            loop.add_signal_handler(sig,end.set)
        c.add_disconnect_listener(end.set)
        peer=urlsplit(args.description).hostname
        async with Relay(c,device,args.bind,peer,codec=args.codec,observe=True) as relay:
            try:
                async with asyncio.timeout(140 if args.pair else 15):
                    await c.connect(args.server)
                remember(c.output_delay_ms)
                print("Sendspin verbunden. Strg+C beendet den Versuch.",flush=True)
                while not end.is_set():
                    try:
                        await asyncio.wait_for(end.wait(),10.)
                    except TimeoutError:
                        print(json.dumps(asdict(relay.stats)),flush=True)
            finally:
                await c.disconnect()
                print(json.dumps(asdict(relay.stats)),flush=True)


if __name__=="__main__":
    os.umask(0o077)
    try:
        asyncio.run(run(args_for(sys.argv[1:])))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        sys.exit("Versuch beendet ("+type(exc).__name__+"). Geräteadresse, Zustand und Kopplung prüfen.")
