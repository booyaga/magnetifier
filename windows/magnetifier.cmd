@echo off
rem The magnetifier command of a copy the Windows setup installed: the setup puts
rem this file into bin\ and, when asked, bin\ on the user's PATH. It runs
rem magnetifier.py with the Python that came with it; rules.toml is the one
rem next to magnetifier.py unless -c says otherwise.
"%~dp0..\python\python.exe" "%~dp0..\magnetifier.py" %*
