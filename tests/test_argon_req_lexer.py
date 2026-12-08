"""Unit tests for argon_req_lexer subpackage."""

from __future__ import annotations

import unittest

from cryo_argon_recall.argon_req_lexer import ArgonReqLexerService, ReqLexerError


class TestArgonReqLexer(unittest.TestCase):
    def setUp(self) -> None:
        self.lexer = ArgonReqLexerService()

    def test_bom_zero_width_and_utf8_byte_offsets(self) -> None:
        raw = "\ufeff\u200b６Ｎ液氩 O2<=0.45ppm N2\u200c<=1.2ppm 1.6MPa CZ-Bay-B"
        spec = self.lexer.parse(raw)
        self.assertTrue(spec.diagnostics is not None and spec.diagnostics.had_bom)
        self.assertEqual(spec.diagnostics.removed_zero_width_count, 3)
        self.assertGreater(spec.diagnostics.fullwidth_folded_count, 0)
        self.assertEqual(spec.required_grade, "6N")
        self.assertEqual(spec.target_bay, "CZ-Bay-B")
        raw_bytes = raw.encode("utf-8")
        for tok in spec.tokens:
            self.assertEqual(
                raw[tok.char_start : tok.char_end],
                raw_bytes[tok.byte_start : tok.byte_end].decode("utf-8"),
            )

    def test_impurity_unit_conversions_ppb_percent_ppm(self) -> None:
        spec = self.lexer.parse("5.5N O2=500ppb N2=0.00018% H2O=0.75ppm 1.5MPa")
        self.assertAlmostEqual(spec.max_o2_ppm, 0.5, places=6)
        self.assertAlmostEqual(spec.max_n2_ppm, 1.8, places=6)
        self.assertAlmostEqual(spec.max_h2o_ppm, 0.75, places=6)

    def test_pressure_conversions_bar_kpa_psi(self) -> None:
        s_bar = self.lexer.parse("6N 16bar")
        s_kpa = self.lexer.parse("6N 1650kPa")
        s_psi = self.lexer.parse("6N 232psi")
        self.assertAlmostEqual(s_bar.target_pressure_mpa, 1.6, places=5)
        self.assertAlmostEqual(s_kpa.target_pressure_mpa, 1.65, places=5)
        self.assertAlmostEqual(s_psi.target_pressure_mpa, 232 * 0.006894757, places=5)

    def test_grade_defaults_and_bay_normalization(self) -> None:
        spec = self.lexer.parse("6N argon supply cz_bay_c VOL>=12.5m3")
        self.assertEqual(spec.target_bay, "CZ-Bay-C")
        self.assertAlmostEqual(spec.max_o2_ppm, 0.5, places=6)
        self.assertAlmostEqual(spec.min_volume_m3, 12.5, places=6)

    def test_empty_and_zero_pressure_rejected(self) -> None:
        with self.assertRaises(ReqLexerError) as ctx_empty:
            self.lexer.parse("\ufeff\u200b   \u200d")
        self.assertEqual(ctx_empty.exception.code, "EMPTY_QUERY")

        with self.assertRaises(ReqLexerError) as ctx_p:
            self.lexer.parse("6N 0MPa")
        self.assertEqual(ctx_p.exception.code, "INVALID_PRESSURE")

    def test_batch_parsing_and_overrides(self) -> None:
        specs = self.lexer.parse_batch(["6N 1.6MPa", "5N O2<=2ppm 1.4MPa"])
        self.assertEqual(len(specs), 2)
        overridden = self.lexer.parse("5.5N 1.6MPa", bay_override="cz bay d", min_volume_override=9.5)
        self.assertEqual(overridden.target_bay, "CZ-Bay-D")
        self.assertAlmostEqual(overridden.min_volume_m3, 9.5, places=6)


if __name__ == "__main__":
    unittest.main()
