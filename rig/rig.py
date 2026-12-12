"""
Live guitar rig: Squier -> Focusrite -> Python -> headphones/monitors.
The key menu is printed at startup (and again with h).

Turn OFF "Direct Monitor" on the Focusrite or you'll hear your dry signal too.

Real amp captures (optional):
  irs/<Preset>.wav   speaker cab IR for that preset, e.g. irs/SRV.wav (irs/default.wav = all presets)
  python rig.py --setup-nam 1   opens the TONE3000 (Neural Amp Modeler) plugin for preset 1: drag a
                                .nam capture onto a chain block, close the window, and preset 1 uses it
"""
import argparse
import collections
import contextlib
import os
import re
import shutil
import sys
import textwrap
import threading
import time
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
    os.environ.setdefault("SD_ENABLE_ASIO", "1")  # must be set before sounddevice loads PortAudio
else:
    import select
    import termios
    import tty

import numpy as np
import sounddevice as sd
from pedalboard import (Chorus, Clipping, Compressor, Convolution, Delay, Distortion, Gain, HighpassFilter,
                        HighShelfFilter, LadderFilter, Limiter, LowpassFilter, LowShelfFilter, Mix,
                        NoiseGate, Pedalboard, PeakFilter, Phaser, Reverb, load_plugin)
from pedalboard.io import AudioFile, StreamResampler

HERE = Path(__file__).parent
IR_DIR = HERE / "irs"
NAM_DIR = HERE / "nam"
# TONE3000's plugin (the NAM author's "Gateway" build) reads the newer A2 captures; the old
# NeuralAmpModeler 0.7.13 can't. Point at the binary inside the bundle: pedalboard can't scan the folder.
NAM_PLUGIN = (Path(r"C:\Program Files\Common Files\VST3\TONE3000.vst3\Contents\x86_64-win\TONE3000.vst3")
              if sys.platform == "win32" else
              # the same plugin's Mac installer (neuralampmodeler.com/users) names it Gateway.vst3
              next((p for p in (Path("/Library/Audio/Plug-Ins/VST3/TONE3000.vst3"),
                                Path("/Library/Audio/Plug-Ins/VST3/Gateway.vst3")) if p.exists()),
                   Path("/Library/Audio/Plug-Ins/VST3/Gateway.vst3")))

SR = 48000  # replaced by the interface's native rate at startup
# Exit code 11/12 = "restart me on input 1/2"; Guitar Rig.bat watches for it.
RESTART_EXIT_BASE = 10
LOG_FILE = HERE / "rig.log"  # audio events (dropouts, device loss, crashes), for working out what went wrong
DEVICE_LOST_EXIT = 13  # the launcher waits for the interface to come back, then restarts
RESTART_FLAG = HERE / "restart.flag"  # create to make a running rig restart cleanly
QUIT_FLAG = HERE / "quit.flag"        # create to make a running rig quit cleanly
GATE_FLOOR_MAX_DB = -58  # noise gates never close above this (soft playing sits around -50 dBFS)
BLOCK = 128


def cab(cutoff=5000):
    """Speaker cab: thump around 110 Hz, scooped boxiness, presence, and no fizz above the speaker's range."""
    return [
        HighpassFilter(cutoff_frequency_hz=75),
        PeakFilter(cutoff_frequency_hz=110, gain_db=5, q=1.4),
        PeakFilter(cutoff_frequency_hz=400, gain_db=-3, q=1.0),
        PeakFilter(cutoff_frequency_hz=2500, gain_db=3, q=1.2),
        LadderFilter(mode=LadderFilter.Mode.LPF24, cutoff_hz=cutoff, resonance=0.15, drive=1.0),
    ]


def rat(gain_db=32, filter_hz=3000, level_db=-24):
    """ProCo RAT. The op-amp stage gains the highs more than the bass (its feedback legs corner at ~60 Hz and
    ~1.5 kHz) and the LM308 can't keep up with high gain, so the top rolls off; then silicon diodes clip to
    ground hard, and the Filter knob is a plain low-pass (CCW = bright, CW = dark: ~3 kHz is about 11 o'clock)."""
    return [
        HighpassFilter(cutoff_frequency_hz=60),
        HighShelfFilter(cutoff_frequency_hz=1500, gain_db=8),
        Gain(gain_db=gain_db), LowpassFilter(cutoff_frequency_hz=6000),  # gain knob, op-amp running out of speed
        Distortion(drive_db=6), Clipping(threshold_db=-4),  # diodes: hard, a bit of square-wave rasp
        LowpassFilter(cutoff_frequency_hz=filter_hz),  # Filter knob
        Gain(gain_db=level_db),  # Volume
    ]


def sustainer(threshold_db=-42, ratio=8, makeup_db=23):
    """Compressor pedal for sustain (Dyna Comp / CS-3 style): squashes the pick attack and lifts the note as it
    fades, so it rings on longer and drives the amp harder for longer. Slow release so the tail stays lifted.
    The gate first stops it lifting hiss by its full +23 dB too: into the octave fuzz that hiss came out as loud
    sputter between notes (the sub-octave tracker ignores -54 dBFS, and lifted hiss sits above that)."""
    return [NoiseGate(threshold_db=-55, ratio=10, attack_ms=1, release_ms=150),
            Compressor(threshold_db=threshold_db, ratio=ratio, attack_ms=8, release_ms=300),
            Gain(gain_db=makeup_db)]


def log(msg):
    """Append a timestamped line to rig.log. Main thread only: file I/O in the audio callback causes dropouts."""
    try:
        with open(LOG_FILE, "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n")
    except OSError:
        pass


def power_amp(presence_db=2):
    """Pushed output tubes: a little extra squish and low-end bloom. This is most of the 'oomph'."""
    return [
        LowShelfFilter(cutoff_frequency_hz=160, gain_db=3),
        Gain(gain_db=4), Distortion(drive_db=5),
        PeakFilter(cutoff_frequency_hz=3500, gain_db=presence_db, q=0.8),
    ]


# Each preset is pedals -> amp (+ cab) -> effects, so a NAM capture can replace just the amp
# and an IR can replace just the cab.

def srv():
    pedals = [
        NoiseGate(threshold_db=-62, ratio=3, release_ms=150),
        # Tube Screamer: mid hump into soft clipping, blended with clean for that bloom
        Mix([
            Pedalboard([HighpassFilter(cutoff_frequency_hz=720), PeakFilter(cutoff_frequency_hz=750, gain_db=6, q=0.7),
                        Gain(gain_db=10), Distortion(drive_db=16), LowpassFilter(cutoff_frequency_hz=3500), Gain(gain_db=-14)]),
            Gain(gain_db=-4),
        ]),
    ]
    # Big Fender (Super Reverb / Vibroverb) on the edge of breakup; 4x10s with lots of low end
    amp = [
        PeakFilter(cutoff_frequency_hz=120, gain_db=6, q=0.8),
        Gain(gain_db=8), Distortion(drive_db=8),
        PeakFilter(cutoff_frequency_hz=500, gain_db=-2, q=0.8),
        HighShelfFilter(cutoff_frequency_hz=3000, gain_db=2),
        *power_amp(),
    ]
    fx = [Reverb(room_size=0.45, damping=0.55, wet_level=0.18, dry_level=0.85, width=0.0)]
    return pedals, amp, 5500, fx


def hendrix():
    pedals = [
        # Fuzz cleans up and sputters as notes die: a gentle gate so it doesn't chop the tail
        NoiseGate(threshold_db=-62, ratio=2, release_ms=250),
        # Fuzz Face: thick and woolly, not buzzy
        Gain(gain_db=10), Distortion(drive_db=20), LowpassFilter(cutoff_frequency_hz=5000), Gain(gain_db=-12),
        # Uni-Vibe: slow throb, kept subtle so it's not seasick
        Phaser(rate_hz=1.0, depth=0.5, centre_frequency_hz=1000, feedback=0.1, mix=0.35),
    ]
    # Marshall Plexi
    amp = [
        PeakFilter(cutoff_frequency_hz=120, gain_db=3, q=0.8),
        PeakFilter(cutoff_frequency_hz=800, gain_db=3, q=0.8),
        Gain(gain_db=6), Distortion(drive_db=8),
        HighShelfFilter(cutoff_frequency_hz=3000, gain_db=2),
        *power_amp(presence_db=3),
    ]
    fx = [
        Delay(delay_seconds=0.3, feedback=0.15, mix=0.08),
        Reverb(room_size=0.35, damping=0.5, wet_level=0.12, dry_level=0.9, width=0.0),
    ]
    return pedals, amp, 5000, fx


def clapton():
    pedals = [
        NoiseGate(threshold_db=-60, ratio=3, release_ms=150),
        # Neck pickup with the tone knob on 0
        LowpassFilter(cutoff_frequency_hz=900), LowpassFilter(cutoff_frequency_hz=1200),
        PeakFilter(cutoff_frequency_hz=650, gain_db=5, q=0.9),
    ]
    # Cranked Marshall
    amp = [
        Gain(gain_db=18), Distortion(drive_db=22),
        HighpassFilter(cutoff_frequency_hz=90),
        PeakFilter(cutoff_frequency_hz=700, gain_db=3, q=0.7),
        *power_amp(presence_db=1),
    ]
    fx = [Reverb(room_size=0.3, damping=0.6, wet_level=0.1, dry_level=0.9, width=0.0)]
    return pedals, amp, 4200, fx


def slowhand():
    pedals = [
        NoiseGate(threshold_db=-62, ratio=3, release_ms=150),
        Compressor(threshold_db=-26, ratio=3, attack_ms=15, release_ms=150),
        # Strat active mid-boost
        PeakFilter(cutoff_frequency_hz=800, gain_db=9, q=0.6),
        HighpassFilter(cutoff_frequency_hz=100),
    ]
    amp = [Gain(gain_db=6), Distortion(drive_db=9), *power_amp()]
    fx = [
        Chorus(rate_hz=0.8, depth=0.2, centre_delay_ms=7, feedback=0.0, mix=0.35),
        Delay(delay_seconds=0.38, feedback=0.25, mix=0.15),
        Reverb(room_size=0.5, damping=0.5, wet_level=0.18, dry_level=0.85, width=0.0),
    ]
    return pedals, amp, 5500, fx


def bb_king():
    pedals = [
        NoiseGate(threshold_db=-64, ratio=3, release_ms=200),
        # Lucille's sustain comes from a loud clean amp; a gentle comp stands in for that squeeze
        Compressor(threshold_db=-24, ratio=3, attack_ms=10, release_ms=200),
        # ES-355 Varitone: the notch that gives the nasal, vocal "sting"
        PeakFilter(cutoff_frequency_hz=1300, gain_db=-5, q=1.4),
        PeakFilter(cutoff_frequency_hz=600, gain_db=3, q=0.8),
    ]
    # Big clean Fender (Twin / Lab Series) with lots of headroom
    amp = [
        PeakFilter(cutoff_frequency_hz=120, gain_db=2, q=0.8),
        Gain(gain_db=6), Distortion(drive_db=3),
        HighShelfFilter(cutoff_frequency_hz=3000, gain_db=1),
        LowShelfFilter(cutoff_frequency_hz=160, gain_db=2),
    ]
    fx = [Reverb(room_size=0.5, damping=0.5, wet_level=0.15, dry_level=0.88, width=0.0)]
    return pedals, amp, 5500, fx


def howlin_wolf():
    pedals = [
        NoiseGate(threshold_db=-60, ratio=3, release_ms=150),
        # Hubert Sumlin: bare fingers on a bridge pickup, thin and stabbing
        HighpassFilter(cutoff_frequency_hz=160),
        PeakFilter(cutoff_frequency_hz=2200, gain_db=4, q=0.9),
    ]
    # Small Fender combo turned all the way up: breaking up hard, a bit boxy
    amp = [
        PeakFilter(cutoff_frequency_hz=900, gain_db=4, q=0.7),
        Gain(gain_db=12), Distortion(drive_db=14),
        LowpassFilter(cutoff_frequency_hz=4500),
        *power_amp(presence_db=2),
    ]
    # a small Chess studio room: slapback and a short tail
    fx = [
        Delay(delay_seconds=0.09, feedback=0.0, mix=0.12),
        Reverb(room_size=0.2, damping=0.6, wet_level=0.12, dry_level=0.9, width=0.0),
    ]
    return pedals, amp, 4200, fx


def muddy_waters():
    pedals = [
        NoiseGate(threshold_db=-60, ratio=3, release_ms=200),
        # Telecaster bridge: twang and bite
        HighpassFilter(cutoff_frequency_hz=120),
        PeakFilter(cutoff_frequency_hz=3000, gain_db=4, q=0.8),
    ]
    # Cranked Super Reverb / Bassman: loud, raw, gritty
    amp = [
        PeakFilter(cutoff_frequency_hz=120, gain_db=3, q=0.8),
        Gain(gain_db=10), Distortion(drive_db=12),
        HighShelfFilter(cutoff_frequency_hz=3000, gain_db=2),
        *power_amp(presence_db=2),
    ]
    fx = [Reverb(room_size=0.3, damping=0.5, wet_level=0.14, dry_level=0.88, width=0.0)]
    return pedals, amp, 5000, fx


def albert_king():
    pedals = [
        NoiseGate(threshold_db=-62, ratio=3, release_ms=200),
        # Thumb attack on a Flying V humbucker: heavy squeeze, dark and fat
        Compressor(threshold_db=-28, ratio=4, attack_ms=8, release_ms=180),
        PeakFilter(cutoff_frequency_hz=500, gain_db=4, q=0.7),
        LowpassFilter(cutoff_frequency_hz=4500),
    ]
    # Solid-state Acoustic stack pushed into a thick, smooth overdrive
    amp = [
        Gain(gain_db=10), Distortion(drive_db=13),
        PeakFilter(cutoff_frequency_hz=700, gain_db=2, q=0.7),
        *power_amp(presence_db=1),
    ]
    fx = [Reverb(room_size=0.4, damping=0.55, wet_level=0.14, dry_level=0.88, width=0.0)]
    return pedals, amp, 4500, fx


def freddie_king():
    pedals = [
        NoiseGate(threshold_db=-62, ratio=3, release_ms=150),
        # Metal finger picks on a Gibson: bright, snappy attack
        PeakFilter(cutoff_frequency_hz=2500, gain_db=3, q=0.9),
        PeakFilter(cutoff_frequency_hz=250, gain_db=-2, q=0.8),
    ]
    # Fender Quad Reverb run loud: clean-ish with an edge when you dig in
    amp = [
        PeakFilter(cutoff_frequency_hz=120, gain_db=3, q=0.8),
        Gain(gain_db=8), Distortion(drive_db=9),
        HighShelfFilter(cutoff_frequency_hz=3000, gain_db=2),
        *power_amp(presence_db=2),
    ]
    fx = [Reverb(room_size=0.45, damping=0.5, wet_level=0.18, dry_level=0.86, width=0.0)]
    return pedals, amp, 5500, fx


