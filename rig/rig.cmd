@echo off
rem Run the rig in this window: back to the prompt when you quit (no "press any key")
set "RIG_NO_PAUSE=1"
call "%~dp0Guitar Rig.bat" %*
set "RIG_NO_PAUSE="
