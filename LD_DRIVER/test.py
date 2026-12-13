import pprint
from cld_driver import CLD1015Driver
from visa_scan import find_cld1015_resource

# =====================================================================
# KONFIGURACJA STEROWANIA
# =====================================================================
LASER_ENABLED = False              # True = włącz wyjście lasera, False = wyłącz
TARGET_LD_SETPOINT_A = 0.01        # Zadany prąd pracy lasera [A] (85 mA)

SOFTWARE_MAX_LD_CURRENT_A = 0.115   # Absolutny limit programowy z noty katalogowej (115 mA)
TARGET_LD_CURRENT_LIMIT_A = 0.115   # Sprzętowy limit prądu w CLD1015 (115 mA)

TEC_ENABLED = True                  # True = włącz stabilizację temperatury, False = wyłącz
TARGET_TEC_TEMP_C = 25.0            # Zadana temperatura pracy [°C]
SOFTWARE_MAX_TEC_CURRENT_A = 1.000  # Limit programowy prądu TEC [A]
TARGET_TEC_CURRENT_LIMIT_A = 1.000  # Sprzętowy limit prądu TEC [A]


def apply_laser_state(driver: CLD1015Driver, enabled: bool) -> None:
    """Ustawia stan wyjścia lasera zgodnie ze zmienną bool."""
    if enabled:
        print("-> Załączanie wyjścia lasera (OUTPut1 ON)...")
        driver.enable_laser(confirm=True)
    else:
        print("-> Wyłączanie wyjścia lasera (OUTPut1 OFF)...")
        driver.disable_laser()


def main():
    usb_resource = find_cld1015_resource(verbose=False)
    print(f"Połączono z zasobem: {usb_resource}")

    driver = CLD1015Driver(
        resource_name=usb_resource,
        max_ld_current_a=SOFTWARE_MAX_LD_CURRENT_A,
        max_tec_current_a=SOFTWARE_MAX_TEC_CURRENT_A,
    )

    with driver:
        # 1. Przed zmianą prądu lub limitu wyjście lasera musi być wyłączone
        if driver.get_laser_output_state():
            driver.disable_laser()

        # 2. Ustawienie limitu oraz zadanej wartości prądu lasera
        driver.configure_ld(
            current_limit_a=TARGET_LD_CURRENT_LIMIT_A,
            setpoint_a=TARGET_LD_SETPOINT_A,
        )

        # 3. Konfiguracja i ustawienie stanu TEC
        if driver.get_tec_output_state():
            driver.disable_tec()

        driver.set_tec_current_limit(TARGET_TEC_CURRENT_LIMIT_A)
        driver.set_tec_temperature(TARGET_TEC_TEMP_C)

        if TEC_ENABLED:
            driver.enable_tec(confirm=True)

        # 4. Ustawienie docelowego stanu wyjścia lasera (True / False)
        apply_laser_state(driver, LASER_ENABLED)

        # 5. Odczyt aktualnego stanu po zastosowaniu zmian
        print("\n=== AKTUALNY STAN URZĄDZENIA ===")
        pprint.pprint(driver.get_device_snapshot(), sort_dicts=False)


if __name__ == "__main__":
    main()