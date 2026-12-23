"""Lightweight argparse helpers for fast construction and deferred subparsers."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Sequence
from difflib import get_close_matches
from functools import lru_cache
import gettext
import os
import sys
from typing import Any


_VALIDATION_FORMATTER = argparse.HelpFormatter(prog="", width=80)
_UNLOADED_SUBPARSER = object()
_CACHED_ARGPARSE_GETTEXT: Callable[[str], str] | None = None


def enable_cached_argparse_gettext() -> None:
    """Cache argparse gettext lookups keyed by active textdomain and locale env.

    CPython's gettext.find() does not cache missing .mo catalogs, so building
    large argparse trees under non-C locales repeats filesystem stat probes for
    the same three standard strings on every subparser.
    """
    global _CACHED_ARGPARSE_GETTEXT
    current = getattr(argparse, "_", None)
    if not callable(current):
        return
    if _CACHED_ARGPARSE_GETTEXT is not None and current is _CACHED_ARGPARSE_GETTEXT:
        return
    base = current

    @lru_cache(maxsize=256)
    def lookup(
        domain: str,
        localedir: str | None,
        language: str | None,
        lc_all: str | None,
        lc_messages: str | None,
        lang: str | None,
        message: str,
    ) -> str:
        del domain, localedir, language, lc_all, lc_messages, lang
        return base(message)

    def cached(message: str) -> str:
        domain = gettext.textdomain()
        env = os.environ
        return lookup(
            domain,
            gettext.bindtextdomain(domain),
            env.get("LANGUAGE"),
            env.get("LC_ALL"),
            env.get("LC_MESSAGES"),
            env.get("LANG"),
            message,
        )

    _CACHED_ARGPARSE_GETTEXT = cached
    argparse._ = cached  # type: ignore[attr-defined]


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, Any]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}


def _nested_commands(parser: argparse.ArgumentParser) -> Iterator[tuple[str, str]]:
    """Yield names and full commands breadth-first. Loads deferred parsers."""
    level = [parser]
    while level:
        following = []
        for owner in level:
            for name, child in _subcommands(owner).items():
                if child.prog.rpartition(" ")[2] == name:  # Aliases share the parser.
                    yield name, child.prog
                    following.append(child)
        level = following


def _command_hint(parser: argparse.ArgumentParser, value: object) -> str:
    """Suggest a nearby spelling, or the same command under another group."""
    word = str(value)
    names = _subcommands(parser)
    found = [f"{parser.prog} {name}" for name in get_close_matches(word, names, n=2, cutoff=0.75)]
    try:
        found += [prog for name, prog in _nested_commands(parser) if name.rstrip("s") == word.rstrip("s")]
    except (ImportError, RuntimeError):
        pass  # An optional command group may be unavailable on this platform.
    found = list(dict.fromkeys(found))
    more = f" and {len(found) - 6} more" if len(found) > 6 else ""
    return f"\nSimilar commands: {', '.join(found[:6])}{more}" if found else ""


def _selected_command(parser: argparse.ArgumentParser, words: Sequence[str]) -> argparse.ArgumentParser:
    for word in words:
        if word == "--":
            break
        if word in _subcommands(parser):
            parser = _subcommands(parser)[word]
    return parser


def _option_hint(command: argparse.ArgumentParser, extra: Sequence[str]) -> str:
    options = command._option_string_actions
    hints = []
    for word in extra:
        name = word.partition("=")[0]
        if not name.startswith("--"):
            continue
        if name in options:
            hints.append(f"Place {name} after '{command.prog}'")
        elif close := get_close_matches(name, options, n=2, cutoff=0.8):
            hints.append(f"Similar options: {', '.join(close)}")
    return "".join(f"\n{hint}" for hint in dict.fromkeys(hints))


class FastArgumentParser(argparse.ArgumentParser):
    """Skip terminal probes while building parsers and explain mistyped commands.

    Errors name the command that rejected the input. Suggestions run only
    after parsing fails, so they add nothing to a valid command.
    """

    _checking_argument = False

    def add_argument(self, *args: str, **kwargs: Any) -> argparse.Action:
        self._checking_argument = True
        try:
            return super().add_argument(*args, **kwargs)
        finally:
            self._checking_argument = False

    def parse_args(self, args: Any = None, namespace: Any = None) -> Any:
        words = list(sys.argv[1:] if args is None else args)
        parsed, extra = self.parse_known_args(words, namespace)
        if extra:
            command = _selected_command(self, words)
            message = f"unrecognized arguments: {' '.join(extra)}{_option_hint(command, extra)}"
            if not self.exit_on_error:
                raise argparse.ArgumentError(None, message)
            command.error(message)
        return parsed

    def _check_value(self, action: argparse.Action, value: Any) -> None:
        try:
            super()._check_value(action, value)
        except argparse.ArgumentError as exc:
            if isinstance(action, argparse._SubParsersAction):
                exc.message += _command_hint(self, value)
            raise

    def _get_formatter(self, *args: Any, **kwargs: Any) -> argparse.HelpFormatter:
        if (
            self._checking_argument
            and not args
            and not kwargs
            and self.formatter_class._format_args is argparse.HelpFormatter._format_args
        ):
            return _VALIDATION_FORMATTER
        return super()._get_formatter(*args, **kwargs)


class LazySubParsersProxy:
    """Register deferred subparsers into the owning action's map without duplicating help entries."""

    def __init__(
        self,
        action: LazySubParsersAction,
        parser_class: type[argparse.ArgumentParser],
    ) -> None:
        self._action = action
        self._parser_class = parser_class

    def register_parser(
        self,
        name: str,
        parser: argparse.ArgumentParser,
        *,
        aliases: Any = (),
        deprecated: bool = False,
    ) -> argparse.ArgumentParser:
        mapping = self._action._name_parser_map
        dict.__setitem__(mapping, name, parser)
        for alias in aliases:
            dict.__setitem__(mapping, alias, parser)
        if deprecated:
            self._action._deprecated.add(name)
            self._action._deprecated.update(aliases)
        return parser

    def add_parser(self, name: str, *, deprecated: bool = False, **kwargs: Any) -> argparse.ArgumentParser:
        if kwargs.get("prog") is None:
            kwargs["prog"] = f"{self._action._prog_prefix} {name}"
        if kwargs.get("color") is None and hasattr(self._action, "_color"):
            kwargs["color"] = self._action._color
        aliases = kwargs.pop("aliases", ())
        kwargs.pop("help", None)
        parser = self._parser_class(**kwargs)
        return self.register_parser(name, parser, aliases=aliases, deprecated=deprecated)


