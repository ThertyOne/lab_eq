@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

:: ============================================================
:: KONFIGURACJA — sprawdź nazwę karty w `ncpa.cpl` (np. Ethernet lub Ethernet 2)
set "ADAPTER=Ethernet"
:: ============================================================

:: Automatyczne podniesienie do uprawnień Administratora (UAC)
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Proszę o uprawnienia administratora...
    powershell -Command "Start-Process '%~f0' -Verb RunAs"
    exit /b
)

:: Sprawdzenie, czy wszystkie 3 adresy IP są już przypisane do tej karty
set "FOUND_COUNT=0"
netsh interface ipv4 show addresses name="%ADAPTER%" | findstr /C:"192.168.1.20" >nul && set /a FOUND_COUNT+=1
netsh interface ipv4 show addresses name="%ADAPTER%" | findstr /C:"169.254.161.10" >nul && set /a FOUND_COUNT+=1
netsh interface ipv4 show addresses name="%ADAPTER%" | findstr /C:"10.112.161.10" >nul && set /a FOUND_COUNT+=1

if !FOUND_COUNT! EQU 3 (
    echo [DHCP] Wykryto wszystkie 3 statyczne IP na karcie "%ADAPTER%".
    echo Przełączam na automatyczne DHCP i usuwam statyczne adresy...
    netsh interface ipv4 set address name="%ADAPTER%" dhcp
    netsh interface ipv4 set dns name="%ADAPTER%" dhcp
    echo.
    echo Gotowe! Karta "%ADAPTER%" działa teraz w trybie AUTO ^(DHCP^).
) else (
    echo [LAB] Nie wykryto kompletu 3 adresów IP na karcie "%ADAPTER%" ^(znaleziono: !FOUND_COUNT!/3^).
    echo Ustawiam statyczne adresy IP dla routera, FSV3007/UHFLI oraz OSA...
    netsh interface ipv4 set address name="%ADAPTER%" static 192.168.1.20 255.255.255.0
    netsh interface ipv4 add address name="%ADAPTER%" 169.254.161.10 255.255.0.0
    netsh interface ipv4 add address name="%ADAPTER%" 10.112.161.10 255.255.255.0
    echo.
    echo Gotowe! Karta "%ADAPTER%" ma ustawione wszystkie 3 adresy IP.
)

echo.
echo Aktualne adresy IPv4 na karcie "%ADAPTER%":
netsh interface ipv4 show addresses name="%ADAPTER%"
pause