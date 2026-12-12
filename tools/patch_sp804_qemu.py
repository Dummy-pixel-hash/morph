"""Experimental firmware timer for pinned QEMU virt; not a production machine ABI."""
import pathlib
import sys

root = pathlib.Path(sys.argv[1])

def patch(name, old, new):
    p = root / name
    raw = p.read_bytes()
    nl = '\r\n' if b'\r\n' in raw else '\n'
    text = raw.decode().replace('\r\n', '\n')
    assert text.count(old) == 1, (name, old)
    p.write_bytes(text.replace(old, new, 1).replace('\n', nl).encode())

patch('hw/arm/Kconfig', '    select PL031 # RTC\n    select PL061 # GPIO\n    select GPIO_PWR', '    select PL031 # RTC\n    select ARM_TIMER # Experimental firmware SP804\n    select PL061 # GPIO\n    select GPIO_PWR')
patch('hw/arm/virt.c', '    create_rtc(vms);\n\n    create_pcie(vms);', '''    create_rtc(vms);

    /* Experimental MORPH firmware-only timer. SPI 11 = GIC INTID 43.
     * The matching firmware disables it before ExitBootServices completes.
     * No change to the architectural timer or ACPI GTDT. */
    sysbus_create_simple("sp804", 0x090d0000,
                         qdev_get_gpio_in(vms->gic, 11));

    create_pcie(vms);''')