class LazyParserMap(dict[str, Any]):
    """Preserve all command keys while materializing subparsers on first lookup."""

    def __init__(self, action: LazySubParsersAction) -> None:
        super().__init__()
        self._action = action
        self._loaders: dict[str, Any] = {}

    def _load(self, key: str) -> None:
        loader = self._loaders.get(key)
        if loader is None:
            return
        builder = self._action._resolve_loader(loader)
        parser_class = self._action._parser_class_for_loader(loader)
        builder(LazySubParsersProxy(self._action, parser_class))
        if dict.__getitem__(self, key) is _UNLOADED_SUBPARSER:
            raise RuntimeError(f"Lazy subparser loader did not register command {key!r}")
        for name in [name for name, registered in self._loaders.items() if registered == loader]:
            if dict.__getitem__(self, name) is not _UNLOADED_SUBPARSER:
                del self._loaders[name]

    def _load_all(self) -> None:
        while self._loaders:
            self._load(next(iter(self._loaders)))

    def __getitem__(self, key: str) -> Any:
        value = super().__getitem__(key)
        if value is _UNLOADED_SUBPARSER:
            self._load(key)
            value = super().__getitem__(key)
        return value

    def get(self, key: str, default: Any = None) -> Any:
        if key in self:
            return self[key]
        return default

    def values(self):
        self._load_all()
        return super().values()

    def items(self):
        self._load_all()
        return super().items()

    def copy(self) -> dict[str, Any]:
        self._load_all()
        return dict(self)

    def __eq__(self, other: object) -> bool:
        self._load_all()
        return super().__eq__(other)

    def __repr__(self) -> str:
        self._load_all()
        return super().__repr__()


class LazySubParsersAction(argparse._SubParsersAction):
    """Defer subparser tree construction until a specific command is inspected or parsed."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._name_parser_map: LazyParserMap = LazyParserMap(self)
        self.choices = self._name_parser_map

    def _resolve_loader(self, loader: Any) -> Callable[[LazySubParsersProxy], None]:
        return loader

    def _parser_class_for_loader(self, loader: Any) -> type[argparse.ArgumentParser]:
        del loader
        return self._parser_class

    def add_parser(self, name: str, *, deprecated: bool = False, _loader: Any = None, **kwargs: Any):
        if _loader is None:
            if deprecated:  # argparse accepts this from Python 3.13
                kwargs["deprecated"] = True
            return super().add_parser(name, **kwargs)
        aliases = kwargs.pop("aliases", ())
        mapping = self._name_parser_map
        if name in mapping:
            raise argparse.ArgumentError(self, f"conflicting subparser: {name}")
        for alias in aliases:
            if alias in mapping:
                raise argparse.ArgumentError(self, f"conflicting subparser alias: {alias}")
        if "help" in kwargs:
            self._choices_actions.append(self._ChoicesPseudoAction(name, aliases, kwargs.pop("help")))
        dict.__setitem__(mapping, name, _UNLOADED_SUBPARSER)
        mapping._loaders[name] = _loader
        for alias in aliases:
            dict.__setitem__(mapping, alias, _UNLOADED_SUBPARSER)
            mapping._loaders[alias] = _loader
        if deprecated:
            self._deprecated.add(name)
            self._deprecated.update(aliases)
        return None
