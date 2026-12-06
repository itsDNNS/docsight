"""Canonical in-app glossary data model and loader."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote

from app.glossary_legal_texts import TKG_57_ABS_4, TKG_58, TKG_LEGAL_REVIEW_DATE

GLOSSARY_LEVELS: tuple[str, ...] = ("eli5", "basic", "advanced", "technician")


def _unique(values: Iterable[str]) -> tuple[str, ...]:
    """Return non-empty strings with stable order and case-insensitive de-duplication."""
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        cleaned = value.strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return tuple(result)


@dataclass(frozen=True)
class GlossaryTerm:
    """A canonical glossary term with stable IDs and multi-level explanations."""

    id: str
    category: str
    title: dict[str, str]
    aliases: dict[str, tuple[str, ...]]
    levels: dict[str, dict[str, str]]
    misconceptions: dict[str, tuple[str, ...]]
    related: tuple[str, ...]
    protected_terms: tuple[str, ...]
    # Language-neutral aliases (e.g. "DOCSIS 3.1") appended in every language
    universal_aliases: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    source_pages: tuple[str, ...] = ()
    ui_contexts: tuple[str, ...] = ()
    media: tuple[dict[str, Any], ...] = ()
    legal_texts: tuple[dict[str, Any], ...] = ()
    legal_review_date: str = ""

    def localized(self, lang: str = "en") -> dict[str, Any]:
        """Return a template-friendly localized term, falling back to English."""
        translation = _localized_term_payload(self.id, lang)
        title = translation.get("title") or self.title.get(lang) or self.title["en"]
        aliases = tuple(translation.get("aliases") or self.aliases.get(lang) or self.aliases.get("en", ()))
        aliases = _unique((*aliases, *self.universal_aliases))
        translated_levels = translation.get("levels") if isinstance(translation.get("levels"), dict) else {}
        native_levels = self.levels.get(lang, {})
        english_levels = self.levels["en"]
        levels = {
            level: (
                str(translated_levels.get(level) or native_levels.get(level) or english_levels.get(level) or "").strip()
            )
            for level in GLOSSARY_LEVELS
        }
        misconceptions = tuple(translation.get("misconceptions") or self.misconceptions.get(lang) or self.misconceptions.get("en", ()))
        media = _merge_localized_media(self.id, self.media, translation, lang)
        return {
            "id": self.id,
            "category": self.category,
            "title": title,
            "aliases": list(aliases),
            "levels": dict(levels),
            "misconceptions": list(misconceptions),
            "related": list(self.related),
            "protected_terms": list(self.protected_terms),
            "tags": list(_unique(self.tags)),
            "source_pages": list(_unique(self.source_pages)),
            "ui_contexts": list(_unique(self.ui_contexts)),
            "media": media,
            "legal_texts": [dict(item) for item in self.legal_texts],
            "legal_review_date": self.legal_review_date,
        }


@dataclass(frozen=True)
class GlossaryCategory:
    """A glossary category for browsing and future filtering."""

    id: str
    title: dict[str, str]
    description: dict[str, str]

    def localized(self, lang: str = "en") -> dict[str, str]:
        translation = _localized_category_payload(self.id, lang)
        return {
            "id": self.id,
            "title": translation.get("title") or self.title.get(lang) or self.title["en"],
            "description": translation.get("description") or self.description.get(lang) or self.description["en"],
        }


_GLOSSARY_I18N_DIR = Path(__file__).with_name("glossary_i18n")

# Statutory texts stay verbatim in app.glossary_legal_texts and attach to their term by ID.
_LEGAL_TEXT_REFS: dict[str, tuple[tuple[dict[str, Any], ...], str]] = {
    "tkg_rights_de": ((TKG_58, TKG_57_ABS_4), TKG_LEGAL_REVIEW_DATE),
}


def _term(item: dict[str, Any]) -> GlossaryTerm:
    """Build a canonical term from one entry of the English glossary catalog."""
    legal_texts, legal_review_date = _LEGAL_TEXT_REFS.get(item["id"], ((), ""))
    misconceptions = tuple(item.get("misconceptions", ()))
    return GlossaryTerm(
        id=item["id"],
        category=item["category"],
        title={"en": item["title"]},
        aliases={"en": tuple(item["aliases"])},
        levels={"en": dict(item["levels"])},
        misconceptions={"en": misconceptions} if misconceptions else {},
        related=tuple(item["related"]),
        protected_terms=tuple(item["protected_terms"]),
        universal_aliases=tuple(item.get("universal_aliases", ())),
        tags=tuple(item.get("tags", ())),
        source_pages=tuple(item.get("source_pages", ())),
        ui_contexts=tuple(item.get("ui_contexts", ())),
        media=tuple(item.get("media", ())),
        legal_texts=legal_texts,
        legal_review_date=legal_review_date,
    )


def _load_english_catalog() -> tuple[tuple[GlossaryCategory, ...], tuple[GlossaryTerm, ...]]:
    """Load the canonical English categories and terms from glossary_i18n/en.json."""
    with (_GLOSSARY_I18N_DIR / "en.json").open(encoding="utf-8") as handle:
        data = json.load(handle)
    categories = tuple(
        GlossaryCategory(id=item["id"], title={"en": item["title"]}, description={"en": item["description"]})
        for item in data["categories"]
    )
    return categories, tuple(_term(item) for item in data["terms"])


_CATEGORIES, _TERMS = _load_english_catalog()


_STATIC_ROOT = Path(__file__).with_name("static")
_MALFORMED_PERCENT_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _decode_static_media_src(src: str) -> str | None:
    """Decode a root-relative static URL while rejecting ambiguous URL syntax."""
    decoded = src
    for _ in range(4):
        if _MALFORMED_PERCENT_ESCAPE.search(decoded):
            return None
        try:
            next_value = unquote(decoded, errors="strict")
        except UnicodeDecodeError:
            return None
        if next_value == decoded:
            break
        decoded = next_value
    else:
        return None
    if _MALFORMED_PERCENT_ESCAPE.search(decoded):
        return None
    return decoded


def _static_media_file(src: str, static_root: Path) -> Path | None:
    """Map a validated static URL to a contained regular file."""
    decoded_src = _decode_static_media_src(src)
    if (
        decoded_src is None
        or not decoded_src.startswith("/static/")
        or decoded_src.startswith("//")
        or "\\" in decoded_src
        or "?" in decoded_src
        or "#" in decoded_src
        or "\x00" in decoded_src
    ):
        return None
    relative_parts = decoded_src.removeprefix("/static/").split("/")
    if not relative_parts or any(part in {"", ".", ".."} for part in relative_parts):
        return None
    try:
        root = static_root.resolve()
        candidate = root.joinpath(*relative_parts).resolve()
    except (OSError, RuntimeError):
        return None
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _validate_media_entries(
    term_id: str,
    media: Iterable[dict[str, Any]],
    static_root: Path,
) -> list[str]:
    """Validate optional glossary media stays local, explicit, and accessible."""
    errors: list[str] = []
    for index, item in enumerate(media):
        if not isinstance(item, dict):
            errors.append(f"{term_id}: media {index} must be an object")
            continue
        raw_src = item.get("src", "")
        raw_alt = item.get("alt", "")
        raw_caption = item.get("caption", "")
        src = raw_src.strip() if isinstance(raw_src, str) else ""
        alt = raw_alt.strip() if isinstance(raw_alt, str) else ""
        caption = raw_caption.strip() if isinstance(raw_caption, str) else ""
        if not src:
            errors.append(f"{term_id}: media {index} missing src")
        else:
            media_file = _static_media_file(src, static_root)
            if media_file is None:
                errors.append(f"{term_id}: media {index} src must be a local static path")
            elif not media_file.is_file():
                errors.append(f"{term_id}: media {index} src must resolve to an existing regular file")
        if not alt:
            errors.append(f"{term_id}: media {index} missing alt")
        # The size reserves the image's space before the lazy image loads
        if not all(isinstance(item.get(key), int) and item[key] > 0 for key in ("width", "height")):
            errors.append(f"{term_id}: media {index} needs a positive width and height")
        if "caption" in item and not caption:
            errors.append(f"{term_id}: media {index} empty caption")
    return errors


def _normalize_lang(lang: str | None) -> str:
    """Normalize request/app locale IDs to glossary localization file names."""
    if not lang:
        return "en"
    return lang.split("-", 1)[0].split("_", 1)[0].lower()


@lru_cache(maxsize=1)
def _load_glossary_localizations() -> dict[str, dict[str, Any]]:
    """Load optional localized glossary catalogs from JSON files."""
    catalogs: dict[str, dict[str, Any]] = {}
    if not _GLOSSARY_I18N_DIR.exists():
        return catalogs
    for path in sorted(_GLOSSARY_I18N_DIR.glob("*.json")):
        lang = path.stem
        if lang == "en":
            continue
        with path.open(encoding="utf-8-sig") as handle:
            data = json.load(handle)
        for item in data.get("terms", []):
            if not isinstance(item, dict):
                continue
            for field in ("legal_texts", "legal_review_date"):
                if field in item:
                    raise ValueError(f"{item.get('id', '<unknown>')}: glossary localization must not localize {field}")
        categories = {item["id"]: item for item in data.get("categories", [])}
        terms = {item["id"]: item for item in data.get("terms", [])}
        catalogs[lang] = {"categories": categories, "terms": terms}
    return catalogs


def get_glossary_localization_languages() -> tuple[str, ...]:
    """Return language IDs that provide localized glossary term content."""
    return tuple(sorted(_load_glossary_localizations()))


def _localized_term_payload(term_id: str, lang: str) -> dict[str, Any]:
    catalog = _load_glossary_localizations().get(_normalize_lang(lang), {})
    term = catalog.get("terms", {}).get(term_id, {})
    return term if isinstance(term, dict) else {}


def _merge_localized_media(
    term_id: str,
    canonical_media: tuple[dict[str, Any], ...],
    translation: dict[str, Any],
    lang: str,
) -> list[dict[str, Any]]:
    """Merge localized descriptions onto canonical media without duplicating paths."""
    canonical: list[dict[str, Any]] = []
    for source_item in canonical_media:
        item = dict(source_item)
        src = item.get("src")
        if isinstance(src, str):
            decoded_src = _decode_static_media_src(src.strip())
            if decoded_src is not None:
                item["src"] = decoded_src
        canonical.append(item)
    normalized_lang = _normalize_lang(lang)
    if normalized_lang == "en" or normalized_lang not in _load_glossary_localizations():
        return canonical
    if not canonical:
        return canonical

    localized = translation.get("media")
    if not isinstance(localized, list) or len(localized) != len(canonical):
        raise ValueError(f"{term_id}: localized media must match canonical media length for {normalized_lang}")

    merged: list[dict[str, Any]] = []
    for index, (canonical_item, localized_item) in enumerate(zip(canonical, localized, strict=True)):
        if not isinstance(localized_item, dict):
            raise ValueError(f"{term_id}: localized media {index} must be an object for {normalized_lang}")
        if "src" in localized_item:
            raise ValueError(f"{term_id}: localized media {index} must not override src for {normalized_lang}")
        alt = localized_item.get("alt")
        if not isinstance(alt, str) or not alt.strip():
            raise ValueError(f"{term_id}: localized media {index} missing alt for {normalized_lang}")
        item = {**canonical_item, "alt": alt.strip()}
        caption = localized_item.get("caption")
        if canonical_item.get("caption") and (not isinstance(caption, str) or not caption.strip()):
            raise ValueError(f"{term_id}: localized media {index} missing caption for {normalized_lang}")
        if isinstance(caption, str) and caption.strip():
            item["caption"] = caption.strip()
        merged.append(item)
    return merged


def _localized_category_payload(category_id: str, lang: str) -> dict[str, Any]:
    catalog = _load_glossary_localizations().get(_normalize_lang(lang), {})
    category = catalog.get("categories", {}).get(category_id, {})
    return category if isinstance(category, dict) else {}



def _category_ids() -> set[str]:
    return {category.id for category in _CATEGORIES}


def validate_glossary_catalog(
    terms: Iterable[GlossaryTerm] = _TERMS,
    *,
    static_root: Path | None = None,
) -> list[str]:
    """Return schema/link validation errors for the glossary catalog."""
    errors: list[str] = []
    seen: set[str] = set()
    term_list = list(terms)
    term_ids = {term.id for term in term_list}
    category_ids = _category_ids()
    normalized_aliases: dict[str, str] = {}

    for term in term_list:
        if not term.id:
            errors.append("term id is required")
        if term.id in seen:
            errors.append(f"duplicate term id: {term.id}")
        seen.add(term.id)
        if term.category not in category_ids:
            errors.append(f"{term.id}: unknown category {term.category}")
        if not term.title.get("en"):
            errors.append(f"{term.id}: missing English title")
        if "en" not in term.levels:
            errors.append(f"{term.id}: missing English levels")
            continue
        for level in GLOSSARY_LEVELS:
            text = term.levels["en"].get(level, "").strip()
            if not text:
                errors.append(f"{term.id}: missing {level} level")
        for related_id in term.related:
            if related_id not in term_ids:
                errors.append(f"{term.id}: unknown related term {related_id}")
            if related_id == term.id:
                errors.append(f"{term.id}: related term points to itself")
        for token in term.protected_terms:
            if not token:
                errors.append(f"{term.id}: empty protected term")
        errors.extend(_validate_media_entries(term.id, term.media, static_root or _STATIC_ROOT))
        if term.legal_texts:
            if not term.legal_review_date:
                errors.append(f"{term.id}: legal texts requires legal review date")
            else:
                try:
                    date.fromisoformat(term.legal_review_date)
                except (TypeError, ValueError):
                    errors.append(f"{term.id}: invalid legal review date")
            for index, legal_text in enumerate(term.legal_texts):
                if not isinstance(legal_text, dict):
                    errors.append(f"{term.id}: legal text {index} must be an object")
                    continue
                for field in ("id", "label"):
                    value = legal_text.get(field)
                    if not isinstance(value, str) or not value.strip():
                        errors.append(f"{term.id}: legal text {index} missing {field}")
                if not isinstance(legal_text.get("excerpt"), bool):
                    errors.append(f"{term.id}: legal text {index} excerpt must be a bool")
                source_url = legal_text.get("source_url")
                if not isinstance(source_url, str) or not source_url.startswith(
                    "https://www.gesetze-im-internet.de/"
                ):
                    errors.append(f"{term.id}: legal text {index} must use an official HTTPS source")
                paragraphs = legal_text.get("paragraphs")
                if not isinstance(paragraphs, (tuple, list)) or not paragraphs:
                    errors.append(f"{term.id}: legal text {index} requires non-empty paragraphs")
                else:
                    for paragraph_index, paragraph in enumerate(paragraphs):
                        if not isinstance(paragraph, str) or not paragraph.strip():
                            errors.append(
                                f"{term.id}: legal text {index} requires non-empty paragraph {paragraph_index}"
                            )
        elif term.legal_review_date:
            errors.append(f"{term.id}: orphan legal review date")
        for field in ("tags", "source_pages", "ui_contexts"):
            for value in getattr(term, field):
                if not value.strip():
                    errors.append(f"{term.id}: empty {field[:-1]}")
        for alias in (term.title.get("en", ""), *term.aliases.get("en", ()), *term.universal_aliases):
            normalized = alias.strip().casefold()
            if not normalized:
                errors.append(f"{term.id}: empty alias")
                continue
            previous = normalized_aliases.setdefault(normalized, term.id)
            if previous != term.id:
                errors.append(f"{term.id}: duplicate alias '{alias}' also used by {previous}")

    return errors


# The DOCSight view in which each UI context appears, so an article can link to the
# places where its term shows up. Contexts without a view of their own map to None.
UI_CONTEXT_VIEWS: dict[str, str | None] = {
    "dashboard": "live",
    "dashboard_docsis_basics": "live",
    "dashboard_docsis_group": "live",
    "dashboard_error_cards": "live",
    "dashboard_health": "live",
    "dashboard_signal_cards": "live",
    "channel_tables": "channels",
    "channel_timeline": "channels",
    "upstream_channels": "channels",
    "signal_trends": "trends",
    "modulation_view": "modulation",
    "modulation_performance": "modulation",
    "segment_utilization": "segment-utilization",
    "correlation_analysis": "correlation",
    "speedtest_correlation": "correlation",
    "speedtest": "speedtest",
    "connection_monitor": "connection-monitor",
    "gaming_index": "gaming",
    "bqm": "bqm",
    "smokeping": "smokeping",
    "event_log": "events",
    "incident_journal": "journal",
    "before_after_comparison": "comparison",
    "bnetza": "bnetz",
    "de_tkg_compensation": None,
    "doctor_diagnostics": None,
    "in_app_glossary": None,
    "llm_export": None,
    "pwa_offline": None,
    "smart_capture": None,
}


def glossary_term_views(term: dict[str, Any]) -> list[str]:
    """Return the views a term appears in, in context order and without repeats."""
    views: list[str] = []
    for context in term.get("ui_contexts", []):
        view = UI_CONTEXT_VIEWS.get(context)
        if view and view not in views:
            views.append(view)
    return views


def get_glossary_categories(lang: str = "en") -> list[dict[str, str]]:
    """Return localized glossary categories."""
    return [category.localized(lang) for category in _CATEGORIES]


def get_glossary_terms(lang: str = "en") -> list[dict[str, Any]]:
    """Return localized glossary terms sorted as one global alphabetical dictionary."""
    localized = [term.localized(lang) for term in _TERMS]
    return sorted(localized, key=lambda item: item["title"].casefold())


def get_glossary_term(term_id: str, lang: str = "en") -> dict[str, Any] | None:
    """Return one localized glossary term by stable ID."""
    for term in _TERMS:
        if term.id == term_id:
            return term.localized(lang)
    return None
