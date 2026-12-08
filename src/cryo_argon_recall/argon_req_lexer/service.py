"""Lexer and unit normalizer for cryogenic liquid argon purity and pressure requests."""

from __future__ import annotations

import re
from typing import Iterable

from .contracts import (
    ArgonRequestSpec,
    ImpurityLimit,
    LexerDiagnostics,
    ParsedTokenSpan,
    PressureRequirement,
)

ZERO_WIDTH_CHARS = frozenset({"\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"})

IMPURITY_UNIT_TO_PPM: dict[str, float] = {
    "ppm": 1.0,
    "ppb": 0.001,
    "%": 10000.0,
}

PRESSURE_UNIT_TO_MPA: dict[str, float] = {
    "mpa": 1.0,
    "bar": 0.1,
    "kpa": 0.001,
    "psi": 0.006894757,
}

GRADE_DEFAULTS_PPM: dict[str, tuple[float, float, float]] = {
    "6N": (0.5, 1.2, 0.8),
    "5.5N": (0.8, 2.0, 1.0),
    "5N": (2.0, 5.0, 3.0),
}

_IMPURITY_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(O2|N2|H2O)\s*(?:<=|<|=|:)?\s*(\d+(?:\.\d+)?)\s*(ppm|ppb|%)(?![A-Za-z0-9_])"
)
_PRESSURE_RE = re.compile(
    r"(?i)(?:P\s*(?:=|<=|:)?\s*)?(\d+(?:\.\d+)?)\s*(MPa|bar|kPa|psi)(?![A-Za-z0-9_])"
)
_VOLUME_RE = re.compile(
    r"(?i)(?:VOL|V)?\s*(?:>=|>|=|:)?\s*(\d+(?:\.\d+)?)\s*(?:m3|m\^3|立方)"
)
_GRADE_RE = re.compile(r"(?i)(?<![0-9.])(6N|5\.5N|5N)(?![A-Za-z0-9])")
_BAY_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(CZ[-_ ]?BAY[-_ ]?[A-Z0-9]+)(?![A-Za-z0-9_])")


