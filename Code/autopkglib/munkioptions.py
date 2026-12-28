#!/usr/local/autopkg/python
"""Read makepkginfo's command line options without Munki's tools.

The names, and what is accepted, follow Munki's pkginfoOptions.swift.
"""

import re
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

__all__ = ["OptionError", "parse_options"]


class OptionError(Exception):
    """Raised for options that makepkginfo refuses, or that need macOS."""


def _version(value: str) -> str:
    if not re.match(r"[0-9]", value):
        raise OptionError("has to start with a digit")
    return value


def _mode(value: str) -> str:
    if not re.search(r"[augo]+[=+-][rstwxXugo]+", value):
        raise OptionError("has to be a symbolic mode")
    return value


def _date(value: str) -> datetime:
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(Z|[+-]\d\d:?\d\d)", value):
        raise OptionError("has to be a date such as 2026-01-31T17:00:00Z")
    try:
        date = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError as err:
        raise OptionError("is not a valid date") from err
    # Property lists have dates in UTC, and plistlib wants them without a zone.
    return date.astimezone(timezone.utc).replace(tzinfo=None)


def _one_of(*choices: str) -> Callable[[str], str]:
    def check(value: str) -> str:
        if value not in choices:
            raise OptionError(f"has to be one of {', '.join(choices)}")
        return value

    return check


def _pair(value: str) -> tuple[str, str]:
    key, equals, content = value.partition("=")
    if not equals:
        raise OptionError("has to look like key=value")
    return key, content


_RESTART = _one_of("None", "RequireRestart", "RecommendRestart", "RequireLogout")

# Options with one value. The first name without its dashes is what it is stored as.
_VALUES: dict[str, Callable[[str], Any]] = {
    "--name": str,
    "--displayname": str,
    "--description": str,
    "--pkgvers": _version,
    "--RestartAction": _RESTART,
    "--RestartActionForUninstall": _RESTART,
    "--uninstall-method --uninstall_method": str,
    "--installcheck-script --installcheck_script": str,
    "--uninstallcheck-script --uninstallcheck_script": str,
    "--preinstall-script --preinstall_script": str,
    "--postinstall-script --postinstall_script": str,
    "--preuninstall-script --preuninstall_script": str,
    "--postuninstall-script --postuninstall_script": str,
    "--uninstall-script --uninstall_script": str,
    "--version-script --version_script": str,
    "--itemname --appname -i -a": str,
    "--destinationpath -d": str,
    "--destinationitemname --destinationitem": str,
    "--owner --user -o": str,
    "--group -g": str,
    "--mode -m": _mode,
    "--pkgname -p": str,
    "--uninstalleritem --uninstallerdmg --uninstallerpkg --uninstallpkg -U": str,
    "--force-install-after-date --force_install_after_date": _date,
    "--minimum-munki-version --minimum_munki_version": _version,
    "--minimum-os-version --minimum_os_version": _version,
    "--maximum-os-version --maximum_os_version": _version,
    "--category": str,
    "--developer": str,
    "--icon-name --icon_name --iconname --icon": str,
    "--notes": str,
    "--download-on-low-data --download_on_low_data": _one_of("auto", "always", "never"),
}
# Options that can be given more than once.
_LISTS: dict[str, Callable[[str], Any]] = {
    "--file -f": str,
    "--arch --supported_architecture --supported-architecture": _one_of(
        "x86_64", "arm64"
    ),
    "--update-for --update_for -u": str,
    "--requires -r": str,
    "--blocking-application --blocking_application -b": str,
    "--catalog -c": str,
    "--installer-environment --installer_environment -E": _pair,
}
_FLAGS = (
    "--unattended-install --unattended_install",
    "--unattended-uninstall --unattended_uninstall",
    "--autoremove",
    "--OnDemand",
)


def _by_name(options: Sequence[str] | dict[str, Any]) -> dict[str, str]:
    return {name: names for names in options for name in names.split()}


_VALUE_NAMES, _LIST_NAMES, _FLAG_NAMES = map(_by_name, (_VALUES, _LISTS, _FLAGS))


def _key(names: str) -> str:
    return names.split()[0].lstrip("-").replace("-", "_")


def parse_options(arguments: Sequence[str]) -> dict[str, Any]:
    """Return the options that are set, by their first name with underscores.

    Options that can be given more than once have a list.
    """
    options: dict[str, Any] = {}
    remaining = list(arguments)
    while remaining:
        argument = remaining.pop(0)
        if not isinstance(argument, str):
            raise OptionError(f"makepkginfo option {argument!r} is not text")
        name, equals, value = argument.partition("=")
        if name in _FLAG_NAMES and not equals:
            options[_key(_FLAG_NAMES[name])] = True
            continue
        if name in _VALUE_NAMES:
            names, check = _VALUE_NAMES[name], _VALUES[_VALUE_NAMES[name]]
        elif name in _LIST_NAMES:
            names, check = _LIST_NAMES[name], _LISTS[_LIST_NAMES[name]]
        else:
            raise OptionError(
                f"makepkginfo option {argument!r} is unknown, or only supported on macOS"
            )
        if not equals:
            if not remaining or str(remaining[0]).startswith("-"):
                raise OptionError(f"makepkginfo option {name} needs a value")
            value = str(remaining.pop(0))
        elif not value:
            raise OptionError(f"makepkginfo option {name} needs a value")
        try:
            checked = check(value)
        except OptionError as err:
            raise OptionError(
                f"makepkginfo option {name} {err}, not {value!r}"
            ) from err
        if name in _LIST_NAMES:
            options.setdefault(_key(names), []).append(checked)
        else:
            options[_key(names)] = checked
    pairs = options.get("installer_environment", [])
    if len(dict(pairs)) != len(pairs):
        raise OptionError("makepkginfo option --installer-environment repeats a key")
    return options
