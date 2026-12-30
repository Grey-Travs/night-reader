"""Typed configuration loaded from a TOML file.

Every tunable mentioned in the build spec is exposed here so behaviour can be
changed without touching code. Read with the 3.11+ stdlib ``tomllib``.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, Field


class AnthropicConfig(BaseModel):
    # NOTE: `temperature` and `max_output_tokens` used to live here. Neither was ever
    # forwarded to the SDK — Translator._options builds ClaudeAgentOptions from model,
    # effort, thinking and web_access only — and the comment on `temperature` described
    # a "forward it when the model accepts it" mechanism that was never written. They
    # are removed rather than left as tunables that quietly do nothing. Pydantic
    # ignores unknown keys, so an existing config.toml that still lists them loads fine.
    model: str = "claude-opus-5-5"
    effort: str = "high"
    thinking: bool = True
    web_access: bool = False
    api_retry_count: int = 4


class GoogleConfig(BaseModel):
    source_doc_id: str = "REPLACE_WITH_GOOGLE_DOC_ID"
    credentials_file: Path = Path("client_secret.json")
    token_file: Path = Path("token.json")
    flatten_child_tabs: bool = True


class PathsConfig(BaseModel):
    output_dir: Path = Path("chapters")
    glossary_json: Path = Path("glossary.json")
    glossary_md: Path = Path("glossary.md")
    glossary_pending: Path = Path("glossary_pending.json")
    state_file: Path = Path("state.json")
    audit_dir: Path = Path("audit")


class TranslationConfig(BaseModel):
    # NOTE: `include_prev_translation` and `romanization` used to live here and were
    # read by nothing. Removed rather than left advertised. Both name real gaps that
    # remain open (no cross-chapter context is ever passed; no romanization scheme is
    # enforced), but a dead knob is worse than an honest absence — it reads as a
    # setting you can turn on.
    chunk_threshold: int = 12000
    continuity_paragraphs: int = 3
    # Per-novel framing for the system prompt (genre/tone/audience). Empty = a neutral
    # "Korean web novel". Set per project so a fantasy serial isn't framed as romance.
    style_note: str = ""
    # Per-novel free-form instructions appended to every chapter's user message
    # (e.g. "render sound effects in italics", "the protagonist speaks formally").
    extra_instruction: str = ""
    honorific_note: str = (
        "Keep -hyung and similar relational honorifics attached to names; "
        "localize or drop the address particles -ssi, -ya, -ah, -nim into natural English."
    )
    # Automatic AI deep-check after translation: off | flagged | always.
    deep_check: str = "flagged"
    # Compare each finished chapter with its Korean and flag wrong meanings
    # (translation_bot/meaning.py). Only flags; one more Claude call per chapter.
    meaning_check: bool = True
    # Give each chapter the end of the one before, the story so far and the cast
    # (translation_bot/story.py). One small extra call per chapter keeps the notes.
    story_memory: bool = True
    # Smooth stiff lines with the Korean alongside (translation_bot/polish.py).
    polish: bool = True
    # The source doc mixes Korean tabs with already-translated English tabs. Skip
    # tabs that are already English (below this Hangul fraction) instead of wastefully
    # "translating" English -> English.
    skip_non_korean: bool = True
    min_hangul_fraction: float = 0.15


class ValidationConfig(BaseModel):
    # Korean -> English expands by character count (Korean is denser), so the band
    # is wider than a same-script pair. ~2.0-2.5x is typical and faithful.
    length_ratio_min: float = 1.6
    length_ratio_max: float = 3.2
    paragraph_tolerance: int = 2          # absolute floor
    paragraph_tolerance_pct: float = 0.05  # OR this fraction of source paragraphs, whichever is larger
    dialogue_tolerance: int = 3


class PhoneConfig(BaseModel):
    # A fast first look at each photo taken in the phone app, by a small model, so a
    # photo that can't be read is flagged while the book is still open at that page.
    quick_look: bool = True
    quick_look_model: str = "claude-haiku-4-5-20251001"
    # Ask Windows not to sleep while there is work for the phone (server/keep_awake.py).
    keep_awake: bool = True


class Config(BaseModel):
    anthropic: AnthropicConfig = Field(default_factory=AnthropicConfig)
    google: GoogleConfig = Field(default_factory=GoogleConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    translation: TranslationConfig = Field(default_factory=TranslationConfig)
    validation: ValidationConfig = Field(default_factory=ValidationConfig)
    phone: PhoneConfig = Field(default_factory=PhoneConfig)

    @classmethod
    def load(cls, path: str | Path = "config.toml") -> "Config":
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(
                f"Config file not found: {path}. Copy config.example.toml to {path} and edit it."
            )
        with path.open("rb") as fh:
            data = tomllib.load(fh)
        return cls.model_validate(data)
