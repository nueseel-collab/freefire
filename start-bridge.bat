@echo off
rem Board Coach — Maia bridge launcher.
rem Double-click this. If the bridge ever exits, this restarts it after 3 s.
rem Close the window to stop it for good.

title Board Coach - Maia bridge
cd /d "%~dp0.."

:loop
echo.
echo === starting Maia bridge %DATE% %TIME% ===
py tools\maia-bridge.py --host 0.0.0.0 --port 8787 %*
echo.
echo === bridge stopped — restarting in 3 seconds (close the window to quit) ===
timeout /t 3 /nobreak >nul
goto loop