def derek_trucks():
    pedals = [
        NoiseGate(threshold_db=-66, ratio=2, release_ms=400),  # gentle and slow so slide tails float out
        # No pedals on the real rig: an SG's humbuckers and bare fingers. The comp stands in for a
        # loud amp's natural sustain, the mid push is the vocal quality of his slide lines.
        Compressor(threshold_db=-26, ratio=2.5, attack_ms=20, release_ms=250),
        PeakFilter(cutoff_frequency_hz=850, gain_db=4, q=0.7),
        PeakFilter(cutoff_frequency_hz=200, gain_db=-2, q=0.8),
        LowpassFilter(cutoff_frequency_hz=6000),
    ]
    # Super Reverb / Alessandro (half Dumble): pushed, smooth, singing
    amp = [
        PeakFilter(cutoff_frequency_hz=700, gain_db=3, q=0.7),
        Gain(gain_db=10), Distortion(drive_db=11),
        HighShelfFilter(cutoff_frequency_hz=3500, gain_db=-1),
        *power_amp(presence_db=1),
    ]
    fx = [
        # Echoplex-style: dark, soft repeats tucked under the note
        Mix([
            Gain(gain_db=0),
            Pedalboard([Delay(delay_seconds=0.42, feedback=0.35, mix=1.0),
                        LowpassFilter(cutoff_frequency_hz=2200), HighpassFilter(cutoff_frequency_hz=250),
                        Gain(gain_db=-12)]),
        ]),
        Reverb(room_size=0.75, damping=0.6, wet_level=0.22, dry_level=0.85, width=0.0),
    ]
    return pedals, amp, 5000, fx


def octave_fuzz():
    # The octaves themselves come from Octaver, which runs in front of these pedals (see PRE_STAGES)
    pedals = [
        NoiseGate(threshold_db=-60, ratio=4, release_ms=120),  # a fuzz this hot hisses between notes
        # Fuzz: slammed hard, mids forward
        Gain(gain_db=24), Distortion(drive_db=30), LowpassFilter(cutoff_frequency_hz=6000), Gain(gain_db=-20),
        # "Hair": a second, harder clip on the top end only, for the raspy fizz riding on every note
        Mix([
            Gain(gain_db=0),
            Pedalboard([HighpassFilter(cutoff_frequency_hz=1800), Gain(gain_db=18), Clipping(threshold_db=-12),
                        Gain(gain_db=-14)]),
        ]),
        # "Squash": fast, heavy compression so every note comes out the same size and hangs there
        Compressor(threshold_db=-32, ratio=10, attack_ms=2, release_ms=80),
        Gain(gain_db=12),
    ]
    # Marshall-ish amp just past clean: the pedals do the dirt
    amp = [
        PeakFilter(cutoff_frequency_hz=800, gain_db=3, q=0.8),
        Gain(gain_db=4), Distortion(drive_db=6),
        *power_amp(presence_db=3),
    ]
    fx = [Reverb(room_size=0.2, damping=0.6, wet_level=0.08, dry_level=0.95, width=0.0)]
    return pedals, amp, 5500, fx


def pillows():
    # The Pillows: Fenders into a RAT, bright and buzzy power-pop crunch rather than metal
    pedals = [
        NoiseGate(threshold_db=-60, ratio=4, release_ms=120),
        HighShelfFilter(cutoff_frequency_hz=3000, gain_db=3),  # Tele/Jazzmaster bridge pickup snap
        *rat(gain_db=30, filter_hz=3200, level_db=-16),
    ]
    # Loud, clean Fender: the RAT does the dirt, the amp adds punch and a little bloom
    amp = [
        PeakFilter(cutoff_frequency_hz=120, gain_db=2, q=0.8),
        PeakFilter(cutoff_frequency_hz=700, gain_db=2, q=0.8),
        Gain(gain_db=4), Distortion(drive_db=3),
        *power_amp(presence_db=3),
    ]
    fx = [Reverb(room_size=0.2, damping=0.6, wet_level=0.08, dry_level=0.95, width=0.0)]
    return pedals, amp, 6000, fx


def clean():
    pedals = [
        NoiseGate(threshold_db=-65, ratio=3, release_ms=150),
        Compressor(threshold_db=-22, ratio=2, attack_ms=15, release_ms=120),
    ]
    amp = [
        PeakFilter(cutoff_frequency_hz=120, gain_db=2, q=0.8),
        PeakFilter(cutoff_frequency_hz=500, gain_db=-2, q=0.8),
        HighShelfFilter(cutoff_frequency_hz=3000, gain_db=3),
        Gain(gain_db=6), Distortion(drive_db=1),
        LowShelfFilter(cutoff_frequency_hz=160, gain_db=2),
    ]
    fx = [Reverb(room_size=0.45, damping=0.5, wet_level=0.2, dry_level=0.85, width=0.0)]
    return pedals, amp, 6500, fx


# key -> (name, builder, output level trim in dB so presets are roughly equally loud)
PRESETS = {
    "1": ("SRV", srv, -16.5),
    "2": ("Hendrix", hendrix, -15.0),
    "3": ("Clapton", clapton, -17.0),
    "4": ("Slowhand", slowhand, -10.5),
    "5": ("BB King", bb_king, 1.0),
    "6": ("Howlin' Wolf", howlin_wolf, -16.0),
    "7": ("Muddy Waters", muddy_waters, -16.0),
    "8": ("Albert King", albert_king, -15.0),
    "9": ("Freddie King", freddie_king, -14.0),
    "d": ("Derek Trucks", derek_trucks, -15.0),
    "o": ("Octave Fuzz", octave_fuzz, -20.0),
    "f": ("The Pillows", pillows, -16.5),
    "0": ("Clean", clean, 0.0),
}

# The TONE3000 plugin normalizes its own output, so a NAM amp needs a much smaller trim than the
# built-in amp it replaces. Measured against the built-in presets with a synthetic strummed Strat.
# Captures for presets that have no .state yet (made on the PC with --setup-nam). Only the Mac's Gateway plugin
# can load these directly; on Windows run --setup-nam with the same capture to get the amp.
NAM_CAPTURES = {"f": "1964 Fender Super Reverb - Norm Bright, V4 T4 B4.5"}
NAM_TRIM_DB = {"1": 0.0, "2": -1.5, "3": -1.5, "4": 1.5, "5": 5.0, "6": 2.5, "7": 2.5, "8": -2.0, "9": 1.5, "d": 3.5, "f": -3.5}

# What's in each preset, for the menu: (one-line vibe, pedals, built-in amp, effects)
CHAIN_INFO = {
    "1": ("Tube Screamer into a cranked Fender, spring reverb",
          "Tube Screamer", "Fender Super Reverb (built-in sim)", "Spring reverb"),
    "2": ("Fuzz Face + Uni-Vibe into a Marshall stack",
          "Fuzz Face > Uni-Vibe", "Marshall Plexi (built-in sim)", "Delay > Reverb"),
    "3": ("Cream-era \"woman tone\" (neck pickup, tone knob rolled off)",
          "Neck pickup, tone on 0", "Cranked Marshall (built-in sim)", "Reverb"),
    "4": ("80s Clapton Strat: mid-boost, compressed, chorus",
          "Compressor > Mid-boost", "Marshall (built-in sim)", "Chorus > Delay > Reverb"),
    "5": ("Lucille through a big clean Fender: Varitone sting, singing sustain",
          "Compressor > Varitone", "Big clean Fender (built-in sim)", "Reverb"),
    "6": ("Hubert Sumlin's raw finger-picked bite through a small amp on 10",
          "Bridge pickup, fingers", "Small Fender on 10 (built-in sim)", "Slapback > Room"),
    "7": ("Telecaster into a cranked Super Reverb, Chicago grit",
          "Telecaster bridge", "Cranked Fender (built-in sim)", "Reverb"),
    "8": ("Flying V, thick and squeezed, huge bends",
          "Compressor > Fat mids", "Pushed solid-state (built-in sim)", "Reverb"),
    "9": ("\"Hide Away\": finger picks into a loud Fender",
          "Finger picks", "Loud Fender (built-in sim)", "Reverb"),
    "d": ("SG + slide into a pushed Super Reverb: vocal, sustaining (try Open E: n)",
          "Fingers, SG > Comp", "Pushed Super Reverb (built-in sim)", "Tape echo > Big reverb"),
    "o": ("Octave fuzz, nasty: octave up + bass octave down, fuzz, top-end hair, squashed flat (single notes)",
          "Octave up+down > Fuzz > Hair > Squash", "Marshall-ish (built-in sim)", "Small room"),
    "f": ("The Pillows: Fender into a ProCo RAT, bright buzzy crunch (Funny Bunny)",
          "Bright pickup > RAT", "Clean Fender, loud (built-in sim)", "Small room"),
    "0": ("Fender clean",
          "Compressor", "Fender clean (built-in sim)", "Reverb"),
}

_JUCE_B64 = ".ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+"


_COMPONENT_RE = re.compile(rb"<IComponent>(\d+)\.([^<]*)</IComponent>")


def juce_decode(state):
    """The plugin's own state bytes from a VST3 state (JUCE's own base64 inside XML), or None."""
    m = _COMPONENT_RE.search(state)
    if not m:
        return None
    lookup = np.full(256, 0, np.uint8)
    lookup[np.frombuffer(_JUCE_B64.encode(), np.uint8)] = np.arange(64, dtype=np.uint8)
    sixes = lookup[np.frombuffer(m.group(2), np.uint8)]
    bits = np.unpackbits(sixes[:, None], axis=1, bitorder="little")[:, :6].ravel()
    return np.packbits(bits, bitorder="little")[: int(m.group(1))].tobytes()


def juce_encode(data):
    bits = np.unpackbits(np.frombuffer(data, np.uint8), bitorder="little")
    bits = np.concatenate([bits, np.zeros(-len(bits) % 6, np.uint8)]).reshape(-1, 6)
    sixes = np.packbits(np.pad(bits, ((0, 0), (0, 2))), axis=1, bitorder="little").ravel()
    return f"{len(data)}.".encode() + bytes(_JUCE_B64.encode()[i] for i in sixes)


def nam_capture_name(state):
    """The capture's title from a saved TONE3000 plugin state."""
    data = juce_decode(state)
    title = re.search(rb'"title": "(.*?)"', data) if data else None
    return " ".join(title.group(1).decode(errors="replace").split()) if title else None


def gateway_state(default, nam_file):
    """A state for the Mac Gateway plugin (classic NAM format) that loads nam_file.
    Gateway can't read the Windows TONE3000 states: it stores the capture's path, not the capture itself.
    Its state is length-prefixed strings (header, version, model path, IR path) then the knobs."""
    comp = juce_decode(default)
    i = 4 + int.from_bytes(comp[:4], "little")
    i += 4 + int.from_bytes(comp[i:i + 4], "little")
    path = str(Path(nam_file).resolve()).encode()
    comp = comp[:i] + len(path).to_bytes(4, "little") + path + comp[i + 4:]  # replaces the empty model path
    xml = _COMPONENT_RE.sub(lambda _: b"<IComponent>" + juce_encode(comp) + b"</IComponent>", default[8:])
    return default[:4] + (len(xml) - 1).to_bytes(4, "little") + xml  # the length field leaves out the trailing NUL


def find_capture(title):
    """The .nam file in nam/captures whose name matches a capture title (spacing and case ignored)."""
    norm = lambda s: " ".join(s.split()).lower()
    return next((f for f in (NAM_DIR / "captures").rglob("*.nam") if norm(f.stem) == norm(title)), None)


def load_nam(key):
    """The NAM plugin with the capture saved by --setup-nam and the capture's name, or (None, None)."""
    state = NAM_DIR / f"{key}.state"
    if not NAM_PLUGIN.exists():
        return None, None
    if state.exists():
        raw = state.read_bytes()
        capture = nam_capture_name(raw) or "NAM capture"
    elif key in NAM_CAPTURES and NAM_PLUGIN.name == "Gateway.vst3":
        raw, capture = None, NAM_CAPTURES[key]  # Gateway can be pointed at a capture file directly
    else:
        return None, None
    plugin = load_plugin(str(NAM_PLUGIN))
    if NAM_PLUGIN.name == "Gateway.vst3":
        nam_file = find_capture(capture)
        if nam_file is None:
            return None, None
        raw = gateway_state(plugin.raw_state, nam_file)
    plugin.raw_state = raw
    return plugin, capture


def build(key):
    """Assemble a preset, swapping in a NAM amp capture and/or cab IR when they exist.
    Returns the board, a {pedals, amp, cab, fx} description of what it's using, and its output trim in dB."""
    name, builder, trim_db = PRESETS[key]
    pedals, amp, cab_cutoff, fx = builder()
    _, pedals_desc, amp_desc, fx_desc = CHAIN_INFO[key]

    nam, capture = load_nam(key)
    if nam is not None:
        amp = [nam]
        amp_desc = f"{capture} (NAM)"
        trim_db = NAM_TRIM_DB.get(key, 0.0)

    ir = next((p for p in (IR_DIR / f"{name}.wav", IR_DIR / "default.wav") if p.exists()), None)
    if ir is not None:
        speaker = [Convolution(str(ir), mix=1.0)]
        cab_desc = f"IR {ir.name}"
    else:
        speaker = cab(cab_cutoff)  # NAM captures here are amp-only, so they still need a cab
        cab_desc = "built-in sim"

    chain = {"pedals": pedals_desc, "amp": amp_desc, "cab": cab_desc, "fx": fx_desc}
    return Pedalboard(pedals + amp + speaker + fx), chain, trim_db


NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def detect_pitch(x, sr, fmin=60.0, fmax=1000.0, threshold=0.15):
    """YIN pitch detection. Returns frequency in Hz, or None if there's no clear note."""
    x = x - x.mean()
    if np.sqrt(np.mean(x ** 2)) < 1e-3:
        return None
    tau_min, tau_max = int(sr / fmax), int(sr / fmin)
    w = len(x) - tau_max
    if w < tau_max:
        return None
    # difference function d(tau) = sum (x[j] - x[j+tau])^2 via FFT cross-correlation
    n = 1 << int(np.ceil(np.log2(len(x) + w)))
    corr = np.fft.irfft(np.fft.rfft(x, n) * np.conj(np.fft.rfft(x[:w], n)), n)[:tau_max + 1]
    energy = np.concatenate(([0.0], np.cumsum(x ** 2)))
    e0 = energy[w]
    e_tau = energy[np.arange(tau_max + 1) + w] - energy[np.arange(tau_max + 1)]
    d = e0 + e_tau - 2 * corr
    d[0] = 0
    cmndf = np.ones_like(d)
    cmndf[1:] = d[1:] * np.arange(1, len(d)) / np.maximum(np.cumsum(d[1:]), 1e-12)

    below = np.where(cmndf[tau_min:] < threshold)[0]
    if len(below) == 0:
        return None
    tau = below[0] + tau_min
    while tau + 1 < len(cmndf) and cmndf[tau + 1] < cmndf[tau]:
        tau += 1
    if 0 < tau < len(cmndf) - 1:  # parabolic interpolation for sub-sample accuracy
        a, b, c = cmndf[tau - 1], cmndf[tau], cmndf[tau + 1]
        tau = tau + 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) else tau
    return sr / tau


