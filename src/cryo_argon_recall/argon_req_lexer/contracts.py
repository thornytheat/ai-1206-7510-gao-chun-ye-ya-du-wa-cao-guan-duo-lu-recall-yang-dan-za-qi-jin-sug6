"""Data contracts for cryogenic liquid argon demand lexing and unit normalization."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ParsedTokenSpan:
    """Normalized lexical token aligned back to raw character and UTF-8 byte offsets."""

    token: str
    kind: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    raw_slice: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "kind": self.kind,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "raw_slice": self.raw_slice,
        }


@dataclass(frozen=True)
class ImpurityLimit:
    """Normalized gas impurity ceiling expressed in volume ppm."""

    species: str
    max_ppm: float
    raw_value: float
    raw_unit: str
    span: ParsedTokenSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "species": self.species,
            "max_ppm": self.max_ppm,
            "raw_value": self.raw_value,
            "raw_unit": self.raw_unit,
            "span": self.span.to_dict() if self.span is not None else None,
        }


@dataclass(frozen=True)
class PressureRequirement:
    """Normalized delivery pressure target converted to MPa."""

    target_mpa: float
    raw_value: float
    raw_unit: str
    span: ParsedTokenSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_mpa": self.target_mpa,
            "raw_value": self.raw_value,
            "raw_unit": self.raw_unit,
            "span": self.span.to_dict() if self.span is not None else None,
        }


@dataclass(frozen=True)
class LexerDiagnostics:
    """Sanitization statistics captured while removing BOM and zero-width markers."""

    had_bom: bool
    removed_zero_width_count: int
    fullwidth_folded_count: int
    raw_char_len: int
    raw_utf8_byte_len: int
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "had_bom": self.had_bom,
            "removed_zero_width_count": self.removed_zero_width_count,
            "fullwidth_folded_count": self.fullwidth_folded_count,
            "raw_char_len": self.raw_char_len,
            "raw_utf8_byte_len": self.raw_utf8_byte_len,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class ArgonRequestSpec:
    """Structured demand profile consumed by downstream recall and permit modules."""

    raw_query: str
    normalized_query: str
    target_bay: str
    required_grade: str
    max_o2_ppm: float
    max_n2_ppm: float
    max_h2o_ppm: float
    target_pressure_mpa: float
    min_volume_m3: float
    impurities: tuple[ImpurityLimit, ...] = field(default_factory=tuple)
    pressure: PressureRequirement | None = None
    tokens: tuple[ParsedTokenSpan, ...] = field(default_factory=tuple)
    diagnostics: LexerDiagnostics | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_query": self.raw_query,
            "normalized_query": self.normalized_query,
            "target_bay": self.target_bay,
            "required_grade": self.required_grade,
            "max_o2_ppm": self.max_o2_ppm,
            "max_n2_ppm": self.max_n2_ppm,
            "max_h2o_ppm": self.max_h2o_ppm,
            "target_pressure_mpa": self.target_pressure_mpa,
            "min_volume_m3": self.min_volume_m3,
            "impurities": [item.to_dict() for item in self.impurities],
            "pressure": self.pressure.to_dict() if self.pressure is not None else None,
            "tokens": [tok.to_dict() for tok in self.tokens],
            "diagnostics": self.diagnostics.to_dict() if self.diagnostics is not None else None,
        }
