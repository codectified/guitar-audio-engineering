# guitar-audio-engineering

A **live guitar amp-sim / practice rig in Python** (`rig/`): plug a guitar into a USB audio interface and
play through presets modeled on SRV, Hendrix, Clapton, BB King, Howlin' Wolf, Muddy Waters, Albert King,
Freddie King and Derek Trucks. Also has a tuner with alternate tunings, an auto-wah, and a maqam/raga
scale trainer.

## Quick start (Windows)

You need:

- **Windows** and a **USB audio interface with 2 inputs** (built and tested on a Focusrite Scarlett Solo).
  Turn the interface's **Direct Monitor off**, and use headphones if a mic is plugged in.
- **Python 3.11+** from [python.org](https://www.python.org/downloads/). Tick "Add python.exe to PATH" when you install it.
- Optional but **strongly recommended**: the free **TONE3000** plugin from
  [neuralampmodeler.com/users](https://neuralampmodeler.com/users). Presets 1–9 and `d` use real amp
  captures (Neural Amp Modeler) through it. Without it the rig still works, using its built-in amp sims.
  Use the default install location (`C:\Program Files\Common Files\VST3\TONE3000.vst3`).

Then:

```
git clone https://github.com/codectified/guitar-audio-engineering.git
cd guitar-audio-engineering
pip install -r requirements.txt
```

Double-click **`rig/Guitar Rig.bat`**, or from a terminal run **`rig\rig.cmd`**, which drops you back at the
prompt when you quit instead of "press any key". When it starts it measures the noise,
asks you to strum, and picks the guitar input for you. Press `h` for the menu. Keys only work while the
rig's window is focused.

| Key | What it does |
| --- | --- |
| `1`–`9`, `d`, `o`, `f`, `0` | presets (`o` = octave fuzz, `f` = The Pillows: Fender into a RAT, `0` = clean). The menu (`h`) shows them on a tone map, clean to fuzz and bright to warm, each point labelled with its key |
| `[` / `]` | input trim (more = more drive) |
| `-` / `+` | master volume |
| `m` | mute (hit this if it ever howls) |
| `w` / `e` | auto-wah on/off / sensitivity |
| `g` | ProCo RAT distortion on/off, in front of any preset |
| `u` | sustain: compressor pedal in front of any preset (notes ring about twice as long) |
| `t` | tuner on/off. **The tuner mutes the output**: no sound? press `t` |
| `n` | next tuning (turns the tuner on) |
| `s` / `r` | scale trainer: next scale / next root |
| `b` / `B` | practice drums, next / previous: click, rock, shuffle, 12/8 slow blues, half-time shuffle, funk, half-time, reggae one drop, son clave 3-2, Afro-Cuban 6/8, maqsum, saidi, malfuf, off |
| `,` / `.` | tempo -/+ 5 BPM |
| `k` / `l` | 12-bar blues bass line on/off / bass key (E A G C D) |
| `;` / `'` | backing volume |
| `y` / `Y` | drone on/off (root, fifth and octave, like a tanpura) / up a semitone: D, D#, E … |
| `p` | song backing: drums + bass + chords (Comfortably Numb outro solo, Bm, 63 BPM) / off |
| space | looper (drums on): a bar of count-in clicks, then records 4 bars and loops them; the status line shows `bar 2/4 beat 3`. Space again: a count-in just before the loop comes round to bar 1, then one pass recorded on top while the loop keeps going. Space during a count-in/take cancels it. Drums off: record → play → overdub … A USB footswitch that types space/Enter works |
| `i` | catch looper on/off: no record button. The first sound you make (a tap on the body, a note) starts a 2-bar loop on the tempo (or on the drums' bar line), and every sound after it loops where you played it. `i` or space stops catching and the loop keeps playing; `z` takes off the last sound; `c` starts over |
| `v` / `V` | loop length +/- 1 bar (1–12, then manual; in catch mode 1–12 for the next loop) |
| `a` | stop / play the beat: drums, bass and loop stop together; press again and they all come back from bar 1, in sync. **Shift+A** stops/plays just the loop |
| `z` / `c` | looper: undo last layer / clear |
| `j` | save the loop to `Music/Guitar Rig Loops`: `… loop.wav` (one pass of the guitar, cut on the bar lines, loops seamlessly) and `… jam.wav` (the loop with the drums/bass it was recorded over, 2+ minutes, to play along to anywhere). 48 kHz / 24-bit |
| `I` (shift) | swap the guitar input channel |
| `x` / `q` | restart / quit |

## Quick start (Mac)

Clone the repo as above, then run **`rig/rig.sh`** in a terminal (or double-click **`rig/Guitar Rig.command`**). The first
run sets up a Python environment in `.venv/` (needs Python 3.11+, e.g. `brew install python`). The first time,
macOS asks to let Terminal use the microphone: say yes, or the rig hears silence.

- **A `rig` command:** add `alias rig="$PWD/rig/rig.sh"` to `~/.zshrc` (run from the repo folder), then type
  `rig` in any terminal. `q` quits back to your prompt, `x` restarts.
- **Scarlett Solo:** picked automatically, about 8 ms round trip.
- **Steinberg UR22mkII:** also picked automatically, about 7 ms. Guitar into input 2 with Hi-Z on, MIX knob on DAW.
- **Positive Grid Spark GO:** also works (guitar in and sound out over its USB cable). The launcher joins its
  separate input and output into one device, "Spark GO (rig)" (`rig/spark_aggregate.swift`, needs the Xcode
  command line tools), which gets about 8 ms round trip like the Scarlett instead of 35 ms. Put the Spark on a clean preset so you don't hear its amp on top.
- **Auto-launch (optional):** `rig/install_watch.sh` opens a rig window by itself whenever an interface is
  plugged in or the Spark GO switched on; `rig/install_watch.sh --remove` turns that off. Either way, if the
  interface drops out mid-session (switched off, Bluetooth grabbed it), the rig waits and restarts when it's back.
- The rig runs at the interface's own sample rate on a Mac. If a Scarlett is set to 192 kHz in
  Audio MIDI Setup, that works but uses 4x the CPU; 48 kHz is plenty.
- NAM amp captures need the free **Gateway** plugin (the Mac name for the TONE3000 plugin): the macOS installer
  on [neuralampmodeler.com/users](https://neuralampmodeler.com/users) puts it at `/Library/Audio/Plug-Ins/VST3/Gateway.vst3`.
  Not tested on a Mac yet; without it, the presets use their built-in amp sims.

### If your interface isn't a Focusrite

`python rig/rig.py --device "part of your interface's name"`. Run
`python -c "import sounddevice; print(sounddevice.query_devices())"` to see the names. Install your
interface's **ASIO driver** if it has one: it gives the lowest latency. Without one the rig falls back to WASAPI.
If you already know which input the guitar is on, `--input-channel 2` (or `1`) skips the strum check.

### Latency

The rig prints the round-trip latency at startup. If it feels laggy, lower the buffer size in your
interface's control panel (Focusrite Control → Settings: 64–96 samples, Safe Mode off) and press `x`.

## Amp captures (credits)

The NAM captures in `rig/nam/captures/` were made by TONE3000 community members and are included
here so the presets work out of the box:

- **1964 Fender Super Reverb** (20 settings) by **maestrodimusica**
- **Marshall 1959 Plexi Super Lead** (Driven, + Boost, Low Gain) by **phrygian68**

Find more at [tone3000.com](https://www.tone3000.com). `rig/nam/<preset>.state` is the plugin's saved
state for each preset, with the capture embedded. To swap one: `python rig/rig.py --setup-nam 1` opens the
plugin. Drag a `.nam` file onto it, then close the window.

## Status

**Active**, created 2026-10-02. Runs on real hardware. See `HANDOFF.md` for what's verified, what isn't,
and next steps. Other directions (recording, mixing, gear) are still open.

## Master Hub summary

See `C:\dev\hq\projects\guitar-audio-engineering\overview.md` for the HQ-level pointer. This file is the
full detail; that one is a summary. If they ever conflict, this file wins.
