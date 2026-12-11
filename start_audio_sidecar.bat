@echo off
cd /d "%~dp0"
title MCUBE Offline Audio Classifier Sidecar (100% Private)
echo Starting offline Whisper audio sidecar on http://127.0.0.1:9225 ...
".venv\Scripts\python.exe" audio_classifier.py
pause
