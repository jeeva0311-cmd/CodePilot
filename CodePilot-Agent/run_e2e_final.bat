@echo off
set PYTHONIOENCODING=utf-8
set PYTHONPATH=c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\CodePilot-Agent\backend
cd /d "c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\CodePilot-Agent"
C:\Python313\python.exe -u e2e_final.py > "%TEMP%\cp_e2e_final.txt" 2>&1
