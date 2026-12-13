import pyvisa


def find_cld1015_resource(verbose: bool = True) -> str:
    """
    Skanuje zasoby VISA, wyświetla dostępne urządzenia i zwraca adres USB
    kontrolera Thorlabs CLD1015.
    """
    rm = pyvisa.ResourceManager("@py")
    try:
        resources = rm.list_resources()

        if verbose:
            print("Dostępne urządzenia VISA:\n")
            if not resources:
                print("Nie znaleziono żadnych urządzeń VISA.")
            for resource in resources:
                print(resource)
            print("\nZasoby USB:")

        usb_resources = [
            resource for resource in resources
            if resource.startswith("USB")
        ]

        if verbose:
            for resource in usb_resources:
                print(f"  {resource}")

        if not usb_resources:
            raise RuntimeError("Nie znaleziono żadnych urządzeń USB VISA.")

        # 1. Szybkie dopasowanie po VID (0x1313 = Thorlabs) i PID (0x804F = CLD1015)
        for resource in usb_resources:
            res_upper = resource.upper()
            if "0X1313" in res_upper and "0X804F" in res_upper:
                return resource

        # 2. Dopasowanie zapasowe przez odpytanie *IDN? każdego urządzenia USB
        for resource in usb_resources:
            try:
                with rm.open_resource(resource) as inst:
                    inst.timeout = 2000
                    inst.write_termination = "\n"
                    inst.read_termination = "\n"
                    idn = inst.query("*IDN?").strip()
                    if "CLD1015" in idn.upper():
                        return resource
            except Exception:
                continue

        raise RuntimeError(
            "Nie znaleziono lasera Thorlabs CLD1015 wśród podłączonych zasobów USB."
        )
    finally:
        rm.close()


def main():
    try:
        laser_resource = find_cld1015_resource(verbose=True)
        print(f"\nWybrany zasób lasera: {laser_resource}")
    except RuntimeError as e:
        print(f"\nBłąd: {e}")


if __name__ == "__main__":
    main()