class ReqLexerError(ValueError):
    """Raised when an incoming demand string cannot be normalized safely."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class ArgonReqLexerService:
    """Normalizes dirty argon demand text while preserving character and UTF-8 byte offsets."""

    def __init__(
        self,
        default_bay: str = "CZ-Bay-A",
        default_o2_ppm: float = 0.8,
        default_n2_ppm: float = 2.0,
        default_h2o_ppm: float = 1.0,
        default_pressure_mpa: float = 1.6,
        default_min_volume_m3: float = 5.0,
    ) -> None:
        self.default_bay = default_bay
        self.default_o2_ppm = default_o2_ppm
        self.default_n2_ppm = default_n2_ppm
        self.default_h2o_ppm = default_h2o_ppm
        self.default_pressure_mpa = default_pressure_mpa
        self.default_min_volume_m3 = default_min_volume_m3

    @staticmethod
    def _fold_char(ch: str) -> tuple[str, bool]:
        code = ord(ch)
        if code == 0x3000:
            return " ", True
        if 0xFF01 <= code <= 0xFF5E:
            return chr(code - 0xFEE0), True
        if ch in {"≤"}:
            return "<=", True
        if ch in {"≥"}:
            return ">=", True
        if ch in {"：", "∶"}:
            return ":", True
        return ch, False

    def sanitize_with_alignment(
        self, raw_query: str
    ) -> tuple[str, list[int], list[int], LexerDiagnostics]:
        """Strip BOM and zero-width codepoints while mapping each clean index to raw char & UTF-8 byte offsets."""
        if not isinstance(raw_query, str):
            raise ReqLexerError("INVALID_QUERY_TYPE", "query must be a string")

        raw_bytes = raw_query.encode("utf-8")
        char_to_byte_start: list[int] = [0]
        running_byte = 0
        for ch in raw_query:
            running_byte += len(ch.encode("utf-8"))
            char_to_byte_start.append(running_byte)

        had_bom = raw_query.startswith("\ufeff")
        removed_zw = 0
        folded_count = 0
        cleaned_chars: list[str] = []
        clean_to_raw_char: list[int] = []
        clean_to_raw_end_char: list[int] = []

        for idx, ch in enumerate(raw_query):
            if ch in ZERO_WIDTH_CHARS or (ord(ch) < 32 and ch not in "\t\n\r"):
                removed_zw += 1
                continue
            folded, was_folded = self._fold_char(ch)
            if was_folded:
                folded_count += 1
            for out_ch in folded:
                cleaned_chars.append(out_ch)
                clean_to_raw_char.append(idx)
                clean_to_raw_end_char.append(idx + 1)

        cleaned = "".join(cleaned_chars)
        warnings: list[str] = []
        if had_bom:
            warnings.append("STRIPPED_UTF8_BOM")
        if removed_zw > (1 if had_bom else 0):
            warnings.append("STRIPPED_ZERO_WIDTH_OR_CONTROL")
        if folded_count > 0:
            warnings.append("FOLDED_FULLWIDTH_SYMBOLS")

        diag = LexerDiagnostics(
            had_bom=had_bom,
            removed_zero_width_count=removed_zw,
            fullwidth_folded_count=folded_count,
            raw_char_len=len(raw_query),
            raw_utf8_byte_len=len(raw_bytes),
            warnings=tuple(warnings),
        )
        # Store byte table via char_to_byte_start alignment helper
        self._last_byte_table = char_to_byte_start
        return cleaned, clean_to_raw_char, clean_to_raw_end_char, diag

    def _build_span(
        self,
        raw_query: str,
        clean_text: str,
        clean_start: int,
        clean_end: int,
        clean_to_raw_char: list[int],
        clean_to_raw_end_char: list[int],
        byte_offsets: list[int],
        kind: str,
    ) -> ParsedTokenSpan:
        raw_c_start = clean_to_raw_char[clean_start]
        raw_c_end = clean_to_raw_end_char[clean_end - 1]
        raw_b_start = byte_offsets[raw_c_start]
        raw_b_end = byte_offsets[raw_c_end]
        return ParsedTokenSpan(
            token=clean_text[clean_start:clean_end],
            kind=kind,
            char_start=raw_c_start,
            char_end=raw_c_end,
            byte_start=raw_b_start,
            byte_end=raw_b_end,
            raw_slice=raw_query[raw_c_start:raw_c_end],
        )

    @staticmethod
    def _normalize_bay_name(raw_bay: str) -> str:
        compact = re.sub(r"[\s_]+", "-", raw_bay.strip().upper())
        parts = compact.split("-")
        if len(parts) >= 3 and parts[0] == "CZ" and parts[1] == "BAY":
            return f"CZ-Bay-{parts[2]}"
        return compact

    def parse(
        self,
        raw_query: str,
        bay_override: str | None = None,
        min_volume_override: float | None = None,
    ) -> ArgonRequestSpec:
        """Parse and normalize a liquid argon supply request into canonical engineering units."""
        cleaned, c_start_map, c_end_map, diag = self.sanitize_with_alignment(raw_query)
        byte_table = self._last_byte_table

        if not cleaned.strip():
            raise ReqLexerError("EMPTY_QUERY", "normalized query contains no lexical content")

        tokens: list[ParsedTokenSpan] = []

        grade = "5.5N"
        grade_match = _GRADE_RE.search(cleaned)
        if grade_match:
            grade = grade_match.group(1).upper()
            tokens.append(
                self._build_span(
                    raw_query,
                    cleaned,
                    grade_match.start(1),
                    grade_match.end(1),
                    c_start_map,
                    c_end_map,
                    byte_table,
                    "PURITY_GRADE",
                )
            )

        base_o2, base_n2, base_h2o = GRADE_DEFAULTS_PPM.get(
            grade, (self.default_o2_ppm, self.default_n2_ppm, self.default_h2o_ppm)
        )
        limits_by_species: dict[str, ImpurityLimit] = {}
        for match in _IMPURITY_RE.finditer(cleaned):
            species = match.group(1).upper()
            raw_val = float(match.group(2))
            raw_unit = match.group(3).lower()
            if raw_val < 0:
                raise ReqLexerError("NEGATIVE_IMPURITY", f"{species} cannot be negative")
            ppm_val = round(raw_val * IMPURITY_UNIT_TO_PPM[raw_unit], 6)
            span = self._build_span(
                raw_query,
                cleaned,
                match.start(),
                match.end(),
                c_start_map,
                c_end_map,
                byte_table,
                f"IMPURITY_{species}",
            )
            tokens.append(span)
            limits_by_species[species] = ImpurityLimit(
                species=species,
                max_ppm=ppm_val,
                raw_value=raw_val,
                raw_unit=raw_unit,
                span=span,
            )

        max_o2 = limits_by_species["O2"].max_ppm if "O2" in limits_by_species else base_o2
        max_n2 = limits_by_species["N2"].max_ppm if "N2" in limits_by_species else base_n2
        max_h2o = limits_by_species["H2O"].max_ppm if "H2O" in limits_by_species else base_h2o

        pressure_req: PressureRequirement | None = None
        target_mpa = self.default_pressure_mpa
        p_match = _PRESSURE_RE.search(cleaned)
        if p_match:
            raw_p = float(p_match.group(1))
            raw_p_unit = p_match.group(2).lower()
            if raw_p <= 0:
                raise ReqLexerError("INVALID_PRESSURE", "target pressure must be positive")
            target_mpa = round(raw_p * PRESSURE_UNIT_TO_MPA[raw_p_unit], 6)
            p_span = self._build_span(
                raw_query,
                cleaned,
                p_match.start(),
                p_match.end(),
                c_start_map,
                c_end_map,
                byte_table,
                "PRESSURE",
            )
            tokens.append(p_span)
            pressure_req = PressureRequirement(
                target_mpa=target_mpa,
                raw_value=raw_p,
                raw_unit=raw_p_unit,
                span=p_span,
            )

        min_vol = self.default_min_volume_m3
        v_match = _VOLUME_RE.search(cleaned)
        if v_match:
            min_vol = float(v_match.group(1))
            tokens.append(
                self._build_span(
                    raw_query,
                    cleaned,
                    v_match.start(),
                    v_match.end(),
                    c_start_map,
                    c_end_map,
                    byte_table,
                    "VOLUME",
                )
            )
        if min_volume_override is not None:
            if min_volume_override < 0:
                raise ReqLexerError("INVALID_VOLUME", "min_volume_override must be non-negative")
            min_vol = float(min_volume_override)

        target_bay = self.default_bay
        bay_match = _BAY_RE.search(cleaned)
        if bay_match:
            target_bay = self._normalize_bay_name(bay_match.group(1))
            tokens.append(
                self._build_span(
                    raw_query,
                    cleaned,
                    bay_match.start(1),
                    bay_match.end(1),
                    c_start_map,
                    c_end_map,
                    byte_table,
                    "TARGET_BAY",
                )
            )
        if bay_override:
            target_bay = self._normalize_bay_name(bay_override)

        normalized_compact = re.sub(r"\s+", " ", cleaned).strip()
        return ArgonRequestSpec(
            raw_query=raw_query,
            normalized_query=normalized_compact,
            target_bay=target_bay,
            required_grade=grade,
            max_o2_ppm=max_o2,
            max_n2_ppm=max_n2,
            max_h2o_ppm=max_h2o,
            target_pressure_mpa=target_mpa,
            min_volume_m3=min_vol,
            impurities=tuple(limits_by_species.values()),
            pressure=pressure_req,
            tokens=tuple(tokens),
            diagnostics=diag,
        )

    def parse_batch(self, queries: Iterable[str]) -> list[ArgonRequestSpec]:
        """Parse an ordered sequence of demand strings."""
        return [self.parse(q) for q in queries]