# low (6th) string to high (1st)
TUNINGS = [
    ("Standard", "E2 A2 D3 G3 B3 E4"),
    ("Eb / half-step down (SRV, Hendrix)", "Eb2 Ab2 Db3 Gb3 Bb3 Eb4"),
    ("Drop D", "D2 A2 D3 G3 B3 E4"),
    ("Open G (Keith Richards)", "D2 G2 D3 G3 B3 D4"),
    ("Open E (slide, Duane Allman)", "E2 B2 E3 G#3 B3 E4"),
    ("Open D (slide blues)", "D2 A2 D3 F#3 A3 D4"),
    ("DADGAD (Page, 'Kashmir')", "D2 A2 D3 G3 A3 D4"),
    ("D Standard / whole-step down", "D2 G2 C3 F3 A3 D4"),
    ("Chromatic", None),
]


def note_to_midi(name):
    flats = {"Db": "C#", "Eb": "D#", "Gb": "F#", "Ab": "G#", "Bb": "A#"}
    pitch, octave = name[:-1], int(name[-1])
    return NOTE_NAMES.index(flats.get(pitch, pitch)) + 12 * (octave + 1)


def tuner_display(freq, tuning=TUNINGS[0]):
    tuning_name, strings = tuning
    if freq is None:
        return f"TUNER [{tuning_name}]  play a single string...  (n = next tuning)"
    midi = 69 + 12 * np.log2(freq / 440.0)
    if strings is None:
        target = int(round(midi))
        label = f"{NOTE_NAMES[target % 12]}{target // 12 - 1}"
    else:
        names = strings.split()
        targets = [note_to_midi(n) for n in names]
        i = int(np.argmin([abs(midi - t) for t in targets]))
        target = targets[i]
        label = f"string {6 - i}: {names[i]}"
    cents = (midi - target) * 100
    pos = int(np.clip(round(cents / 5), -10, 10))  # 5 cents per character
    bar = ["-"] * 21
    bar[10] = "|"
    bar[10 + pos] = "O" if abs(cents) < 3 else "o"
    verdict = "IN TUNE" if abs(cents) < 3 else ("tune UP" if cents < 0 else "tune DOWN")
    return (f"TUNER [{tuning_name}]  {label:<13} {cents:+6.1f}c  [{''.join(bar)}]  {verdict:<9} "
            f"{freq:6.1f} Hz")


