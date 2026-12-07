@echo off
set PYTHONIOENCODING=utf-8
set PYTHONPATH=c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\CodePilot-Agent\backend
cd /d "c:\Users\JEEVA PRAKASINI G\Documents\Aiver projects\Project1\CodePilot-Agent"
C:\Python313\python.exe -u audit_test.py > "%TEMP%\cp_audit.txt" 2>&1
