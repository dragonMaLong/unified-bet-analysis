"""ASAP 2460 runs that are not nitrogen at 77 K (CO2 at 273.15 K).

The point rows of such a file have a saturation pressure of about 26141 mmHg and
pressures up to the 925 mmHg manifold limit. The layout and the numbers below
follow an ASAP 2460 V3.00 file whose 39 points were compared with the vendor
export; the block here is synthetic.
"""

from __future__ import annotations

import struct
import unittest

from tristar_bet.models import AdsorptiveProperties, FreeSpaceInfo, SampleInfo
from tristar_bet.smp import TriStarSmpParser

P0_MMHG = 26140.8
MASS_G = 1.2323
FREE_SPACE = FreeSpaceInfo(26.6562, 26.6406, 0.0, 26.6562, 26.6406, 0.0, 0.0199, 26.6562, "asap_2460_sample_tube_fields")
SAMPLE = SampleInfo("sample", "", "", "", MASS_G, None)
# Pressure (mmHg) and dosed gas (cm3 STP); the last pressures exceed 800 mmHg.
ROWS = ((3.3711, 0.12050), (55.4911, 1.97105), (404.6936, 14.39504), (804.9851, 28.59812), (850.0195, 30.19570))


def block(rows=ROWS, software: str = "ASAP 2460 Version 3.00", saturation=None) -> bytes:
    text = software.encode("utf-16-le")
    data = bytearray(b"SUBSET303" + bytes(9) + b"\xe0\x01\x00" + struct.pack("<I", len(text)) + text + bytes(200))
    for index, (pressure, dosed) in enumerate(rows):
        p0 = saturation[index] if saturation else P0_MMHG
        data += struct.pack("<ddd", pressure, pressure / p0, dosed) + bytes(66 - 24)
    return bytes(data + bytes(64))


class Asap2460CarbonDioxideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = TriStarSmpParser()

    def parse(self, data: bytes):
        return self.parser._parse_asap_isotherm(data, len(data), [], SAMPLE, FREE_SPACE)

    def test_points_with_a_high_saturation_pressure_are_read(self) -> None:
        points = self.parse(block())
        self.assertEqual(len(points), len(ROWS))
        self.assertTrue(all(point.phase == "adsorption" for point in points))
        for point, (pressure, dosed) in zip(points, ROWS):
            self.assertAlmostEqual(point.absolute_pressure_mmHg, pressure)
            self.assertAlmostEqual(point.saturation_pressure_mmHg, P0_MMHG, places=6)
            expected = (dosed - pressure / 760.0 * 26.6562) / MASS_G
            self.assertAlmostEqual(point.quantity_adsorbed_cm3_g_stp, expected, places=9)
        # Vendor export of the checked file: 0.01383 mmol/g at 113.3266 kPa.
        self.assertAlmostEqual(points[-1].quantity_adsorbed_mmol_g, 0.01383, delta=1e-5)

    def test_rows_with_differing_saturation_pressures_are_not_taken_for_points(self) -> None:
        self.assertEqual(self.parse(block(saturation=(26140.8, 9000.0, 26140.8, 3000.0, 26140.8))), [])

    def test_other_models_keep_their_own_rules(self) -> None:
        # Nitrogen-range filter of the other ASAP families is unchanged.
        self.assertEqual(self.parse(block(software="ASAP 2020 Plus Version 2.00")), [])

    def test_gas_and_temperature_come_from_the_adsorptive_record(self) -> None:
        run = self.parser._parse_run_conditions(bytes(991))
        props = AdsorptiveProperties("Carbon Dioxide @ 273.15 K", "CO2", 925.0, 123.3, 0.0, 0.0018306, 3.604, 0.3604, 0.17, 44.01, [])
        fixed = self.parser._asap_2460_gas_conditions(run, props, self.parse(block()))
        self.assertEqual(fixed.adsorptive_short, "CO2")
        self.assertEqual(fixed.adsorptive_name, "Carbon Dioxide @ 273.15 K")
        self.assertEqual(fixed.bath_temperature_K, 273.15)
        self.assertAlmostEqual(fixed.po_reference_mmHg, P0_MMHG, places=6)
        nitrogen = AdsorptiveProperties("Nitrogen @ 77.35 K", "N2", 925.0, 123.3, 6.2e-5, 0.0015468, 3.86, 0.386, 0.162, 28.01, [])
        self.assertIs(self.parser._asap_2460_gas_conditions(run, nitrogen, []), run)


if __name__ == "__main__":
    unittest.main()