# Non-western scales as cents above the root (50s = quarter tones, played by bending the fret below).
# (name, cents, usual root, flavour)
SCALES = [
    ("Maqam Rast", "0 200 350 500 700 900 1050", "C", "Arabic 'mother' maqam: neutral 3rd and 7th, proud and bright"),
    ("Maqam Bayati", "0 150 300 500 700 800 1000", "D", "Arabic: the most common maqam in folk song; warm, earthy"),
    ("Maqam Hijaz", "0 100 400 500 700 800 1000", "D", "Arabic/Turkish/klezmer (Freygish): that classic 'desert' sound"),
    ("Maqam Saba", "0 150 300 400 700 800 1000", "D", "Arabic: sorrowful, the flat 4th gives it a crying quality"),
    ("Maqam Sikah", "50 200 400 600 750 900 1100", "Eb", "Arabic: tonic is E~ (Eb bent a quarter up); spiritual, hovering"),
    ("Maqam Nahawand", "0 200 300 500 700 800 1100", "C", "Arabic: like harmonic minor, romantic"),
    ("Raga Yaman", "0 200 400 600 700 900 1100", "C", "North Indian evening raga: sharp 4th, serene and devotional"),
    ("Raga Bhairav", "0 100 400 500 700 800 1100", "C", "North Indian dawn raga: flat 2nd and 6th, solemn and grand"),
    ("Raga Todi", "0 100 300 600 700 800 1100", "C", "North Indian morning raga: tense, yearning"),
    ("Raga Kafi", "0 200 300 500 700 900 1000", "D", "North Indian: Dorian-like, folk and spring songs"),
    ("Raga Bhupali", "0 200 400 700 900", "C", "North Indian pentatonic: open, peaceful"),
    ("Hirajoshi", "0 200 300 700 800", "A", "Japanese koto scale: dark and spacious"),
    ("In (Miyako-bushi)", "0 100 500 700 800", "E", "Japanese: shamisen and shakuhachi, haunting"),
    ("Pelog (approx.)", "0 120 270 540 670 800 950", "E", "Javanese gamelan: not 12-tone at all; bend to taste"),
    ("Slendro (approx.)", "0 240 480 720 960", "D", "Javanese gamelan: 5 nearly equal steps, floaty"),
    ("Hungarian minor", "0 200 300 600 700 800 1100", "A", "Gypsy/Romani: two augmented 2nds, fiery"),
]
FLAT_NAMES = ["C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]


def cents_name(cents):
    """Note name for a pitch in cents above C; quarter tones are written as half-flats, e.g. E~ = E half-flat."""
    semis = cents / 100
    if abs(semis - round(semis)) < 0.26:
        return FLAT_NAMES[int(round(semis)) % 12]
    return FLAT_NAMES[int(np.ceil(semis)) % 12] + "~"


def scale_degrees(scale, root):
    return [int(c) for c in scale[1].split()], FLAT_NAMES.index(root)


def fretboard(scale, root, tuning, frets=12):
    """ASCII fretboard of the scale for the current tuning. A '~' note = bend that fret up a quarter step."""
    degrees, root_pc = scale_degrees(scale, root)
    strings = (tuning[1] or TUNINGS[0][1]).split()
    lines = [f"{scale[0]} on {root}: " + " ".join(cents_name(root_pc * 100 + d) for d in degrees),
             f"  {scale[3]}",
             f"  tuning: {tuning[0] if tuning[1] else 'Standard'}   [R] = root   X~ = half-flat: bend that fret a quarter step up",
             "      " + "".join(f"{f:<5}" for f in range(frets + 1))]
    for name in reversed(strings):
        open_midi = note_to_midi(name)
        cells = []
        for f in range(frets + 1):
            rel = ((open_midi + f - root_pc) * 100) % 1200
            if rel == degrees[0]:
                cells.append("[R] ")
            elif (rel + 50) % 1200 == degrees[0]:
                cells.append("[R~]")
            elif rel in degrees:
                cells.append(f"{cents_name((open_midi + f) * 100):<4}")
            elif (rel + 50) % 1200 in degrees:
                cells.append(f"{cents_name((open_midi + f) * 100 + 50):<4}")
            else:
                cells.append(" .  ")
        lines.append(f"{name:>4} |" + "|".join(cells) + "|")
    return "\n".join(lines)


def scale_display(freq, scale, root):
    degrees, root_pc = scale_degrees(scale, root)
    if freq is None:
        return f"SCALE {scale[0]} on {root}: play single notes...  (s = next scale, r = root)"
    midi = 69 + 12 * np.log2(freq / 440.0)
    rel = (midi * 100 - root_pc * 100) % 1200
    dists = [((rel - d + 600) % 1200) - 600 for d in degrees]  # signed, wrapped to -600..600
    i = int(np.argmin(np.abs(dists)))
    off = dists[i]
    note = cents_name(root_pc * 100 + degrees[i])
    pos = int(np.clip(round(off / 5), -10, 10))
    bar = ["-"] * 21
    bar[10] = "|"
    bar[10 + pos] = "O" if abs(off) < 10 else "o"
    if degrees[i] % 100 == 50 and -60 <= off <= -10:
        verdict = "bend more (quarter step)"
    elif abs(off) > 35:
        verdict = "outside the scale"
    else:
        verdict = "IN SCALE" if abs(off) < 10 else ("bend more" if off < 0 else "too sharp")
    return f"SCALE {scale[0]} on {root}  degree {i + 1} ({note:<3}) {off:+5.0f}c [{''.join(bar)}] {verdict}"


class AutoWah:
    """Envelope filter ("auto-wah"): a resonant band-pass whose centre follows how hard you pick.
    It sits in front of every preset, like a pedal on the floor, so the amp distorts the quack."""
    # input loudness (RMS dBFS, after the input trim) that sweeps the filter all the way up
    SENSITIVITY = {"low": -18.0, "med": -26.0, "high": -34.0}
    RANGE_DB = 24.0  # the sweep starts this far below that
    LOW_HZ, HIGH_HZ = 350.0, 2400.0
    ATTACK_S, RELEASE_S = 0.004, 0.15  # snaps open on the pick, closes as the note dies
    CHUNK = 32  # retune the filter every 32 samples (0.7 ms) whatever the audio buffer size
    MAKEUP_DB = 1.0  # evens out the level vs. the dry guitar (the resonant peak makes up most of the loss)
    FADE_S = 0.01  # crossfade when switching on/off, so it doesn't click

    def __init__(self):
        self.on = False
        self.sensitivity = "med"
        self.mix = 0.0  # 0 = bypassed, 1 = fully on; ramps towards self.on
        self.env_db = -120.0
        self.cutoff_hz = self.LOW_HZ
        self.filter = LadderFilter(mode=LadderFilter.Mode.BPF12, cutoff_hz=self.LOW_HZ, resonance=0.6, drive=1.0)
        self.board = Pedalboard([self.filter])

    def toggle(self):
        self.on = not self.on
        if self.on and self.mix == 0:
            self.board.reset()
            self.env_db = -120.0

    def next_sensitivity(self):
        names = list(self.SENSITIVITY)
        self.sensitivity = names[(names.index(self.sensitivity) + 1) % len(names)]

    def __call__(self, x):
        """x: shape (1, frames). Returns the wah'd signal, same shape."""
        target = 1.0 if self.on else 0.0
        if self.mix == target == 0.0:
            return x
        top = self.SENSITIVITY[self.sensitivity]
        wet = np.empty_like(x)
        for start in range(0, x.shape[1], self.CHUNK):
            seg = x[:, start:start + self.CHUNK]
            level_db = 10 * np.log10(float(np.mean(seg ** 2)) + 1e-12)
            tau = self.ATTACK_S if level_db > self.env_db else self.RELEASE_S
            a = np.exp(-seg.shape[1] / (SR * tau))
            self.env_db = a * self.env_db + (1 - a) * level_db
            pos = np.clip((self.env_db - (top - self.RANGE_DB)) / self.RANGE_DB, 0.0, 1.0)
            self.cutoff_hz = self.LOW_HZ * (self.HIGH_HZ / self.LOW_HZ) ** pos
            self.filter.cutoff_hz = self.cutoff_hz
            wet[:, start:start + seg.shape[1]] = self.board(seg, SR, reset=False)
        wet *= 10 ** (self.MAKEUP_DB / 20)
        step = np.arange(1, x.shape[1] + 1) / (self.FADE_S * SR)
        ramp = np.clip(self.mix + step if target else self.mix - step, 0.0, 1.0).astype(np.float32)
        self.mix = float(ramp[-1])
        return (x * (1 - ramp) + wet * ramp).astype(np.float32)


class Octaver:
    """Octave up + octave down for the octave fuzz, in front of the fuzz like the pedals.
    Up (Octavia-style): folding the bottom half of each cycle up doubles the pitch; clangs like a ring mod on chords.
    Down (analog octave-down / synth style): a flip-flop follows the note and toggles every other cycle, which is a
    square wave exactly an octave below; shaped by how hard you play. Into a fuzz that's the growly synth-bass part.
    Cleanest on single notes; chords and fast lines make the down octave glitch, which is part of the nastiness."""
    DRY, UP, DOWN = 0.3, 0.5, 0.9
    HYST = 0.002  # the tracker flips once the note crosses +/- this (about -54 dBFS), so hiss can't flip it
    ENV_RELEASE_S = 0.03  # how fast the sub octave follows the note dying away

    def __init__(self):
        # band-limit the fold: it turns bass into mud and treble into fizz
        self.up_pre = Pedalboard([HighpassFilter(cutoff_frequency_hz=120), LowpassFilter(cutoff_frequency_hz=2500)])
        self.up_post = Pedalboard([HighpassFilter(cutoff_frequency_hz=60)])  # folding adds DC: take it back out
        # the tracker needs the fundamental only, or harmonics flip it twice a cycle
        self.track = Pedalboard([LowpassFilter(cutoff_frequency_hz=500), LowpassFilter(cutoff_frequency_hz=500)])
        self.down_post = Pedalboard([LowpassFilter(cutoff_frequency_hz=700), HighpassFilter(cutoff_frequency_hz=35)])
        self.reset()

    def reset(self):
        for board in (self.up_pre, self.up_post, self.track, self.down_post):
            board.reset()
        self.flip, self.armed, self.env = 1.0, True, 0.0

    def __call__(self, x):
        up = self.up_post(np.abs(self.up_pre(x, SR, reset=False)) * 2, SR, reset=False)  # x2: the fold halves the level
        tracked = self.track(x, SR, reset=False)[0]
        sub = np.empty(len(tracked), np.float32)
        flip, armed, env = self.flip, self.armed, self.env
        decay = np.exp(-1 / (SR * self.ENV_RELEASE_S))
        for i, v in enumerate(tracked):  # Schmitt trigger: flip on the way up, re-arm on the way down
            if armed and v > self.HYST:
                flip, armed = -flip, False
            elif not armed and v < -self.HYST:
                armed = True
            env = max(abs(v), env * decay)
            sub[i] = flip * env
        self.flip, self.armed, self.env = flip, armed, env
        down = self.down_post(sub[np.newaxis, :], SR, reset=False)
        return (x * self.DRY + up * self.UP + down * self.DOWN).astype(np.float32)


# Python stages that run in front of a preset's board (pedalboard has no rectifier)
PRE_STAGES = {"o": Octaver}


class Drone:
    """y: a held drone to play over (maqams, ragas, modal jams), like a tanpura or a harmonium with one chord
    held down: the root an octave below, the root, the fifth and the octave, each voice two slightly detuned
    reeds that swell slowly on their own. Y: up a semitone. Synthesized a block at a time (no samples)."""
    VOICES = ((-12, 0.6), (0, 1.0), (7, 0.4), (12, 0.3))  # (semitones from the root, level)
    HARMONICS = ((1, 1.0), (2, 0.5), (3, 0.33), (4, 0.2), (5, 0.12), (6, 0.07))  # reedy, but soft on top
    FADE_S = 0.25

    def __init__(self):
        self.on = False
        self.note = self.want = 2  # pitch class, 0 = C; D to start
        self.gain = 0.0
        self.t = 0  # samples played, for the swells
        self.build()

    def build(self):
        freqs, amps, voice = [], [], []
        root = 440.0 * 2 ** ((48 + self.note - 69) / 12)  # C3..B3
        for v, (semis, level) in enumerate(self.VOICES):
            for detune in (0.9985, 1.0015):  # the two reeds beat gently against each other
                for h, a in self.HARMONICS:
                    freqs.append(root * 2 ** (semis / 12) * detune * h)
                    amps.append(level * a)
                    voice.append(v)
        self.freqs = np.array(freqs)
        self.amps = np.array(amps)
        self.voice = np.array(voice)
        self.phase = np.random.default_rng(self.note).uniform(0, 2 * np.pi, len(freqs))

    def name(self):
        return NOTE_NAMES[self.want]

    def toggle(self):
        self.on = not self.on

    def next_note(self):
        self.want = (self.want + 1) % 12
        self.on = True

    def __call__(self, frames):
        playing_want = self.on and self.note == self.want
        if self.gain == 0 and not playing_want:
            if self.note != self.want:  # faded out: change note, then fade back in
                self.note = self.want
                self.build()
            return np.zeros(frames, np.float32)
        step = frames / (self.FADE_S * SR) * (1 if playing_want else -1)
        ramp = np.clip(self.gain + np.arange(1, frames + 1) / frames * step, 0, 1)
        self.gain = float(ramp[-1])
        n = np.arange(frames)
        sec = self.t / SR
        swell = 1 + 0.15 * np.sin(2 * np.pi * sec * np.array([0.07, 0.11, 0.13, 0.17]) + np.arange(4))
        w = 2 * np.pi * self.freqs / SR
        tone = (self.amps * swell[self.voice]) @ np.sin(self.phase[:, None] + w[:, None] * n)
        self.phase = (self.phase + w * frames) % (2 * np.pi)
        self.t += frames
        return (0.025 * tone * ramp).astype(np.float32)


class Backing:
    """Practice backing: a drum machine and a 12-bar blues bass line, synthesized (no sample files) and mixed
    into the output. Patterns: one character per step, X = accent, x = hit, o = ghost note, . = rest; spaces
    are only for reading (one group per beat). Every bar is 4 beats; steps per beat is 4 for a 16th-note grid,
    3 for a triplet / 12/8 grid. A pattern can run over several bars (the son clave takes two): it just has to
    be a whole number of bars long."""
    STYLES = [  # (name, steps per beat, {instrument: pattern})
        ("click", 4, {"click": "X... x... x... x..."}),
        ("rock", 4, {"kick": "X... .... X.x. ....", "snare": ".... X... .... X...", "hat": "x.o. x.o. x.o. x.o."}),
        ("shuffle", 3, {"kick": "X.. ... x.. ...", "snare": "... X.. ... X..", "hat": "x.o x.o x.o x.o"}),
        # slow blues in 12/8: every triplet on the hat, backbeat on 2 and 4, a soft kick pickup into beat 3
        ("12/8 slow blues", 3, {"kick": "X.. ..o X.. ...", "snare": "... X.. ... X..", "hat": "Xoo xoo xoo xoo"}),
        # Purdie / "Rosanna" style: backbeat on 3 only, ghosted middle triplets, kick pushing into the backbeat
        ("half-time shuffle", 3, {"kick": "X.. ..x ... ..x", "snare": ".o. .o. X.. .o.", "hat": "x.x x.x x.x x.x"}),
        ("funk", 4, {"kick": "X..x .... ..X. .x..", "snare": ".... X..o .o.. X..o", "hat": "xoxo xoxo xoxo xoxo"}),
        ("half-time", 4, {"kick": "X... ..x. .... ....", "snare": ".... .... X... ....", "hat": "x.x. x.x. x.x. x.x."}),
        # one drop: nothing on 1, kick and cross-stick together on 3, swung hats leaning on the offbeats
        ("reggae one drop", 3, {"kick": "... ... X.. ...", "rim": "... ... X.. ...", "hat": "o.x o.x o.x o.x"}),
        # salsa / son, two bars: 3-2 son clave; cascara on the hat (x.xx.x.x on the 3 side, x.x.xx.x on the 2);
        # the bass drum on the tumbao (2& and 4)
        ("son clave 3-2", 4, {"clave": "X... ..X. .... X... | .... X... X... ....",
                              "hat": "X... x.x. ..x. ..x. | x... x... x.x. ..x.",
                              "kick": ".... ..x. .... X... | .... ..x. .... X..."}),
        # Afro-Cuban 6/8 (bembe): the standard 7-stroke bell over four dotted-quarter pulses
        ("Afro-Cuban 6/8", 3, {"bell": "X.x .xx .x. x.x", "kick": "X.. ... x.. ...", "hat": "o.. o.. o.. o.."}),
        # Arabic rhythms on darbuka: doum = low centre stroke, tek = rim (X/x), ka = soft rim (o)
        ("maqsum", 4, {"doum": "X... .... X... ....", "tek": "..X. o.X. ..o. X.o."}),  # D T - T D - T -
        ("saidi", 4, {"doum": "X... ..X. X... ....", "tek": "..X. o... ..o. X.o."}),  # D T - D D - T -
        ("malfuf", 4, {"doum": "X... .... X... ....", "tek": "...X ..X. ...X ..X."}),  # D - - T - - T - (3+3+2)
    ]
    STYLES = [(name, per_beat, {inst: hits.replace(" ", "").replace("|", "") for inst, hits in pattern.items()})
              for name, per_beat, pattern in STYLES]
    HIT = {"X": 1.0, "x": 0.6, "o": 0.3}
    TWELVE_BAR = [0, 0, 0, 0, 5, 5, 0, 0, 7, 5, 0, 7]  # I I I I IV IV I I V IV I V(turnaround), in semitones
    BOOGIE = [0, 4, 7, 9, 10, 9, 7, 4]  # eighth notes over each bar: root 3 5 6 b7 6 5 3
    # Bass roots in the guitar's own low octave (E2 = low E string), so a small speaker can still play them
    KEYS = [("E", 82.41), ("A", 110.0), ("G", 98.0), ("C", 130.81), ("D", 146.83)]
    # Song backings: drums, a bass line that follows the chords, and a soft organ pad so you hear the changes.
    # bass = (step in the bar, semitones above the chord root, length in steps).
    SONGS = [
        {"name": "Comfortably Numb", "bpm": 63, "per_beat": 4,  # outro solo, B minor, Gilmour at ~63 BPM
         "drums": {"kick": "X.......X.x.....", "snare": "....X.......X...", "hat": "x.o.x.o.x.o.x.o."},
         "chords": [("Bm", 2), ("A", 2), ("G", 2), ("Em", 2)],
         "bass": [(0, 0, 6), (6, 0, 2), (8, 7, 4), (12, 0, 4)]},
    ]
    NOTE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}

    def __init__(self):
        self.style = None  # index into STYLES, None = drums off
        self.paused = None  # (style, song, bass) while stopped with a; None = not stopped
        self.song = None  # index into SONGS, None = no song (overrides style/bass/key while on)
        self.chord = ""  # chord the song is on right now, for the status line
        self.bass = False
        self.key = 0
        self.bpm = 90
        self.level_db = -4.0  # relative to the master volume; starts a bit under a guitar preset
        self.pos = 0  # samples rendered so far
        self.next_step, self.step = 0.0, 0
        self.voices = []  # sounds still playing: [sound, gain, samples until it starts (negative = already played)]
        self.bass_cache = {}
        rng = np.random.default_rng(7)
        t = lambda sec: np.arange(int(sec * SR)) / SR
        decay = lambda sec, tau: np.exp(-t(sec) / tau)
        sweep = 50 + 100 * np.exp(-t(0.35) / 0.04)  # kick: pitch drops from 150 to 50 Hz
        noise = lambda sec: rng.standard_normal(int(sec * SR)).astype(np.float32)
        snare_noise = Pedalboard([HighpassFilter(cutoff_frequency_hz=1000), LowpassFilter(cutoff_frequency_hz=8000)])
        self.sounds = {
            "kick": 0.9 * np.sin(2 * np.pi * np.cumsum(sweep) / SR) * decay(0.35, 0.12),
            "snare": 0.5 * snare_noise(noise(0.25)[None, :], SR)[0] * decay(0.25, 0.08)
                     + 0.35 * np.sin(2 * np.pi * 185 * t(0.25)) * decay(0.25, 0.05),
            "hat": 0.22 * Pedalboard([HighpassFilter(cutoff_frequency_hz=7000)])(noise(0.08)[None, :], SR)[0]
                   * decay(0.08, 0.018),
            "click": 0.5 * np.sin(2 * np.pi * 1000 * t(0.05)) * decay(0.05, 0.012),
            "click_accent": 0.6 * np.sin(2 * np.pi * 1600 * t(0.05)) * decay(0.05, 0.012),
            # cross-stick: a short woody knock
            "rim": 0.3 * (np.sin(2 * np.pi * 1700 * t(0.06)) * decay(0.06, 0.008)
                          + 0.6 * np.sin(2 * np.pi * 480 * t(0.06)) * decay(0.06, 0.015)),
            "clave": 0.4 * np.sin(2 * np.pi * 2500 * t(0.08)) * decay(0.08, 0.025),
            # cowbell: two detuned square-ish tones, the classic analog recipe
            "bell": 0.12 * Pedalboard([HighpassFilter(cutoff_frequency_hz=400), LowpassFilter(cutoff_frequency_hz=4000)])(
                sum(np.sign(np.sin(2 * np.pi * f * t(0.3))) for f in (562, 845))[None, :].astype(np.float32), SR)[0]
                    * decay(0.3, 0.07),
            # darbuka: doum is the deep centre stroke (slight pitch drop), tek the sharp rim crack
            "doum": 0.8 * np.sin(2 * np.pi * np.cumsum(85 + 30 * np.exp(-t(0.4) / 0.03)) / SR) * decay(0.4, 0.14),
            "tek": 0.3 * Pedalboard([HighpassFilter(cutoff_frequency_hz=2500)])(noise(0.06)[None, :], SR)[0]
                   * decay(0.06, 0.01) + 0.25 * np.sin(2 * np.pi * 900 * t(0.06)) * decay(0.06, 0.012),
        }
        self.sounds = {k: v.astype(np.float32) for k, v in self.sounds.items()}
        self.bass_tone = Pedalboard([LowpassFilter(cutoff_frequency_hz=900)])
        self.pad_tone = Pedalboard([LowpassFilter(cutoff_frequency_hz=2500)])

    @property
    def active(self):
        return self.style is not None or self.bass or self.song is not None

    def groove(self):
        """(steps per beat, {instrument: pattern}) currently playing."""
        if self.song is not None:
            return self.SONGS[self.song]["per_beat"], self.SONGS[self.song]["drums"]
        return self.STYLES[self.style][1:] if self.style is not None else (4, {})

    def describe(self):
        if self.song is not None:
            return f"{self.SONGS[self.song]['name']}  {self.chord:<3} {self.bpm}bpm"
        parts = [self.STYLES[self.style][0]] if self.style is not None else []
        if self.bass:
            parts.append(f"bass {self.KEYS[self.key][0]}")
        return f"{' + '.join(parts)} {self.bpm}bpm" if parts else ""

    def describe_status(self):
        """For the status line: what's playing, or that it's stopped."""
        if self.paused is not None:
            return "■ STOPPED (a = play)"
        return self.describe() if self.active else ""

    def restart(self):
        """Start the pattern from beat 1 at the next block."""
        self.step, self.next_step = 0, float(self.pos)

    def pause(self):
        """a: everything stops (ringing hits finish); resume() brings back the same groove from beat 1."""
        if self.paused is None:
            self.paused = (self.style, self.song, self.bass)
            self.style, self.song, self.bass = None, None, False

    def resume(self, restart=True):
        if self.paused is not None:
            (self.style, self.song, self.bass), self.paused = self.paused, None
            if restart:
                self.restart()

    def next_style(self, step=1):
        """b: next groove, B (step -1): previous; off sits between the last and the first."""
        self.resume(restart=False)  # while stopped: carry on from the groove you stopped on
        if self.song is not None:  # leaving the song: start the drum styles from the top
            self.song, self.style, self.bass = None, None, False
        order = [None] + list(range(len(self.STYLES)))
        self.style = order[(order.index(self.style) + step) % len(order)]
        self.restart()

    def next_song(self):
        self.paused = None
        self.song = 0 if self.song is None else (self.song + 1 if self.song + 1 < len(self.SONGS) else None)
        self.bass = self.song is not None  # songs come with their bass line; k still turns it off
        if self.song is not None:
            self.bpm = self.SONGS[self.song]["bpm"]
            self.prepare()
        self.restart()

    @classmethod
    def parse_chord(cls, name):
        """'F#m' -> (pitch class, minor?)."""
        pc = cls.NOTE[name[0]] + {"#": 1, "b": -1}.get(name[1:2], 0)
        return pc % 12, name.rstrip("7").endswith("m")

    @staticmethod
    def hz(midi):
        return 440.0 * 2 ** ((midi - 69) / 12)

    def song_bars(self):
        """One chord name per bar of the song's loop."""
        return [c for c, bars in self.SONGS[self.song]["chords"] for _ in range(bars)]

    def prepare(self):
        """Render the song's pads and bass notes now (from the key handler), not inside the audio callback."""
        if self.song is None:
            return
        per_beat = self.SONGS[self.song]["per_beat"]
        step_len = SR * 60 / self.bpm / per_beat
        for chord, bars in self.SONGS[self.song]["chords"]:
            self.pad(chord, int(bars * 4 * per_beat * step_len))
            pc, _ = self.parse_chord(chord)
            for _, semis, length in self.SONGS[self.song]["bass"]:
                self.bass_note(self.hz(40 + (pc - 4) % 12 + semis), int(length * step_len * 0.92))

    def toggle_bass(self):
        self.resume(restart=False)
        self.bass = not self.bass
        if self.style is None:
            self.restart()

    def bass_note(self, freq, samples):
        """A plucked, round synth bass note (saw-ish, low-passed), cached."""
        key = (round(freq, 2), samples)
        if key not in self.bass_cache:
            t = np.arange(samples) / SR
            saw = sum(np.sin(2 * np.pi * freq * h * t) / h for h in range(1, 9))
            env = np.minimum(t / 0.005, 1) * np.exp(-t / 0.35) * np.clip((samples - np.arange(samples)) / (0.01 * SR), 0, 1)
            note = (0.35 * saw * env).astype(np.float32)
            self.bass_cache[key] = self.bass_tone(note[None, :], SR, reset=True)[0]
        return self.bass_cache[key]

    def pad(self, chord, samples):
        """A soft, slightly chorused organ chord held for the chord's whole length, cached."""
        key = (chord, samples)
        if key not in self.bass_cache:
            pc, minor = self.parse_chord(chord)
            root = 52 + (pc - 4) % 12  # E3..D#4: under the guitar's solo range, above the bass
            t = np.arange(samples) / SR
            out = np.zeros(samples)
            for midi in (root, root + (3 if minor else 4), root + 7, root + 12):
                f = self.hz(midi)
                for detune in (0.998, 1.002):  # two slightly detuned voices beat gently, like a chorus
                    out += sum(np.sin(2 * np.pi * f * detune * h * t) * a for h, a in ((1, 1.0), (2, 0.4), (3, 0.15)))
            env = np.minimum(t / 0.4, 1) * np.clip((samples - np.arange(samples)) / (0.3 * SR), 0, 1)
            note = (0.03 * out * env).astype(np.float32)
            self.bass_cache[key] = self.pad_tone(note[None, :], SR, reset=True)[0]
        return self.bass_cache[key]

    def add(self, sound, offset, gain):
        # mixed a block at a time in __call__: mixing a held chord all at once would blow the audio deadline
        self.voices.append([sound, gain, offset])

    def trigger(self, offset, step_len):
        per_beat, pattern = self.groove()
        bar_steps = per_beat * 4
        in_bar, bar = self.step % bar_steps, self.step // bar_steps
        for inst, hits in pattern.items():
            hit = hits[self.step % len(hits)]  # patterns may be longer than a bar
            if hit != ".":
                sound = "click_accent" if inst == "click" and hit == "X" else inst
                self.add(self.sounds[sound], offset, self.HIT[hit])
        if self.song is not None:
            bars = self.song_bars()
            chord = bars[bar % len(bars)]
            pc, _ = self.parse_chord(chord)
            if in_bar == 0:
                self.chord = chord
                if bar % len(bars) == 0 or bars[bar % len(bars) - 1] != chord:  # first bar of this chord
                    held = next(n for n in range(1, len(bars) + 1)
                                if n == len(bars) or bars[(bar + n) % len(bars)] != chord)
                    self.add(self.pad(chord, int(held * bar_steps * step_len)), offset, 1.0)
            if self.bass:
                for at, semis, length in self.SONGS[self.song]["bass"]:
                    if at == in_bar:
                        freq = self.hz(40 + (pc - 4) % 12 + semis)  # roots E2..D#3, the guitar's low octave
                        self.add(self.bass_note(freq, int(length * step_len * 0.92)), offset, 1.0)
            return
        in_beat = in_bar % per_beat
        if self.bass and in_beat in (0, 2):  # eighth notes; on the triplet grid the second one swings late
            eighth = (in_bar // per_beat) * 2 + (in_beat == 2)
            gap = 2 if in_beat == 0 else per_beat - 2  # steps until the next bass note
            semis = self.TWELVE_BAR[bar % 12] + self.BOOGIE[eighth]
            freq = self.KEYS[self.key][1] * 2 ** (semis / 12)
            self.add(self.bass_note(freq, int(gap * step_len * 0.92)), offset, 1.0)

    def __call__(self, frames):
        if self.active:
            per_beat = self.groove()[0]
            step_len = SR * 60 / self.bpm / per_beat
            while self.next_step < self.pos + frames:
                self.trigger(max(0, int(self.next_step - self.pos)), step_len)
                self.step += 1
                self.next_step += step_len
        self.pos += frames
        out = np.zeros(frames, np.float32)
        for v in self.voices:
            sound, gain, start = v
            src = max(0, -start)
            dst = max(0, start)
            n = min(frames - dst, len(sound) - src)
            if n > 0:
                out[dst:dst + n] += sound[src:src + n] * gain
            v[2] -= frames
        self.voices = [v for v in self.voices if -v[2] < len(v[0])]
        return out


class Looper:
    """Live looper, after the presets: it records the guitar exactly as you hear it (not the drums), so you
    can loop a clean rhythm and solo over it with fuzz.

    With the drums on (auto mode): space counts you in for a bar (clicks on each beat), records the next
    4 bars (v / V: 1-12, or manual), and loops them until you stop or clear it. Space while it loops lays a
    new layer on top: a bar of count-in before the loop comes back round to its bar 1, then one pass of the
    whole loop, and the loop never stops. Space during a count-in or a take cancels it; space while stopped
    starts a fresh loop.

    Timing: everything is in samples since the stream started (Backing.pos). "Music time" is when a sample
    was sent to the speaker, the same clock the drums play on; what the input delivers at callback time t
    was played at music time t - latency, so overdubs land where you meant them. A loop starts exactly on a
    drum bar line, and its length is kept as the exact (fractional) number of samples in N bars, not
    rounded, so it never drifts against the drums however long it runs.

    Without the drums, space is a manual looper: record -> play -> overdub -> play... (the first loop sets
    the length). Each overdub is a separate layer, so undo takes off the last one.

    Catch mode (i): no record button at all. The first sound you make (a tap on the body, a note) starts an
    N-bar loop (2 by default) on the tempo, or on the drums' bar line if they're on, and every sound after it
    is written into the loop where you played it, as its own layer: a burst starts a moment before the input
    got loud and ends once it's been quiet for a bit, so silence (and hiss) never piles up. i or space stops
    catching and leaves the loop playing, to solo over it."""
    MAX_S = 75  # longest loop: 12 bars at the slowest tempo (40 BPM) is 72 s
    FADE_S = 0.01  # start/stop fades, so it doesn't click
    LATE_PRESS = 1 / 8  # a press up to an eighth of a bar after beat 1 still counts as on beat 1
    MAX_BARS = 12
    MAX_UNDO = 16  # layers kept apart for z; catch mode makes one per sound, and each is a whole loop of memory

    def __init__(self):
        self.history = np.zeros(int((self.MAX_S + 10) * SR), np.float32)  # the guitar, always, newest last
        self.latency = 0  # round trip in samples; set once the stream is open
        self.commands = collections.deque()  # from the key thread; run at the start of the next audio block
        self.level_db = 0.0
        self.auto_bars = 4  # 0 = manual
        self.gen = 0  # bumped whenever the loop is thrown away, so a stale offer from maintain() is ignored
        self.offer = None  # (gen, kind, ...): an array maintain() made, for the callback to adopt
        # Catch mode (i): no record button. Every sound you make goes into the loop where you played it
        self.catch = False
        self.catch_bars = 2
        self.level = 0.0  # peak of the guitar input this block (before the amp), set by the Rig
        self.catch_db = -45.0  # what counts as a sound; set from the noise floor at startup
        self.clear()

    def clear(self):
        self.gen += 1
        # an auto take on its way: dict(start=count-in start, m0, m1, kind="new"/"dub", bar, bars), music time
        self.take = None
        self.auto_take = False  # the loop being recorded is an auto take
        self.state = "empty"  # empty / recording / playing / overdub / stopped
        # The audio callback never allocates or copies whole loops (60 s of copying in a 0.7 ms block would
        # crackle): maintain(), on the main thread, does that and swaps the results in
        self.mix = None  # base loop + all overdubs; None for a moment after recording (played from history)
        self.spare = None  # an empty layer, ready for the next overdub
        self.layers = []  # each overdub on its own, for undo
        self.layer = None  # the overdub being recorded
        self.undo_layer = None  # a layer for maintain() to take off the mix
        self.m0 = self.m1 = None  # music time the loop starts at, and (while recording) ends at
        self.length = 0  # samples stored: ceil(period)
        self.period = 0.0  # exact loop length in samples (fractional: N bars of the drums)
        self.bars = 0  # bars in the loop, for the display; 0 when the drums weren't on
        self.od_on = self.od_off = None  # callback times an overdub starts / stops writing
        self.gain = 0.0
        self.stop_after_record = False
        self.loop_now = 0
        self.snap = None  # the backing the loop was recorded over (for saving it with the drums)
        self.bursting = False  # catch mode: the layer being written is a burst of sound, closed by silence
        self.catch_last = 0  # catch mode: callback time the input was last loud

    def snapshot(self, backing, m0):
        """Remember the groove, tempo and exactly where in the pattern music time m0 falls. Cheap: audio thread."""
        if not backing.active:
            return None
        step_len = SR * 60 / backing.bpm / backing.groove()[0]
        back = int(round((backing.next_step - m0) / step_len))  # steps between m0 and the next one due
        return dict(style=backing.style, song=backing.song, bass=backing.bass, key=backing.key, bpm=backing.bpm,
                    level_db=backing.level_db, step=backing.step - back,
                    phase=backing.next_step - back * step_len - m0)  # that step's exact time, from m0 (< 1 sample)

    def press(self, cmd):
        self.commands.append(cmd)

    def maintain(self):
        """Main thread, every few ms: the slow parts (copying, allocating), offered to the callback to adopt."""
        if self.offer is not None:
            return
        gen, mix, undo = self.gen, self.mix, self.undo_layer
        if mix is None and self.length and self.state != "recording":
            n, h = self.length, len(self.history)
            start = (self.m0 + self.latency) % h
            first = self.history[start:start + n]
            self.offer = (gen, "mix", np.concatenate((first, self.history[:n - len(first)])))
        elif undo is not None and mix is not None:
            self.offer = (gen, "undo", undo, mix - undo)
        elif mix is not None and self.spare is None:
            self.offer = (gen, "spare", np.zeros_like(mix))

    def adopt(self):
        offer, self.offer = self.offer, None
        if offer is None or offer[0] != self.gen:
            return
        if offer[1] == "mix" and self.mix is None and len(offer[2]) == self.length:
            self.mix = offer[2]
        elif offer[1] == "undo" and self.undo_layer is offer[2]:
            self.mix, self.undo_layer = offer[3], None
        elif offer[1] == "spare" and self.mix is not None and self.spare is None and len(offer[2]) == len(self.mix):
            self.spare = offer[2]

    @staticmethod
    def bar_grid(backing):
        """(exact time of the next beat 1, bar length), both fractional samples; None when the drums are off.
        The drums play each step at the sample floor(step time), so floor() of these lands on the same sample."""
        if not backing.active:
            return None
        per_beat = backing.groove()[0]
        step_len = SR * 60 / backing.bpm / per_beat
        bar_steps = per_beat * 4
        ahead = (-backing.step) % bar_steps
        return backing.next_step + ahead * step_len, bar_steps * step_len

    def quantize_start(self, now, backing):
        """The bar line a press at `now` means (fractional samples): the next one, or the one just gone if the
        press was only a little late."""
        grid = self.bar_grid(backing)
        if grid is None:
            return now
        nxt, bar = grid
        prev = nxt - bar
        return prev if now - prev < bar * self.LATE_PRESS else nxt

    def quantize_end(self, now, backing):
        grid = self.bar_grid(backing)
        if grid is None:
            return max(now, self.m0 + int(0.25 * SR))
        bar = grid[1]
        return self.m0 + int(np.ceil(max(1, round((now - self.m0) / bar)) * bar))

    def loop_pos(self, t):
        """Position in the loop of music times t (array). Uses the exact period, so it stays on the drums."""
        return np.minimum(((t - self.m0) % self.period).astype(np.int64), self.length - 1)

    def run(self, cmd, now, backing):
        """Returns False to try again next block (waiting on maintain())."""
        s = self.state
        if cmd == "catch" or cmd == "loop" and self.catch:  # i on/off; space while catching = stop catching
            if self.catch:
                self.catch = False
                if self.bursting:
                    self.od_off = now  # the burst so far stays in the loop
                if s == "empty":
                    self.clear()
            elif s in ("empty", "playing", "stopped") and not self.take:
                self.catch = True
                if s == "stopped":
                    self.restart(now, backing)
            return True
        if cmd == "loop" and self.auto_bars and backing.active:
            # pressed again during a count-in or a take: cancel it (a layer goes, the loop keeps playing)
            if self.take and self.take["kind"] == "dub" or s == "overdub":
                return self.cancel_layer()
            if self.take or s == "recording":
                self.clear()
                return True
            bar = self.bar_grid(backing)[1]
            earliest = self.quantize_start(now, backing) + bar  # one bar of count-in at least
            if s == "playing":
                # layer on top: wait for the loop to come round to its bar 1, then one whole pass
                if self.spare is None or self.undo_layer is not None or self.layer is not None:
                    return False  # a spare layer is a few ms away
                passes = np.ceil((earliest - self.m0 - bar * self.LATE_PRESS) / self.period)
                m0 = int(self.m0 + passes * self.period)
                self.layer, self.spare = self.spare, None
                self.od_on, self.od_off = m0 + self.latency, m0 + int(round(self.period)) + self.latency
                self.take = dict(start=m0 - bar, m0=m0, m1=m0 + self.length, kind="dub", bar=bar, bars=self.bars)
            else:
                bars = max(1, min(self.auto_bars, int(self.MAX_S * SR / bar)))
                self.take = dict(start=earliest - bar, m0=int(earliest), m1=int(earliest) + int(np.ceil(bars * bar)),
                                 kind="new", bar=bar, bars=bars)
            return True
        if cmd == "loop":
            if s == "empty":
                self.m0, self.m1, self.state = int(self.quantize_start(now, backing)), None, "recording"
                self.snap = self.snapshot(backing, self.m0)
            elif s == "recording":
                self.m1 = self.quantize_end(now, backing)
            elif s == "playing":
                if self.spare is None or self.undo_layer is not None or self.layer is not None:
                    return False
                self.layer, self.spare = self.spare, None
                self.state, self.od_on, self.od_off = "overdub", now + self.latency, None
            elif s == "overdub":
                self.od_off = now + self.latency
                self.state = "playing"
            elif s == "stopped":
                self.restart(now, backing)
        elif cmd == "stop":
            if self.take and self.take["kind"] == "new":
                self.take = None
                return True
            if self.take and not self.cancel_layer():  # a layer still counting in goes; the loop stops too
                return False
            if s == "stopped":
                self.restart(now, backing)
                return True
            if s == "recording":
                self.m1 = self.quantize_end(now, backing)
                self.stop_after_record = True
            elif s in ("playing", "overdub"):
                if s == "overdub":
                    self.od_off = now + self.latency
                self.state = "stopped"
        elif cmd == "halt":  # a: the whole beat stops; takes in progress are dropped, an overdub keeps what it has
            if self.take:
                if self.take["kind"] == "new":
                    self.take = None
                elif not self.cancel_layer():
                    return False
            s = self.state
            if s == "recording":
                self.clear()
            elif s == "overdub":
                self.od_off, self.state = now + self.latency, "stopped"
            elif s == "playing":
                self.state = "stopped"
        elif cmd == "resume":  # a again: from the top, on the drums' bar 1 (they restart this same block)
            if s == "stopped":
                self.restart(now, backing)
        elif cmd == "undo":
            if self.undo_layer is not None:
                return False
            if self.layer is not None:  # the overdub in progress (or still finishing) goes
                self.undo_layer, self.layer, self.od_on, self.od_off = self.layer, None, None, None
                self.bursting = False
                if s == "overdub":
                    self.state = "playing"
            elif self.layers:
                self.undo_layer = self.layers.pop()
            elif s == "recording":
                self.clear()
        elif cmd == "clear":
            self.clear()
        return True

    def restart(self, now, backing):
        """Play a stopped loop again from its top, on the next bar line."""
        self.m0, self.state = int(self.quantize_start(now, backing)), "playing"

    def cancel_layer(self):
        """Drop an auto layer that's counting in (nothing written yet) or recording. False = try again."""
        if self.take:  # still counting in: the layer is all zeros, so it goes back as the spare
            self.take, self.spare, self.layer, self.od_on, self.od_off = None, self.layer, None, None, None
            return True
        if self.undo_layer is not None:
            return False
        self.undo_layer, self.layer, self.od_on, self.od_off = self.layer, None, None, None
        self.state = "playing"
        return True

    def __call__(self, y, now, backing):
        """y: the guitar this block, shape (frames,). Returns what the loop plays this block."""
        frames, h = len(y), len(self.history)
        self.loop_now = now
        self.history[(now + np.arange(frames)) % h] = y
        while self.commands:
            if not self.run(self.commands[0], now, backing):
                break
            self.commands.popleft()
        self.adopt()

        take = self.take
        if take:
            # count-in clicks, played as their time comes (so a cancelled take never leaves clicks behind)
            for beat in range(4):
                at = int(take["start"] + beat * take["bar"] / 4)
                if now <= at < now + frames:
                    backing.add(backing.sounds["click_accent" if beat == 0 else "click"], at - now, 1.0)
            if take["kind"] == "dub":
                if now >= take["m0"]:
                    self.take, self.state = None, "overdub"  # the layer already writes from m0 (od_on)
            else:
                if self.state in ("playing", "overdub") and now + frames >= take["m0"] - self.FADE_S * SR:
                    self.state = "stopped"  # the old loop fades out just before the new take starts
                if now + frames >= take["m0"]:
                    self.clear()  # recording reads the history from m0 on, so starting a block late loses nothing
                    self.m0, self.m1, self.state, self.auto_take = take["m0"], take["m1"], "recording", True
                    self.period, self.bars = take["bars"] * take["bar"], take["bars"]
                    self.snap = self.snapshot(backing, self.m0)

        if self.bursting and self.od_off is None and (self.state != "playing" or not self.catch):
            self.od_off = now  # stopped or catch turned off: the burst so far stays in the loop
        elif self.catch and not self.take:
            self.catch_step(now, frames, backing)

        if self.state == "recording":
            if self.m1 is None and now - self.m0 >= self.MAX_S * SR:
                self.m1 = self.quantize_end(now, backing)
            if self.m1 is None or now + frames < self.m1 + self.latency:
                return np.zeros(frames, np.float32)
            # the loop's last sample has arrived; maintain() cuts it out of the history, until then play it there
            self.length = self.m1 - self.m0
            if not self.auto_take:  # manual: the length is what it is; with the drums on it's whole bars
                self.period = float(self.length)
                grid = self.bar_grid(backing)
                self.bars = int(round(self.length / grid[1])) if grid else 0
                if grid and self.bars:
                    self.period = min(self.bars * grid[1], float(self.length))
            self.state = "stopped" if self.stop_after_record else "playing"
            self.stop_after_record = False
            self.auto_take = False
        if not self.length:
            return np.zeros(frames, np.float32)
        mix = self.mix
        t = now + np.arange(frames)

        # overdub: input at callback time t was played at music time t - latency
        if self.layer is not None and self.od_on is not None and mix is not None:
            write = t >= self.od_on
            if self.od_off is not None:
                write &= t < self.od_off
            if write.any():
                pos = self.loop_pos(t[write] - self.latency)
                self.layer[pos] += y[write]
                mix[pos] += y[write]
            if self.od_off is not None and now + frames >= self.od_off:
                self.layers = self.layers[-(self.MAX_UNDO - 1):] + [self.layer]  # older ones stay in the mix
                self.layer, self.od_on, self.od_off, self.bursting = None, None, None, False
                if self.state == "overdub":
                    self.state = "playing"

        target = 1.0 if self.state in ("playing", "overdub") else 0.0
        step = frames / (self.FADE_S * SR) * (1 if target else -1)
        ramp = np.clip(self.gain + np.arange(1, frames + 1) / frames * step, 0, 1)
        self.gain = float(ramp[-1])
        if self.gain == 0 and target == 0:
            return np.zeros(frames, np.float32)
        pos = self.loop_pos(t)
        sound = mix[pos] if mix is not None else self.history[(self.m0 + self.latency + pos) % h]
        out = np.where(t >= self.m0, sound, 0) * ramp * 10 ** (self.level_db / 20)  # a restart waits for beat 1
        return out.astype(np.float32)

    CATCH_PRE_S = 0.015  # a burst starts this long before the input got loud, so the attack isn't clipped
    CATCH_HOLD_S = 0.35  # and ends once it's been quiet this long (the ring-out and reverb tail stay in)

    def catch_step(self, now, frames, backing):
        """Catch mode, every block: a sound starts a burst that is written into the loop (as its own layer, so
        z takes off just that) until things go quiet. The first sound of all starts the loop."""
        loud = self.level > 10 ** (self.catch_db / 20)
        if self.bursting:
            if loud:
                self.catch_last = now + frames
            # close on silence, or before the burst runs all the way round the loop onto its own start
            if now - self.catch_last > self.CATCH_HOLD_S * SR or now + 2 * frames - self.od_on >= self.period:
                self.od_off = now + frames
            return
        if not loud or self.state not in ("empty", "playing") or self.layer is not None \
                or self.undo_layer is not None:
            return
        on = now - int(self.CATCH_PRE_S * SR)  # callback time the burst starts writing from
        if self.state == "empty":
            heard = on - self.latency  # music time of the first sound
            grid = self.bar_grid(backing)
            if grid:  # drums on: the loop starts on the bar line before the first sound, so it's on the beat
                nxt, bar = grid
                m0 = nxt - bar * np.ceil((nxt - heard) / bar)
            else:  # no drums: the loop starts on the first sound and is N bars long at the tempo (, / .)
                bar, m0 = SR * 60 / backing.bpm * 4, heard
            self.clear()
            self.m0, self.bars = int(np.floor(m0)), self.catch_bars
            self.period = self.bars * bar
            self.length = int(np.ceil(self.period))
            self.mix = np.zeros(self.length, np.float32)
            self.state = "playing"
            self.snap = self.snapshot(backing, self.m0)
        layer = self.spare if self.spare is not None else np.zeros(self.length, np.float32)
        self.layer, self.spare, self.bursting = layer, None, True
        self.od_on, self.od_off, self.catch_last = on, None, now + frames
        # the pre-roll is already in the history; this block's own samples are written by the overdub code
        t = np.arange(on, now)
        pos = self.loop_pos(t - self.latency)
        back = self.history[t % len(self.history)]
        layer[pos] += back
        self.mix[pos] += back

    def where(self, t, bar, bars):
        """'bar 2/4 beat 3' for music time t in a phrase of `bars` bars starting at self.m0."""
        into = max(0.0, (t - self.m0) % (bar * bars))
        return f"bar {int(into // bar) + 1}/{bars} beat {int(into % bar // (bar / 4)) + 1}"

    def describe(self):
        now = self.loop_now
        take = self.take
        if take:
            what = "LAYER" if take["kind"] == "dub" else f"REC {take['bars']} bar{'s' if take['bars'] > 1 else ''}"
            if now < take["start"]:
                return f"◌ {what} in {int(np.ceil((take['start'] - now) / take['bar']))} bar(s)"
            return f"◌ COUNT-IN {4 - int(4 * (now - take['start']) / take['bar'])} ▸ {what}"
        if self.catch:
            if self.state == "empty":
                return f"◉ CATCH {self.catch_bars} bar{'s' if self.catch_bars > 1 else ''}: play anything"
            mark = "●" if self.bursting else "◉"
            return f"{mark} CATCH {self.where(now, self.period / self.bars, self.bars)}"
        if self.state == "empty":
            return ""
        if self.state == "recording":
            if self.auto_take:
                bar = (self.m1 - self.m0) / self.bars
                return f"● REC {self.where(min(now, self.m1 - 1), bar, self.bars)}"
            secs = 0 if self.m0 is None else max(0, now - self.m0) / SR
            return f"● REC {secs:.1f}s" + (" (closing on the bar)" if self.m1 else "")
        word = {"playing": "▶ LOOP", "overdub": "● DUB", "stopped": "■ LOOP"}[self.state]
        layers = f" +{len(self.layers) + (self.layer is not None)}"
        if self.bars and self.state != "stopped":
            return f"{word} {self.where(now, self.period / self.bars, self.bars)}{layers}"
        return f"{word} {self.length / SR:.1f}s{layers}"

    def mode(self):
        if self.catch:
            return (f"Catch looper: {self.catch_bars} bar{'s' if self.catch_bars > 1 else ''} (every sound you make "
                    "loops; the length applies to the next loop, after c)")
        if not self.auto_bars:
            return "Looper: manual (space = record / play / overdub)"
        return (f"Looper: {self.auto_bars} bar{'s' if self.auto_bars > 1 else ''} "
                "(space = count in + record; again = count in + layer on top; needs the drums on)")

    def change_bars(self, step):
        """v / V: 1..12 bars, with manual after 12 (and before 1). Catch mode: 1..12."""
        if self.catch:
            self.catch_bars = (self.catch_bars - 1 + step) % self.MAX_BARS + 1
            return
        order = list(range(1, self.MAX_BARS + 1)) + [0]
        self.auto_bars = order[(order.index(self.auto_bars) + step) % len(order)]


LOOPS_DIR = Path.home() / "Music" / "Guitar Rig Loops"
SAVE_SR = 48000  # files are written at 48 kHz / 24-bit whatever the interface runs at (192 kHz files are huge)
JAM_S = 120  # the jam track repeats the loop for at least this long


def save_loop(looper, folder=LOOPS_DIR):
    """Write the current loop to two files and return their paths:
      '... loop.wav' - one pass of the guitar alone, cut exactly on the bar lines (loops seamlessly in a DAW
                       or a looper app)
      '... jam.wav'  - the loop with the drums/bass it was recorded over, repeated for 2+ minutes, to play
                       along to anywhere
    Runs on the main thread (or its own): it renders the backing offline with a fresh Backing."""
    mix, period, snap = looper.mix, looper.period, looper.snap
    if mix is None or not period:
        return None
    mix = mix.copy()  # an overdub may still be writing into it
    n = len(mix)
    reps = max(2, int(np.ceil(JAM_S * SR / period)))
    t = np.arange(int(round(reps * period)))
    guitar = mix[np.minimum((t % period).astype(np.int64), n - 1)]  # same mapping as playback: no drift
    jam, name = guitar.copy(), "loop"
    if snap:
        b = Backing()
        b.style, b.song, b.bass, b.key, b.bpm = snap["style"], snap["song"], snap["bass"], snap["key"], snap["bpm"]
        b.prepare()
        b.pos, b.next_step, b.step = 0, snap["phase"], snap["step"]  # the loop's first sample = that step
        block = 4096
        drums = np.concatenate([b(block) for _ in range(len(t) // block + 1)])[:len(t)]
        jam += drums * 10 ** (snap["level_db"] / 20)
        name = f"{b.describe().strip()} {looper.bars} bar{'s' if looper.bars != 1 else ''}"
    else:
        name = f"{period / SR:.1f}s"
    folder.mkdir(parents=True, exist_ok=True)
    stem = folder / f"{time.strftime('%Y-%m-%d %H%M%S')} {name}".replace("/", "-")
    paths = []
    for audio, suffix in ((mix[:int(round(period))], "loop"), (jam, "jam")):
        audio = audio[np.newaxis, :].astype(np.float32)
        peak = float(np.abs(audio).max())
        if peak > 0.97:  # the rig's limiter would have caught this live; keep the file from clipping
            audio *= 0.97 / peak
        out_sr = SAVE_SR if SR > SAVE_SR else SR
        if out_sr != SR:
            r = StreamResampler(SR, out_sr, 1)
            audio = np.concatenate([r.process(audio), r.process(None)], axis=1)
        path = Path(f"{stem} {suffix}.wav")
        with AudioFile(str(path), "w", out_sr, 1, bit_depth=24) as f:
            f.write(audio)
        paths.append(path)
    return paths


class Rig:
    def __init__(self, input_channel=0):
        self.boards, self.chains, self.trims = {}, {}, {}
        for k in PRESETS:
            self.boards[k], self.chains[k], self.trims[k] = build(k)
        self.current = "0"  # start clean and quiet; pick a tone once you know it's not howling
        self.previous = None
        self.fade_pos = 10 ** 9
        self.input_channel = input_channel
        self.input_trim_db = 0.0
        self.master_db = -12.0
        self.muted = False
        self.tuner = False
        self.listen = False  # feed the pitch detector without muting (scale trainer)
        self.tuner_buf = np.zeros(8192, np.float32)  # raw input for the tuner, newest at the end
        # kill sub-bass rumble before it gets distorted into mush
        self.input_hpf = Pedalboard([HighpassFilter(cutoff_frequency_hz=70), HighpassFilter(cutoff_frequency_hz=70)])
        self.limiter = Pedalboard([Limiter(threshold_db=-1.0, release_ms=50)])  # protects your ears
        self.wah = AutoWah()
        self.rat = Pedalboard(rat())  # g: a RAT on the floor in front of any preset
        self.rat_on = False
        self.sustain = Pedalboard(sustainer())  # u: compressor pedal in front of any preset
        self.sustain_on = False
        self.pre = {k: stage() for k, stage in PRE_STAGES.items()}
        self.backing = Backing()
        self.looper = Looper()
        self.drone = Drone()
        self.transport = collections.deque()  # a presses, handled at the start of the next audio block
        self.in_peak = 0.0
        self.out_peak = 0.0
        self.xruns = 0
        # Core Audio doesn't always flag a late callback as a glitch, so also watch its clock: when the output
        # time jumps by more than the block we wrote, a block was dropped (heard as a crackle)
        self.gaps = 0
        self.last_dac = None
        self.frames_seen = set()
        self.worst_ms = 0.0
        self.last_callback = time.time()
        self.last_status = ""

    def set_gate_floor(self, noise_db):
        """Make every noise gate close above the measured hiss/hum, so silence stays silent."""
        # Capped: real hiss/hum sits well below this. A higher gate swallows soft notes and chops tails.
        floor = min(noise_db + 8, GATE_FLOOR_MAX_DB)
        for board in self.boards.values():
            for plugin in board:
                if isinstance(plugin, NoiseGate):
                    plugin.threshold_db = max(plugin.threshold_db, floor)
        return floor

    def switch(self, key):
        if key == self.current:
            return
        self.boards[key].reset()
        if key in self.pre:
            self.pre[key].reset()
        self.previous, self.current, self.fade_pos = self.current, key, 0

    def run_board(self, key, x):
        if key in self.pre:
            x = self.pre[key](x)
        y = self.boards[key](x, SR, reset=False)
        if y.shape[1] < x.shape[1]:
            # plugins with latency (NAM: 29 samples) return a short first block after a reset
            y = np.pad(y, ((0, 0), (x.shape[1] - y.shape[1], 0)))
        return y * 10 ** (self.trims[key] / 20)

    def callback(self, indata, outdata, frames, time_info, status):
        started = time.perf_counter()
        self.last_callback = time.time()
        if status:
            self.xruns += 1
            self.last_status = str(status)  # logged from the main loop
        dac = getattr(time_info, "outputBufferDacTime", 0) or 0
        if dac and self.last_dac and dac - self.last_dac > 1.5 * frames / SR:
            self.gaps += 1
        self.last_dac = dac
        if len(self.frames_seen) < 8:
            self.frames_seen.add(frames)
        try:
            self._process(indata, outdata, frames)
        finally:
            self.worst_ms = max(self.worst_ms, (time.perf_counter() - started) * 1000)

    def _process(self, indata, outdata, frames):
        while self.transport:  # a: stop / play the beat (drums, bass, loop) together
            self.transport.popleft()
            if self.backing.paused is None:
                self.backing.pause()
                self.looper.press("halt")
            else:
                self.backing.resume()  # beat 1 lands at this block's first sample...
                self.looper.press("resume")  # ...and so does the loop's top (it runs later in this block)
        raw = indata[:, self.input_channel].astype(np.float32)
        if self.tuner or self.listen:
            self.tuner_buf = np.concatenate((self.tuner_buf[frames:], raw))
        x = raw * 10 ** (self.input_trim_db / 20)
        x = self.input_hpf(x[np.newaxis, :], SR, reset=False)
        self.looper.level = float(np.abs(x).max())  # catch mode listens to this
        self.in_peak = max(self.in_peak * 0.9, self.looper.level)
        x = self.wah(x)
        if self.sustain_on:
            x = self.sustain(x, SR, reset=False)
        if self.rat_on:
            x = self.rat(x, SR, reset=False)

        y = self.run_board(self.current, x)
        fade_len = int(0.03 * SR)  # 30 ms crossfade when switching presets
        if self.fade_pos < fade_len and self.previous:
            old = self.run_board(self.previous, x)
            ramp = np.clip((self.fade_pos + np.arange(frames)) / fade_len, 0, 1).astype(np.float32)
            y = old * (1 - ramp) + y * ramp
            self.fade_pos += frames

        y = y + self.looper(y[0], self.backing.pos, self.backing)  # before the backing moves its clock on
        y = y * 10 ** (self.master_db / 20)
        drums = self.backing(frames)  # runs even when off, so ringing hits finish instead of cutting out
        drums += self.drone(frames)  # the drone sits with the backing (same volume keys), but a doesn't stop it
        y = y + drums * 10 ** ((self.master_db + self.backing.level_db) / 20)
        y = self.limiter(y, SR, reset=False)[0]
        self.out_peak = max(self.out_peak * 0.9, float(np.abs(y).max()))

        outdata[:] = 0 if (self.muted or self.tuner) else y[:, np.newaxis]


def find_device(name_part, kind, hostapi_name):
    hostapis = sd.query_hostapis()
    for i, d in enumerate(sd.query_devices()):
        if hostapis[d["hostapi"]]["name"] != hostapi_name:
            continue
        if name_part.lower() in d["name"].lower() and d[f"max_{kind}_channels"] > 0:
            return i
    return None


def pick_devices(name):
    """Best driver first: ASIO (one shared clock, so latency can't creep), then kernel streaming, then WASAPI.
    On a Mac it's Core Audio, where the interface shows up as e.g. "Scarlett Solo USB". Some USB amps
    (Spark GO) show up as a separate input device and output device with the same name."""
    if sys.platform == "darwin":
        # "Spark GO (rig)" is the Spark's input + output joined into one device (spark_aggregate.swift, made by
        # the launcher): ~8 ms round trip vs ~35 ms with the two separate devices
        spark = ["Spark"] if (HERE / "no_aggregate").exists() else ["Spark GO (rig)", "Spark"]  # opt-out file
        for part in [name] + (["Scarlett", "UR22"] + spark if name == "Focusrite" else []):
            dev_in, dev_out = find_device(part, "input", "Core Audio"), find_device(part, "output", "Core Audio")
            if dev_in is not None and dev_out is not None:
                return dev_in, dev_out, "Core Audio", BLOCK
        return None, None, "Core Audio", BLOCK
    asio = find_device(name, "input", "ASIO")
    if asio is not None:
        return asio, asio, "ASIO", 0  # blocksize 0 = follow the buffer size set in the Focusrite control panel
    ks_in, ks_out = find_device("wc4800", "input", "Windows WDM-KS"), find_device("wr4800", "output", "Windows WDM-KS")
    if ks_in is not None and ks_out is not None:
        return ks_in, ks_out, "WDM-KS", BLOCK
    return find_device(name, "input", "Windows WASAPI"), find_device(name, "output", "Windows WASAPI"), "WASAPI", BLOCK


def meter(level, width=20):
    db = 20 * np.log10(max(level, 1e-6))
    filled = int(np.clip((db + 60) / 60, 0, 1) * width)
    return "#" * filled + "-" * (width - filled) + ("!" if level >= 0.99 else " ")


def setup_nam(key):
    if not NAM_PLUGIN.exists():
        sys.exit(f"The TONE3000 (Neural Amp Modeler) plugin isn't installed (expected {NAM_PLUGIN}).\n"
                 "Get the free TONE3000 plugin from https://neuralampmodeler.com/users and run this again.")
    NAM_DIR.mkdir(exist_ok=True)
    state = NAM_DIR / f"{key}.state"
    plugin = load_plugin(str(NAM_PLUGIN))
    if state.exists():
        plugin.raw_state = state.read_bytes()
    print(f"Load a .nam capture for {PRESETS[key][0]} in the plugin window (captures are in "
          f"{NAM_DIR / 'captures'}), then close the window.")
    plugin.show_editor()
    state.write_bytes(plugin.raw_state)
    print(f"Saved. {PRESETS[key][0]} will use this amp next time you start the rig. "
          f"Delete {state} to go back to the built-in amp.")


WIDTH = 100


def section(title):
    return f"\n  ── {title} " + "─" * (WIDTH - len(title) - 6)


def chain_lines(chain, indent):
    """Two lines: what's making the core sound (amp + cab), then what's around it (pedals + effects)."""
    return [f"{indent}amp    {chain['amp']:<57} cab  {chain['cab']}",
            f"{indent}pedals {chain['pedals']:<57} fx   {chain['fx']}"]


# The tones on a map, for the menu: (row, column, key). Left to right is gain, measured (energy that isn't the
# notes you played, through each preset); top to bottom is bright to warm, by how each one is set up (Tele
# bridge pickup at the top, Clapton's tone knob on 0 at the bottom).
TONE_MAP = [
    (0, 22, "7"), (0, 46, "f"), (0, 74, "o"),
    (1, 8, "9"), (1, 28, "6"),
    (2, 0, "0"), (2, 38, "1"), (2, 52, "4"), (2, 70, "2"),
    (3, 4, "5"), (3, 26, "d"), (3, 58, "8"),
    (4, 66, "3"),
]
TONE_MAP_NOTES = {"3": " (woman tone)"}


def tone_map(current):
    """The presets placed by gain and brightness; each point is the key to press. The current one is
    highlighted."""
    rows = [[] for _ in range(5)]
    for row, col, k in TONE_MAP:
        rows[row].append((col, k))
    side = ["bright", "", "", "", "warm"]
    out = ["          clean ─────────────── crunch ─────────────── driven ───────────────── fuzz"]
    for r, items in enumerate(rows):
        line, used = "", 0
        for col, k in sorted(items):
            label = f"{k} {PRESETS[k][0]}{TONE_MAP_NOTES.get(k, '')}"
            styled = f"\x1b[7m {label} \x1b[0m" if k == current else f" \x1b[1m{k}\x1b[0m{label[1:]} "
            line += " " * max(0, col - used) + styled
            used = max(col, used) + len(label) + 2
        out.append(f"  {side[r]:>6} │{line}")
    return out


def menu(rig):
    lines = ["", "═" * WIDTH, "GUITAR RIG".center(WIDTH), "═" * WIDTH,
             section("TONES: press the key on the map"), *tone_map(rig.current),
             "",
             "   pedals, in front of any tone:  g RAT   u sustain   w auto-wah (e = how touchy)   [ / ] drive",
             "   (picking a tone prints its whole chain: amp, cab, pedals, effects)"]
    lines += [
        section("PLAYING"),
        "   [ / ]  input trim -/+ 3 dB (more = more drive)",
        "   - / +  master volume -/+ 3 dB",
        "   m      mute / unmute  (hit this if it ever starts howling)",
        "   I      (shift) swap input channel (auto-detected at startup by strumming)",
        "   w      auto-wah on/off: an envelope filter in front of the amp (pick harder = more quack)",
        "   g      ProCo RAT distortion on/off, in front of any preset (f has one built in)",
        "   u      sustain (compressor pedal) on/off: notes ring on longer, in front of any preset",
        "   e      auto-wah sensitivity: low / med / high (try high for soft or clean playing)",
        section("TUNER"),
        "   t      tuner on/off (mutes the output while tuning)",
        *textwrap.wrap("next tuning: " + ", ".join(t[0].split(" (")[0] for t in TUNINGS), WIDTH - 10,
                       initial_indent="   n      ", subsequent_indent=" " * 10),
        section("SCALE TRAINER"),
        "   s      next scale (maqams, ragas, Japanese, gamelan...): prints a fretboard map, then shows",
        "          live which scale note you're on and whether your quarter-tone bends land",
        "   r      next root note",
        section("PRACTICE BACKING"),
        *textwrap.wrap("drums (B = back): " + " / ".join(st[0] for st in Backing.STYLES) + " / off", WIDTH - 10,
                       initial_indent="   b      ", subsequent_indent=" " * 10),
        "   , / .  tempo -/+ 5 BPM",
        "   k      bass line on/off: boogie line through a 12-bar blues (works with or without drums)",
        "   l      bass key: E / A / G / C / D",
        "   ; / '  backing volume -/+ 3 dB",
        "   p      song backing: drums + bass + chords (Comfortably Numb outro solo, Bm 63 BPM) / off",
        "   y      drone on/off: root, fifth and octave held like a tanpura (starts on D)",
        "   Y      (shift) drone up a semitone: D, D#, E ...",
        section("LOOPER"),
        "   space  (drums on) a bar of count-in clicks, then records 4 bars and loops them, forever",
        "          space again: count-in just before the loop's bar 1, then one pass recorded on top",
        "          space during a count-in or a take cancels it. Drums off: record -> play -> overdub ...",
        "          A USB footswitch that types space or Enter works too",
        "   v / V  loop length +/- 1 bar: 1 ... 12 bars, then manual",
        "   a      stop / play the beat: drums, bass and loop together; again = all back from bar 1",
        "   A      (shift) stop / play just the loop, the drums keep going",
        "   i      catch looper on/off: no record button, every sound you make (a tap, a lick) loops,",
        "          2 bars on the tempo (, / .) or on the drums; v / V sets 1-12 bars. i or space = stop",
        "          catching (the loop keeps playing), z = take off the last sound, c = start over",
        "   z      undo the last layer",
        "   c      clear the loop",
        "   j      save the loop: a seamless one-pass loop.wav + a 2-minute jam.wav with the drums,",
        "          in Music/Guitar Rig Loops",
        section("OTHER"),
        "   h      show this menu again",
        "   x      restart (picks up new presets and code changes, keeps your input)",
        "   q      quit",
        "═" * WIDTH,
    ]
    return "\n".join(lines)


# Console rows the last announcement took while it's still right above the status line (0 once anything
# else is printed below it), so switching presets can overwrite it instead of scrolling a history.
_announce_rows = 0


def announce(rig, key, replace=False):
    """Print which tone is now active, above the live status line."""
    global _announce_rows
    sys.stdout.write("\r\x1b[K")
    if replace and _announce_rows:
        sys.stdout.write(f"\x1b[{_announce_rows}F\x1b[J")  # back up over the old announcement and clear it
    first, second = chain_lines(rig.chains[key], "")
    head = f"▶ {key} {PRESETS[key][0]}"
    lines = [f"{head:<20}{first}", f"{'':<20}{second}"]
    print("\n".join(lines))
    cols = shutil.get_terminal_size().columns
    _announce_rows = sum(max(1, -(-len(line) // cols)) for line in lines)


@contextlib.contextmanager
def keypresses():
    """Yields a function returning the keys pressed since the last call, without waiting for Enter."""
    if sys.platform == "win32":
        def read():
            keys = []
            while msvcrt.kbhit():
                keys.append(msvcrt.getwch())
            return keys
        yield read
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    try:
        def read():
            keys = []
            while select.select([sys.stdin], [], [], 0)[0]:
                keys.append(sys.stdin.read(1))
            return keys
        yield read
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def enable_ansi():
    """Let the classic Windows console understand cursor-movement escape codes (Windows Terminal already does)."""
    if sys.platform != "win32":
        return  # mac/Linux terminals already do
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
    mode = ctypes.c_uint32()
    if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING


def main():
    global SR, _announce_rows
    sys.stdout.reconfigure(errors="replace")  # box-drawing characters on consoles that can't show them
    enable_ansi()
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="Focusrite", help="part of the audio interface name")
    ap.add_argument("--input-channel", type=int, choices=[1, 2], help="skip auto-detect and use this input")
    ap.add_argument("--setup-nam", choices=list(PRESETS), metavar="PRESET_KEY",
                    help="load a Neural Amp Modeler capture into a preset (1-4 or 0)")
    args = ap.parse_args()
    # The audio callback is Python too, so it needs the GIL. By default Python only hands it over every 5 ms,
    # so any main-thread work (status line, preset switch, pre-rendering chords) could hold the callback up for
    # 5-8 ms against a 0.7 ms budget: crackle. 0.1 ms keeps that wait under the budget.
    sys.setswitchinterval(0.0001)

    if args.setup_nam:
        return setup_nam(args.setup_nam)
    for stale in (RESTART_FLAG, QUIT_FLAG):
        stale.unlink(missing_ok=True)

    in_dev, out_dev, driver, blocksize = pick_devices(args.device)
    if in_dev is None or out_dev is None:
        sys.exit(f"Couldn't find an audio device matching '{args.device}'. Devices:\n{sd.query_devices()}")
    # 48 kHz matches Windows' shared-mode rate (opening ASIO at 44.1 kHz switches the interface's clock
    # under Windows and garbles other audio until a reboot) and the NAM captures' own rate.
    n_in = min(2, sd.query_devices(in_dev)["max_input_channels"])  # Scarlett: mic + guitar; Spark GO: guitar only
    print(f"Input: {sd.query_devices(in_dev)['name']}  ->  output: {sd.query_devices(out_dev)['name']}")
    SR = 48000
    try:
        sd.check_input_settings(device=in_dev, channels=n_in, samplerate=SR, dtype="float32")
        sd.check_output_settings(device=out_dev, channels=2, samplerate=SR, dtype="float32")
    except Exception:
        SR = int(sd.query_devices(in_dev)["default_samplerate"])
    if driver == "Core Audio":
        # No clock trouble on a Mac, but resampling to 48 kHz adds ~20 ms and drops out on a Spark GO (44.1 only)
        SR = int(sd.query_devices(in_dev)["default_samplerate"])

    def record(seconds):
        """RMS level in dB of each 50 ms window, per input: shape (inputs, windows)."""
        x = sd.rec(int(seconds * SR), samplerate=SR, channels=n_in, device=in_dev, dtype="float32")
        deadline = time.time() + seconds + 3
        while sd.get_stream().active:  # sd.wait() hangs forever if the interface has dropped off USB
            if time.time() > deadline:
                sd.stop()
                # Seen on the Spark GO while Bluetooth music plays: still listed, but no USB audio. The launcher
                # retries on this code until the audio comes back.
                print("No audio is coming from the interface (Bluetooth music on the Spark GO stops its USB audio; "
                      "a Scarlett may need unplugging for 10 s).")
                log("no audio from the interface during the noise-floor check")
                sys.exit(DEVICE_LOST_EXIT)
            sd.sleep(50)
        sd.stop()  # closes the recording stream (sd.wait() used to); ASIO allows only one open stream
        hpf =Pedalboard([HighpassFilter(cutoff_frequency_hz=70), HighpassFilter(cutoff_frequency_hz=70)])
        x = hpf(x.T.copy(), SR)[:, SR // 4:]  # skip the filter settling
        win = SR // 20
        x = x[:, : x.shape[1] // win * win].reshape(n_in, -1, win)
        return 10 * np.log10((x ** 2).mean(axis=2) + 1e-18)

    print("Measuring noise floor - keep your hands OFF the strings for 2 seconds...")
    # The quietest windows are the real hiss/hum; a stray pluck or ringing string only lifts the loud ones.
    noise_db = np.percentile(record(2), 20, axis=1)
    if args.input_channel or n_in == 1:  # nothing to choose between on a one-input device (Spark GO)
        channel = min(args.input_channel or 1, n_in) - 1
    else:
        input("Now press Enter and strum the guitar hard for 3 seconds (stay quiet otherwise)...")
        strum_db = record(3).max(axis=1)
        rise = strum_db - noise_db
        channel = int(np.argmax(rise))
        print("  " + ", ".join(f"input {i + 1} jumped {r:+.0f} dB" for i, r in enumerate(rise))
              + f" -> guitar is on input {channel + 1}")
        if rise[channel] < 15:
            sys.exit("Didn't hear the guitar clearly. Check the cable / INST button / gain knob, "
                     "or force it with: python rig.py --input-channel 2")

    rig = Rig(input_channel=channel)
    gate_db = rig.set_gate_floor(noise_db[channel])
    # catch mode: a sound is anything well clear of the hiss (peaks, so higher than the RMS noise floor)
    rig.looper.catch_db = float(np.clip(noise_db[channel] + 24, -50, -32))
    print(f"Noise floor {noise_db[channel]:.0f} dBFS -> gates set to at least {gate_db:.0f} dBFS")
    if noise_db[channel] + 8 > GATE_FLOOR_MAX_DB:
        print(f"  That's loud for hiss - were the strings ringing? Gates capped at {GATE_FLOOR_MAX_DB} dBFS. "
              "Restart with the strings muted if notes sound choked.")
    if n_in == 2:
        print("The mic on the other input is ignored. Headphones are still the safest bet with the mic plugged in.")

    latency = "low"
    if driver == "Core Audio" and in_dev == out_dev:
        latency = 0.003  # Core Audio's "low" is ~20 ms; asking for 3 ms gets ~8 ms round trip on a Scarlett
        # ~1.3 ms per block whatever the rate. The callback itself needs ~0.2 ms, but it shares Python's GIL with
        # the main loop, and while the main thread holds it (or is descheduled holding it) the callback waits:
        # measured on a 192 kHz Scarlett with a stand-in main loop, 128 samples (0.67 ms, 8.3 ms round trip)
        # dropped ~1.4 blocks/s = crackle; 256 (10.3 ms) about 1 per 30 s. Core Audio's own choice (blocksize 0)
        # was 18 samples at 44.1k: worse still.
        blocksize = 64 if SR <= 48000 else 128 if SR <= 96000 else 256
    elif driver == "Core Audio":
        blocksize = 64  # split in/out devices (Spark GO): smaller buffers drop out, this is ~35 ms and stable
    stream = sd.Stream(samplerate=SR, blocksize=blocksize, device=(in_dev, out_dev), channels=(n_in, 2),
                       dtype="float32", latency=latency, callback=rig.callback)

    print(menu(rig))
    log(f"start: {sd.query_devices(in_dev)['name']} -> {sd.query_devices(out_dev)['name']}, {driver} @ {SR} Hz, "
        f"block {blocksize}, input {channel + 1}")
    logged_xruns = logged_gaps = 0
    stats_at = time.time()
    with stream, keypresses() as pressed:
        print(f"Driver: {driver} @ {SR} Hz, latency {(stream.latency[0] + stream.latency[1]) * 1000:.1f} ms round trip"
              + ("  (lower the buffer size in Focusrite Control to cut this)" if driver == "ASIO" else "") + "\n")
        announce(rig, rig.current)
        rig.looper.latency = int(round((stream.latency[0] + stream.latency[1]) * SR))
        rig.last_callback = time.time()  # the watchdog starts counting once the stream is running
        readings = []
        messages = []  # lines to print above the status line (from the loop saver's thread)
        tuning = 0
        scale = None  # index into SCALES while the scale trainer is on
        root = None

        def show_scale():
            global _announce_rows
            _announce_rows = 0
            sys.stdout.write("\r\x1b[K")
            print(fretboard(SCALES[scale], root, TUNINGS[tuning]) + "\n")

        while True:
            # Another program (e.g. Claude after a code change) can ask for a clean restart/quit by creating
            # one of these files. Never kill the rig mid-stream: that can wedge the USB audio driver.
            for flag, code in ((RESTART_FLAG, RESTART_EXIT_BASE + rig.input_channel + 1), (QUIT_FLAG, None)):
                if flag.exists():
                    flag.unlink(missing_ok=True)
                    print(f"\n{'Restarting' if code else 'Quitting'} ({flag.name} found)...")
                    return code
            if rig.xruns != logged_xruns:
                log(f"glitch x{rig.xruns - logged_xruns}: {rig.last_status.strip()}")
                logged_xruns = rig.xruns
            if rig.gaps != logged_gaps:
                log(f"dropout x{rig.gaps - logged_gaps} (output clock skipped); blocks {sorted(rig.frames_seen)}, "
                    f"slowest callback {rig.worst_ms:.2f} ms")
                logged_gaps = rig.gaps
            if time.time() - stats_at > 60:
                log(f"stats: blocks {sorted(rig.frames_seen)}, slowest callback {rig.worst_ms:.2f} ms, "
                    f"dropouts {rig.gaps}, glitches {rig.xruns}")
                stats_at, rig.worst_ms = time.time(), 0.0
            if time.time() - rig.last_callback > 2:
                # the interface went away (Spark GO switched off, Bluetooth grabbed it, cable pulled)
                print("\nThe audio device stopped responding.")
                log(f"audio callback stopped for 2 s (stream active={stream.active}); devices now: "
                    + "; ".join(d["name"] for d in sd.query_devices()))
                return DEVICE_LOST_EXIT
            for k in pressed():
                shifted = k in "BVAIY"  # B / V step backwards, A stops just the loop, ...; else case is ignored
                k = k.lower()
                if k == "q":
                    print()
                    return
                if k == "x":
                    print("\nRestarting...")
                    return RESTART_EXIT_BASE + rig.input_channel + 1
                if k in PRESETS:
                    if k != rig.current:
                        rig.switch(k)
                        announce(rig, k, replace=True)
                elif k == "h":
                    sys.stdout.write("\r\x1b[K")
                    print(menu(rig))
                    announce(rig, rig.current)
                elif k == "t":
                    rig.tuner = not rig.tuner
                    readings.clear()
                elif k == "n":
                    tuning = (tuning + 1) % len(TUNINGS)
                    if scale is None:
                        rig.tuner = True
                    else:
                        show_scale()
                elif k == "s":
                    scale = 0 if scale is None else scale + 1
                    if scale >= len(SCALES):
                        scale = None
                        _announce_rows = 0
                        print("\nScale trainer off.")
                    else:
                        root = SCALES[scale][2]
                        rig.tuner = False
                        show_scale()
                    rig.listen = scale is not None
                    readings.clear()
                elif k == "r" and scale is not None:
                    root = FLAT_NAMES[(FLAT_NAMES.index(root) + 1) % 12]
                    show_scale()
                elif k == "[":
                    rig.input_trim_db = max(rig.input_trim_db - 3, -24)
                elif k == "]":
                    rig.input_trim_db = min(rig.input_trim_db + 3, 24)
                elif k == "-":
                    rig.master_db = max(rig.master_db - 3, -60)
                elif k in "+=":
                    rig.master_db = min(rig.master_db + 3, 6)
                elif k == "m":
                    rig.muted = not rig.muted
                elif k == "i" and shifted:
                    if n_in == 2:
                        rig.input_channel = 1 - rig.input_channel
                elif k == "i":
                    lp = rig.looper
                    was_on = lp.catch
                    lp.press("catch")
                    sys.stdout.write("\r\x1b[K")
                    print("Catch looper " + ("off (the loop keeps playing)" if was_on else
                                             f"on, {lp.catch_bars} bars: every sound you make loops. i or space = stop catching"))
                    globals()["_announce_rows"] = 0
                elif k == "y":
                    if shifted:
                        rig.drone.next_note()
                    else:
                        rig.drone.toggle()
                elif k == "w":
                    rig.wah.toggle()
                elif k == "g":
                    rig.rat_on = not rig.rat_on
                    rig.rat.reset()
                elif k == "e":
                    rig.wah.next_sensitivity()
                    if not rig.wah.on:  # changing the sensitivity means you want to hear it
                        rig.wah.toggle()
                elif k == "b":
                    rig.backing.next_style(-1 if shifted else 1)
                elif k in ",.":
                    rig.backing.bpm = int(np.clip(rig.backing.bpm + (5 if k == "." else -5), 40, 240))
                    rig.backing.prepare()
                elif k == "p":
                    rig.backing.next_song()
                elif k == "k":
                    rig.backing.toggle_bass()
                elif k == "l":
                    rig.backing.key = (rig.backing.key + 1) % len(Backing.KEYS)
                elif k in " \n\r":
                    rig.looper.press("loop")
                elif k == "a":
                    if shifted:
                        rig.looper.press("stop")  # just the loop; the drums keep going
                    else:
                        rig.transport.append("toggle")
                elif k == "z":
                    rig.looper.press("undo")
                elif k == "c":
                    rig.looper.press("clear")
                elif k == "j":
                    def save(lp=rig.looper):  # its own thread: rendering 2 minutes of drums takes a moment
                        try:
                            paths = save_loop(lp)
                            messages.append(f"Saved {paths[1].name}\n      and {paths[0].name}\n      in {paths[0].parent}"
                                            if paths else "Nothing to save yet: record a loop first (space).")
                        except Exception as e:
                            messages.append(f"Couldn't save the loop: {e}")
                            log(f"save_loop failed: {e!r}")
                    messages.append("Saving the loop...")
                    threading.Thread(target=save, daemon=True).start()
                elif k == "v":
                    lp = rig.looper
                    lp.change_bars(-1 if shifted else 1)
                    sys.stdout.write("\r\x1b[K")
                    print(lp.mode())
                    globals()["_announce_rows"] = 0
                elif k == "u":
                    rig.sustain_on = not rig.sustain_on
                    rig.sustain.reset()
                elif k in ";'":
                    rig.backing.level_db = float(np.clip(rig.backing.level_db + (3 if k == "'" else -3), -30, 12))
            rig.looper.maintain()
            while messages:
                sys.stdout.write("\r\x1b[K")
                print(messages.pop(0))
                globals()["_announce_rows"] = 0
            if rig.tuner or rig.listen:
                freq = detect_pitch(rig.tuner_buf.astype(np.float64), SR)
                readings = (readings + [freq])[-5:] if freq else []
                heard = float(np.median(readings)) if readings else None
            if rig.tuner:
                status = "\r" + tuner_display(heard, TUNINGS[tuning])
            elif scale is not None:
                status = f"\r[{PRESETS[rig.current][0]}] " + scale_display(heard, SCALES[scale], root)
            else:
                pedals = " ".join(f for f, on in ((f"wah:{rig.wah.sensitivity}", rig.wah.on), ("SUS", rig.sustain_on), ("RAT", rig.rat_on)) if on)
                flag = "MUTED" if rig.muted else pedals
                beat = f"♪ {rig.backing.describe_status()}  " if rig.backing.active or rig.backing.paused else ""
                if rig.drone.on:
                    beat += f"drone {rig.drone.name()}  "
                if rig.looper.state != "empty" or rig.looper.catch:
                    beat += rig.looper.describe() + "  "
                status = (f"\r[{PRESETS[rig.current][0]:<12}] {beat}in{rig.input_channel + 1} {meter(rig.in_peak)} "
                          f"out {meter(rig.out_peak)} trim {rig.input_trim_db:+.0f}dB vol {rig.master_db:+.0f}dB "
                          f"glitches {rig.xruns + rig.gaps} {flag:<8}")
            # never let the status line wrap, or "\r" can't get back to its start and it scrolls instead
            width = shutil.get_terminal_size().columns - 1
            sys.stdout.write(status[:width + 1] + "\x1b[K")
            sys.stdout.flush()
            # 10 Hz, not 20: every wake-up competes with the audio callback for the GIL. Waiting on the keyboard
            # instead of sleeping still handles a keypress the moment it lands (the looper times from it).
            if sys.platform == "win32":
                time.sleep(0.05)
            else:
                select.select([sys.stdin], [], [], 0.1)


if __name__ == "__main__":
    try:
        code = main()
    except SystemExit as e:
        log(f"exit: {e.code}")
        raise
    except BaseException:
        import traceback
        log("crash:\n" + traceback.format_exc())
        raise
    log(f"exit: {code}")
    sys.exit(code)
