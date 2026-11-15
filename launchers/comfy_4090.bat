@echo off
REM ============================================================
REM  ComfyUI - harness EXTRA instance on the RTX 4090 (port 8191)
REM ============================================================
REM  Only while Qwen runs on another machine (Settings > Qwen > Remote):
REM  locally, Ninfer holds the 4090. Same ComfyUI install as the
REM  other harness instances, with its own user dir and DB.
REM  CUDA_DEVICE_ORDER=PCI_BUS_ID: 0 = 5090, 1 = 4090, 2 = 3090.
REM  No --use-sage-attention: it renders black Krea images on
REM  Ampere/Ada cards (seen on the 3090).
REM ============================================================
setlocal
set "COMFY_DIR=H:\Stability Matrix\StabilityMatrix-win-x64\Data\Packages\ComfyUI"
set "PORT=8191"
set "CUDA_DEV=1"
set "CUDA_DEVICE_ORDER=PCI_BUS_ID"

if not exist "%COMFY_DIR%\main.py" (
    echo ERROR: ComfyUI not found at %COMFY_DIR%
    pause
    exit /b 1
)
cd /d "%COMFY_DIR%"
if not exist "user_4090" mkdir "user_4090"
title ComfyUI harness 4090 - port %PORT% - RTX 4090
echo Starting ComfyUI 4090 instance on port %PORT%, CUDA device %CUDA_DEV% (expect RTX 4090 below)
venv\Scripts\python.exe main.py ^
    --port %PORT% ^
    --cuda-device %CUDA_DEV% ^
    --reserve-vram 0.9 ^
    --user-directory "%COMFY_DIR%\user_4090" ^
    --database-url "sqlite:///user_4090/comfyui_4090.db"
endlocal
pause
