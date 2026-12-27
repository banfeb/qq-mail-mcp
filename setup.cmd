@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
pushd "%~dp0"
if errorlevel 1 (
    echo Could not open the QQ Mail installation folder.
    pause
    exit /b 1
)
where.exe uv >nul 2>nul
if errorlevel 1 (
    echo Install uv first. See README.md.
    goto done
)
uv run --quiet --python 3.12 --script scripts/manage.py install
if errorlevel 1 goto done
uv run --quiet --python 3.12 --script scripts/manage.py setup --guide
:done
popd
pause
endlocal
