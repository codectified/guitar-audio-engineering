#!/bin/bash
# Run the rig in this terminal: `rig` (once the alias is set up, see README). Quit with q, restart with x;
# you land back at your prompt instead of a "Press Enter" window.
RIG_NO_PAUSE=1 exec "$(dirname "$0")/Guitar Rig.command" "$@"
