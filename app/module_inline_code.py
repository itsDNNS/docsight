"""Find community modules that still need a relaxed Content-Security-Policy.

DOCSight's policy blocks inline scripts and enforces Trusted Types. A community
module written before these rules may carry inline JavaScript or write HTML past
the docsight policy (window.docsightHTML), so while such a module is enabled the
policy relaxes that rule and Doctor names the module. A module declares
"trustedTypes": true in its manifest once all its HTML goes through the policy.
"""

from __future__ import annotations

import re
from pathlib import Path

from bs4 import BeautifulSoup

# The scan reads templates as written and errs toward counting: missing a script would block it,
# counting one too many keeps today's relaxed policy.
DATA_SCRIPT_TYPES = {"application/json", "application/ld+json"}
URL_ATTRIBUTES = {"href", "src", "action", "formaction"}
TEMPLATE_SUFFIXES = (".html", ".htm", ".jinja", ".jinja2", ".j2")
SCRIPT_SUFFIXES = (".js", ".mjs")


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:  # an unreadable entry is skipped, as its read would be
        return False


def _files(module_path: str | Path, suffixes: tuple[str, ...] = ("",)) -> list[Path]:
    return sorted(p for p in Path(module_path).rglob("*") if p.name.lower().endswith(suffixes) and _is_file(p))


def _templates(module_path: str | Path) -> list[Path]:
    """Everything Jinja can render from templates/, whatever its name, and template files anywhere."""
    found = [*_files(Path(module_path) / "templates"), *_files(module_path, TEMPLATE_SUFFIXES)]
    return sorted({str(path): path for path in found}.values())  # by name: Windows paths ignore case


def template_has_inline_code(text: str, external: bool = False) -> bool:
    """True for an executable inline <script>, an on*= attribute or a javascript: URL.

    With external=True a <script src> counts too, since it may come from a module route.
    """
    for tag in BeautifulSoup(text, "html.parser").find_all(True):
        if tag.name == "script" and (external or not tag.get("src")):
            if str(tag.get("type", "")).strip().lower() not in DATA_SCRIPT_TYPES:
                return True
        for name, value in tag.attrs.items():
            if name.lower().startswith("on") and len(name) > 2:
                return True
            if name.lower() in URL_ATTRIBUTES and re.sub(r"[\x00-\x20]+", "", str(value)).lower().startswith("javascript:"):
                return True
    return False


def module_has_inline_code(module_path: str | Path, external: bool = False) -> bool:
    """True when any HTML template of the module carries inline JavaScript."""
    for path in _templates(module_path):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if template_has_inline_code(text, external):
            return True
    return False


def module_needs_report_only(declared: object, module_path: str | Path, contributes: object) -> bool:
    """True when a module may run JavaScript without declaring Trusted Types support.

    Its own routes can serve pages and scripts that no file shows, so they count too.
    """
    return declared is not True and (
        (isinstance(contributes, dict) and "routes" in contributes)
        or bool(_files(module_path, SCRIPT_SUFFIXES)) or module_has_inline_code(module_path, external=True)
    )


def _enabled_community(modules, needs) -> tuple[str, ...]:
    return tuple(mod.id for mod in modules if not mod.builtin and mod.enabled and not mod.error and needs(mod))


def modules_with_inline_code(modules) -> tuple[str, ...]:
    """Ids of enabled community modules that need inline scripts."""
    return _enabled_community(modules, lambda mod: module_has_inline_code(mod.path))


def modules_needing_report_only(modules) -> tuple[str, ...]:
    """Ids of enabled community modules that keep Trusted Types in report-only mode."""
    return _enabled_community(modules, lambda mod: module_needs_report_only(mod.trusted_types, mod.path, mod.contributes))
