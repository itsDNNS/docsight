"""Find community modules that still need a relaxed Content-Security-Policy.

DOCSight's policy blocks inline scripts and enforces Trusted Types. A community
module written before these rules may carry inline JavaScript or write HTML past
the docsight policy (window.docsightHTML), so while such a module is enabled the
policy relaxes that rule and Doctor names the module. A module declares
"trustedTypes": true in its manifest once all its HTML goes through the policy.
"""

from __future__ import annotations

from pathlib import Path

from bs4 import BeautifulSoup

# Script types the browser runs or checks like inline code (HTML Standard); any other type,
# parameters included, is an inert data block.
SCRIPT_TYPES = {"", "module", "importmap", "speculationrules", "text/javascript", "application/javascript", "application/ecmascript",
                "application/x-ecmascript", "application/x-javascript", "text/ecmascript", "text/jscript",
                "text/livescript", "text/x-ecmascript", "text/x-javascript",
                *(f"text/javascript1.{n}" for n in range(6))}
URL_ATTRIBUTES = {"href", "src", "action", "formaction"}
TEMPLATE_SUFFIXES = {".html", ".htm", ".jinja", ".jinja2", ".j2"}
TEMPLATE_CONTRIBUTIONS = ("tab", "card", "settings", "dialogs")
SCRIPT_SUFFIXES = {".js", ".mjs"}


def _files(module_path: str | Path, suffixes: set[str]) -> list[Path]:
    return sorted(p for p in Path(module_path).rglob("*") if p.suffix.lower() in suffixes and p.is_file())


def _templates(module_path: str | Path, contributes: object) -> list[Path]:
    """Template files by name, plus declared templates the loader accepts under any name."""
    root = Path(module_path).resolve()
    declared = [(root / str(contributes[key])).resolve() for key in TEMPLATE_CONTRIBUTIONS
                if isinstance(contributes, dict) and contributes.get(key)]
    inside = {p for p in declared if p.is_relative_to(root) and p.is_file()}
    return sorted(inside.union(_files(root, TEMPLATE_SUFFIXES)))


def template_has_inline_code(text: str, external: bool = False) -> bool:
    """True for an executable inline <script>, an on*= attribute or a javascript: URL.

    With external=True a <script src> counts too, since it may come from a module route.
    """
    for tag in BeautifulSoup(text, "html.parser").find_all(True):
        if tag.name == "script" and (external or not tag.get("src")):
            if str(tag.get("type", "")).strip().lower() in SCRIPT_TYPES:
                return True
        for name, value in tag.attrs.items():
            if name.lower().startswith("on") and len(name) > 2:
                return True
            if name.lower() in URL_ATTRIBUTES and str(value).strip().lower().startswith("javascript:"):
                return True
    return False


def module_has_inline_code(module_path: str | Path, contributes: object = None, external: bool = False) -> bool:
    """True when any HTML template of the module carries inline JavaScript."""
    for path in _templates(module_path, contributes):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if template_has_inline_code(text, external):
            return True
    return False


def module_needs_report_only(declared: object, module_path: str | Path, contributes: object = None) -> bool:
    """True when a module runs JavaScript without declaring Trusted Types support."""
    return declared is not True and (
        bool(_files(module_path, SCRIPT_SUFFIXES)) or module_has_inline_code(module_path, contributes, external=True)
    )


def _enabled_community(modules, needs) -> tuple[str, ...]:
    return tuple(mod.id for mod in modules if not mod.builtin and mod.enabled and not mod.error and needs(mod))


def modules_with_inline_code(modules) -> tuple[str, ...]:
    """Ids of enabled community modules that need inline scripts."""
    return _enabled_community(modules, lambda mod: module_has_inline_code(mod.path, mod.contributes))


def modules_without_trusted_types(modules) -> tuple[str, ...]:
    """Ids of enabled community modules that keep Trusted Types in report-only mode."""
    return _enabled_community(modules, lambda mod: module_needs_report_only(mod.trusted_types, mod.path, mod.contributes))
