"""``cpersona doctor``: say how CPersona is connected on this computer, and only look.

An agent asked to set CPersona up, or to find out why it does not work, needs to know
which AI apps have an entry for it, which store each one opens and whether a service
runs. The apps' settings files say so, together with the tokens of every server the
person uses. This command reads them in the agent's place and answers with what it may
know.

What is printed
---------------
Only what is on a list: names of apps, of entries and of CPersona's settings, paths of
stores and folders, versions, and words of this module's own. Never a setting's value,
an address, a host, a header, a token, or an error's message, since a message can
quote what it is about. A remote connection is told only as remote, and whether it
carries credentials as yes or no; one to a server registered in CPersona+ also by the id
it has there, which is neither its address nor a secret. The logging of the modules used here is turned off
before they are imported, because their warnings name paths and values.

What is left as it was
----------------------
Nothing is written, started or stopped, and no lock is taken: taking a lock makes a
file, and a service that is starting while its lock is taken gives up. A running
service is asked only to prove itself, which it does not count as use, so it still
stops when it has been idle (``service.known_services(count_as_use=False)``).

Both forms of the answer, text and JSON, are made from the one object
:func:`examine` returns. Where the apps keep their settings and how an entry is
recognised is in :mod:`cpersona.ai_apps`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections.abc import Iterable
from datetime import datetime

from cpersona import ai_apps  # loads no module that logs

USAGE = """\
usage: cpersona doctor [--json]

Says how CPersona is connected on this computer. It only reads: nothing is changed,
started or stopped, and no token or address is shown. Of an entry's settings it shows
the names, and where the store is.

  --json    print the answer as one JSON object (format 1)
  --help    this text

To have a project's own settings read, run it in that project's folder.

exit codes: 0 when it found no problem, 1 when it found one (the answer is complete),
2 when it could not look."""

#: The layout of the JSON answer. Keys may be added to it, and none renamed.
FORMAT = 1

PROBLEM, NOTICE = "problem", "notice"
#: What can be found, in the order it is told in, with its level.
CODES = {
    "settings_unreadable": PROBLEM,
    "store_settings_differ": PROBLEM,
    "service_settings_differ": PROBLEM,
    "store_held": PROBLEM,
    "store_path_not_fixed": PROBLEM,
    "old_version_shares_store": PROBLEM,
    "service_record_unusable": PROBLEM,
    "service_not_answering": PROBLEM,
    "relay_address_refused": PROBLEM,
    "relay_not_ready": PROBLEM,
    "embedding_mode_unsupported": PROBLEM,
    "embedding_url_without_mode": PROBLEM,
    "embedding_not_set_up": PROBLEM,
    "no_entry": PROBLEM,
    "no_app_found": PROBLEM,
    "entry_not_understood": NOTICE,
    "memories_apart": NOTICE,
    "several_entries": NOTICE,
    "store_not_there": NOTICE,
    "embedding_off": NOTICE,
    "plugin_without_entry": NOTICE,
    "plugin_twice": NOTICE,
}

#: What keeps a relay from the server registered in CPersona+ that it leads to, by the word
#: cpersona/remotes.py has for it, and the step to take.
_NOT_READY = {
    "not_registered": (
        "no server is registered there under its id",
        "Ask the user to open CPersona+ and choose again what {app} connects to. Do not give the entry a store on this computer "
        "in its place unasked: that is another memory than the server's.",
    ),
    "list_not_private": (
        "the list of those servers, {list}, is not the user's private file and so is not used",
        "Ask the user whether the file is their own. If it is, and only its permissions were widened, propose to narrow them again "
        "(`chmod 600 {list}` on macOS and Linux). Do not do it unasked: the file names a program that is run.",
    ),
    "list_unreadable": (
        "the list of those servers, {list}, cannot be read",
        "Ask the user to open CPersona+ and to bring it and CPersona up to date. Do not write to the file.",
    ),
    "app_missing": (
        "CPersona+, which keeps the sign-in to it, is not where it was last opened",
        "Ask the user to open CPersona+ once, or to install it again if it was removed.",
    ),
}

_APP_NAMES = {app.id: app.name for app in ai_apps.APPS}
_KEY = re.compile(r"[0-9a-f]{16}")


def _join(words: Iterable[str]) -> str:
    words = list(words)
    return " and ".join([", ".join(words[:-1]), words[-1]]) if len(words) > 1 else "".join(words)


def _form(number: int, one: str, more: str) -> str:
    """The wording for one, or for ``more`` than one."""
    return one if number == 1 else more


def _count(number: int, one: str) -> str:
    return f"{number} {_form(number, one, one + 's')}"


def _utc(value: object) -> str | None:
    """A time as it was noted, or None for anything that is not one."""
    try:
        return datetime.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


class _Examination:
    """One look at this computer, from which :func:`examine` makes the answer."""

    def __init__(self, places):
        from cpersona import __version__, config, embedding_model, service, update_check

        self.service, self.places = service, places
        self.found = ai_apps.look(places)
        self.model = embedding_model.status()
        self.model_package = embedding_model.package_missing() is None
        self.entries = [entry for row in self.found.apps for entry in row.entries]
        self.ids = self._ids()
        # An entry is taken for CPersona, compared or counted only when it is on and sure.
        self.used = [entry for entry in self.entries if entry.on and entry.sure]
        self.unsure = [entry for entry in self.entries if entry.on and not entry.sure]
        self.local = [entry for entry in self.used if entry.connection == "local"]
        self.kinds = {id(e): ai_apps.store_kind(e, places) for e in self.entries if e.connection == "local"}
        self.embeddings = {id(e): ai_apps.embedding(e) for e in self.entries if e.connection == "local"}
        self.method = update_check.detect_install()["method"]
        self.managed_by = config.MANAGED_BY or None
        self.version = __version__
        # How the next steps name this command. uvx is given this version: without one it
        # runs the latest stable release, which may be from before these commands.
        ways = {"uvx": f"uvx cpersona@{__version__}", "checkout": "python -m cpersona"}
        self.run = ways.get(self.method, "cpersona")
        self.problems: list[dict] = []
        self.unlisted: dict[str, str] = {}  # keys of stores in folders not looked in
        self.stores = self._stores()
        self.not_ready = self._look_up_registered()

    # --- naming ---

    def _ids(self) -> dict[int, str]:
        """An id for each entry: its app, scope and name. A name or a folder that is not
        shown is given its number instead, as two entries may not share an id."""
        ids = {}
        for row in self.found.apps:
            for number, entry in enumerate(row.entries, 1):
                name = ai_apps.shown_name(entry.name) or f"#{number}"
                where = ""
                if entry.folder is not None:
                    where = "@" + (ai_apps.shown_path(entry.folder, self.places) or f"#{number}")
                ids[id(entry)] = f"{entry.app}:{entry.scope}:{name}{where}"
        return ids

    def names(self, entries: list) -> list[str]:
        """The app of each entry; with the entry's name where an app has two of them."""
        apps = [entry.app for entry in entries]
        told = []
        for entry in entries:
            name = _APP_NAMES[entry.app]
            if apps.count(entry.app) > 1:
                parts = [ai_apps.shown_name(entry.name) or "name not shown"]
                if entry.folder is not None:
                    parts.append(f"in {ai_apps.shown_path(entry.folder, self.places) or 'a folder not shown'}")
                name += f" ({' '.join(parts)})"
            told.append(name)
        return told

    def who(self, entries: list, one: str = "", more: str = "") -> str:
        """The entries by the apps they are in, and the verb for that many: "Codex
        starts", "Codex and Cursor start"."""
        return f"{_join(self.names(entries))} {_form(len(entries), one, more)}".rstrip()

    def entry_in(self, entries: list) -> str:
        """The entries by the apps they are in: "entry in Codex", "entries in Codex and Cursor"."""
        return f"{_form(len(entries), 'entry', 'entries')} in {self.who(entries)}"

    def releases(self, entries: list, one: str, more: str) -> str:
        """The releases the entries name, and what is said of that many."""
        versions = dict.fromkeys(entry.version for entry in entries)
        return f"CPersona {_join(versions)} {_form(len(versions), one, more)}"

    def path(self, store: dict) -> str:
        return store["path"] or f"the store with key {store['key']}"

    # --- the stores and their services ---

    def key(self, path: str) -> str | None:
        """The key of the store at ``path``; None for a path no file can have.

        The service spells a path as the folders on the way to it list it. Those this
        command does not go into are not listed: a store in one is keyed by its path as
        written, unless a service's record or another entry has the same path with
        other capitals.
        """
        try:
            spelled = self.unlisted_name(path)
            if spelled is None:
                return self.service.service_key(path)
            return self.unlisted.setdefault(self.service._folded(spelled), self.service._hash(spelled))
        except (OSError, ValueError):
            return None

    def unlisted_name(self, path: str) -> str | None:
        """``path`` in one spelling when it is in a folder this command does not go into;
        None for any other."""
        beyond = self.places.beyond(path)
        if beyond is None:
            return None
        folder, rest = beyond
        folder = folder if self.places.is_network(path) else self.service._as_listed(folder)
        return os.path.normcase(os.path.normpath(os.path.join(folder, rest)))

    def there(self, path: str) -> bool | None:
        """Whether there is a file at ``path``; None where this command does not look."""
        return os.path.isfile(path) if self.places.beyond(path) is None else None

    def key_of(self, entry) -> str | None:
        if self.kinds.get(id(entry)) != "absolute":
            return None
        return self.key(entry.env["CPERSONA_DB_PATH"])

    def elsewhere(self, entry) -> bool:
        """Whether an entry keeps its service's files in another folder than this
        command looks in, so nothing is known about its service."""
        folder = os.path.expanduser(entry.env.get("CPERSONA_SERVICE_DIR") or "")
        if not folder:
            return False
        mine = self.service.service_dir()
        if self.places.beyond(folder) is not None:
            return os.path.normpath(folder) != os.path.normpath(mine)
        return os.path.realpath(folder) != os.path.realpath(mine)

    def is_old(self, entry) -> bool:
        """Whether an entry names a release from before one service served a store: what
        it starts writes the store itself, and no service answers or refuses it."""
        return entry.version is not None and self.service._older(entry.version, self.service.SPELLING_KEYED_VERSION)

    def _look_up_registered(self) -> dict[int, str]:
        """What keeps each relay to a server registered in CPersona+ from it, by entry, as
        far as the app's list says: nothing is asked of the app or of the server. The
        server's address is noted with the entry, to tell the connections apart."""
        from cpersona import remotes

        wrong = {}
        for entry in self.entries:
            if entry.remote_id is None:
                continue
            try:
                helper, entry.url = remotes.listed(entry.remote_id)
            except remotes.RemoteError as e:
                wrong[id(entry)] = e.why
            else:
                if not remotes.is_program(helper, lambda path: self.there(path) in (True, None)):
                    wrong[id(entry)] = "app_missing"
        return wrong

    def _noted(self) -> list[dict]:
        from cpersona import known_stores

        try:
            return known_stores.known(lambda path: self.there(path) is not False)
        except Exception:  # noqa: BLE001 - a damaged list of stores is no list
            return []

    def _stores(self) -> list[dict]:
        """The stores noted, those the entries name, and those with a service or a hold."""
        stores: dict[str, dict] = {}

        def store(key: str, path: str | None) -> dict:
            row = stores.setdefault(key, {"key": key, "path": None, "raw": None, "noted": False, "last_used": None})
            if row["raw"] is None and path is not None:
                row.update(raw=path, path=ai_apps.shown_path(path, self.places))
            return row

        services = self.service.known_services(count_as_use=False)
        for row in services:
            path, version, first = row.get("store"), row.get("version"), self.service.SPELLING_KEYED_VERSION
            spelled = self.unlisted_name(path) if isinstance(path, str) and self.places.is_absolute(path) else None
            # Services up to that version had other keys.
            if spelled is not None and _KEY.fullmatch(row["key"]) and not (version and not self.service._older(first, version)):
                self.unlisted[self.service._folded(spelled)] = row["key"]
        self.keys = {id(entry): self.key_of(entry) for entry in self.entries}
        for entry in self.entries:
            if self.keys[id(entry)] is not None:
                store(self.keys[id(entry)], entry.env["CPERSONA_DB_PATH"])
        for noted in self._noted():  # its rows also hold settings, API keys among them
            key = self.key(noted["path"])
            if key is not None:
                store(key, noted["path"]).update(noted=True, last_used=_utc(noted.get("last_used")))
        records = {}
        for row in services:
            path = row.get("store")
            path = path if isinstance(path, str) and self.places.is_absolute(path) else None
            key = self.key(path) if path is not None else row["key"]
            if key is None or not _KEY.fullmatch(key) or not _KEY.fullmatch(row["key"]):
                continue
            store(key, path)
            # A service of an earlier version may have another key for the same store.
            if key not in records or row["running"]:
                records[key] = row
        return [self._described(row, records.get(row["key"])) for row in stores.values()]

    def _described(self, row: dict, record: dict | None) -> dict:
        key, service = row["key"], self.service
        users = [entry for entry in self.local if self.keys[id(entry)] == key]
        near = [entry for entry in users if not self.elsewhere(entry)]
        state = record["state"] if record is not None else "not_running"
        try:
            service._load_info(key)
            usable = True
        except service._UnusableRecord:
            state, usable = "unknown", False
        if state == "not_running" and len(near) < len(users):
            state = "unknown"
        version = ai_apps.shown_version(record.get("version")) if record is not None else None
        refused = {}
        if state == "running":
            for entry in near:
                # A client of a later version replaces the service and is not refused.
                if entry.settings_told and not self.is_old(entry) and not service._older(version, entry.version or self.version):
                    refused[self.ids[id(entry)]] = service.refused_settings(record["key"], entry.env)
        return row | {
            "there": self.there(row["raw"]) if row["raw"] is not None else None,
            "held": service.is_held(key),
            "state": state,
            "version": version,
            "usable": usable,
            "refused": {entry: names for entry, names in refused.items() if names},
            "users": users,
            "near": near,
            # What `cpersona service stop` finds the service under.
            "service_key": record["key"] if record is not None else key,
        }

    # --- what is wrong ---

    def problem(self, code: str, says: str, next_step: str, entries: Iterable = (), store: str | None = None, settings: Iterable[str] = ()) -> None:
        made, _ = self.by_maker(entries)
        if made:
            next_step += f" The {self.entry_in(made)} " + _form(
                len(made),
                "was made by CPersona+: leave it as it is here, it is changed in that app only.",
                "were made by CPersona+: leave them as they are here, they are changed in that app only.",
            )
        self.problems.append(
            {
                "code": code,
                "level": CODES[code],
                "says": says,
                "next": next_step,
                "entries": [self.ids[id(entry)] for entry in entries],
                "store": store,
                "settings": ai_apps.shown_settings(settings),
            }
        )

    def by_maker(self, entries: Iterable) -> tuple[list, list]:
        """The entries CPersona+ made, and the others."""
        entries = list(entries)
        made = [entry for entry in entries if entry.started_by == "cpersona_plus"]
        return made, [entry for entry in entries if entry not in made]

    def differ(self, names: Iterable[str]) -> str:
        """``names`` with their verb; a name that is not shown is still counted."""
        names = list(names)
        shown = ai_apps.shown_settings(names)
        hidden = len(names) - len(shown)
        if hidden:
            shown.append(f"{_count(hidden, 'setting')} whose {_form(hidden, 'name is', 'names are')} not shown")
        return f"{_join(shown)} {_form(len(names), 'differs', 'differ')}"

    def find(self) -> list[dict]:
        for row in self.found.apps:
            if row.settings == ai_apps.UNREADABLE:
                name = row.app.name
                self.problem(
                    "settings_unreadable",
                    f"The settings file of {name} is there but could not be read, so whether CPersona is connected in {name} is not known.",
                    "Run this again in a moment: the app may have been writing the file. If it stays, ask the user to open the app "
                    "and see whether it reports an error in its settings. Do not write to the file, and do not open it in the "
                    "conversation: it can hold tokens.",
                )
        for store in self.stores:
            self._store_problems(store)
        for entry in self.used:
            self._entry_problems(entry)
        self._embedding_problems()
        self._connection_problems()
        for row in self.found.apps:
            self._app_problems(row)
        order = list(CODES)  # the problems first, then the notices
        return sorted(self.problems, key=lambda p: order.index(p["code"]))

    def _store_problems(self, store: dict) -> None:
        service, key, path, users = self.service, store["key"], self.path(store), store["users"]
        stop = f"`{self.run} service stop {store['service_key']}`"
        told = [entry for entry in users if entry.settings_told and not self.is_old(entry)]
        settings = [service.settings_beside_store(entry.env) for entry in told]
        differing = sorted({name for other in settings[1:] for name in service.differing_settings(settings[0], other)})
        refused = [entry for entry in users if self.ids[id(entry)] in store["refused"]]
        if differing:
            now = f" The one running now refuses {self.who(refused)}." if refused else ""
            all_of, the, them_all = ("both", "both", "both") if len(told) == 2 else ("them all", "the", "all of them")
            made, others = self.by_maker(told)
            ask = f"Ask the user which value is meant, then give {the} entries the same one, or leave it out of {them_all}"
            if made and others:
                those = f"{_form(len(made), 'the one', 'those')} in {self.who(made)}"
                ask = (
                    f"Propose to change the {self.entry_in(others)} to match {those}: a setting that is not among the names of {those} "
                    "is left out"
                )
            self.problem(
                "store_settings_differ",
                f"{self.who(told)} open the same store with different settings: {self.differ(differing)}. One CPersona "
                f"service answers {all_of}, and it refuses the app whose settings are not its own.{now}",
                f"{ask}. When it is changed, restart the apps and run {stop} once. "
                "The values are not shown here.",
                told,
                key,
                differing,
            )
        elif refused:
            names = sorted({name for names in store["refused"].values() for name in names})
            number = len(refused)
            self.problem(
                "service_settings_differ",
                f"The CPersona service running for {path} was started with other settings than {self.who(refused, 'gives', 'give')} "
                f"now: {self.differ(names)}. As {_form(number, 'its entry is', 'their entries are')} written, it refuses "
                f"{_form(number, 'it', 'them')}.",
                f"If {_form(number, 'the entry holds', 'the entries hold')} what the user wants, restart the "
                f"{_form(number, 'app', 'apps')} and run {stop} once: the next use starts it with the settings written there. If it "
                "comes back, something else opens this store with other settings, such as an app this command does not know.",
                refused,
                key,
                names,
            )
        # A release that does not know the hold opens the store all the same.
        unaware = [entry for entry in users if ai_apps.is_up_to(entry, service.LAST_WITHOUT_HOLD)]
        stopped = [entry for entry in store["near"] if entry not in unaware]
        if store["held"] and (stopped or unaware):
            says = f"CPersona is stopped for {path}: the user stopped it, and it stays stopped until they start it."
            next_step = "Tell the user."
            if stopped:
                says += f" {self.who(stopped, 'gets', 'get')} an error instead of {_form(len(stopped), 'its', 'their')} memory"
                unnamed = [entry for entry in stopped if entry.version is None]
                if unnamed:
                    says += (
                        f", unless the release {self.who(unnamed, 'starts, which the entry does', 'start, which the entries do')} "
                        f"not name, is {service.LAST_WITHOUT_HOLD} or earlier: such a one opens the store and writes it all the same"
                    )
                says += "."
            if unaware:
                does = self.releases(
                    unaware,
                    "does not know that a store is kept stopped, and opens and writes it all the same",
                    "do not know that a store is kept stopped, and open and write it all the same",
                )
                says += f" This does not stop {self.who(unaware)}: {does}."
                next_step += f" If the store was stopped to copy or repair its file, have them close {self.who(unaware)} first."
            next_step += f" Only if they ask for it, run `{self.run} service start {key}`"
            next_step += f", then reconnect CPersona in the {_form(len(stopped), 'app', 'apps')}." if stopped else "."
            self.problem("store_held", says, next_step, [e for e in users if e in stopped or e in unaware], key)
        old = [entry for entry in users if self.is_old(entry)]
        later = [entry for entry in users if entry not in old]
        named = [entry for entry in later if entry.version is not None]
        for entry in old if later or store["state"] == "running" else ():
            app = _APP_NAMES[entry.app]
            says = f"The entry in {app} starts CPersona {entry.version}, from before one service served a store."
            if named or store["state"] == "running":
                beside = "the CPersona service that runs for it"
                if named:
                    beside = f"the newer CPersona that {self.who(named, 'uses', 'use')}"
                says += f" It writes {path} beside {beside}, or is refused by it."
                next_step = f"Propose to the user to update the entry in {app} to {'the version the others use' if named else 'the version of that service'}, then restart {app}."
            else:
                says += (
                    f" {self.who(later, 'opens', 'open')} {path} too, and the release started there is not "
                    "named: if it is a later one, both write the store at once."
                )
                next_step = (
                    f"Find out which release {self.who(later, 'starts', 'start')} (the check_update tool says "
                    "it there, as `running`), then propose to the user to name one release in every entry of the store and to "
                    "restart the apps."
                )
            self.problem("old_version_shares_store", says, next_step, [entry, *later], key)
        if not store["usable"] and store["near"]:
            self.problem(
                "service_record_unusable",
                f"The record of the CPersona service for {path} cannot be trusted, so the apps do not use it, and whether the "
                "service runs is not known.",
                "Show the user the section on files in the local service guide (docs/local-service.md), and let them decide. Do not "
                "delete the record or change its permissions without asking.",
                store["near"],
                key,
            )
        if store["state"] == "not_answering":
            self.problem(
                "service_not_answering",
                f"The CPersona service recorded for {path} did not answer in time. It may be busy.",
                f"Run this again in a minute. If it stays, ask the user before running {stop}; the next use starts it again.",
                users,
                key,
            )
        if users and store["there"] is False:
            self.problem(
                "store_not_there",
                f"{store['path'] or f'The store with key {key}'}, which {self.who(users, 'names', 'name')}, is not there yet. CPersona makes a new, "
                "empty store at the first use.",
                "After a new installation this is expected. Otherwise ask the user whether the path is right, and compare it with "
                "the stores listed above.",
                users,
                key,
            )

    def _entry_problems(self, entry) -> None:
        app = _APP_NAMES[entry.app]
        kind = self.kinds.get(id(entry))
        if kind in ("tilde", "relative", "not_set"):
            how = {
                "tilde": "names its store with ~, which CPersona does not expand",
                "relative": "names its store by a path that is not absolute",
                "not_set": "does not name its store",
            }[kind]
            unless = ", unless the app gets CPERSONA_DB_PATH from its environment" if kind == "not_set" else ""
            self.problem(
                "store_path_not_fixed",
                f"The entry in {app} {how}. It opens a different, probably empty, store that depends on the folder the app "
                f"starts in{unless}.",
                f"Ask the user which store {app} should open, and write its whole path in CPERSONA_DB_PATH. Do not delete any "
                "store that was made meanwhile: it can hold memories.",
                [entry],
                settings=["CPERSONA_DB_PATH"],
            )
        if entry.connection == "relay":
            self._relay_problem(entry, app)
        embedding = self.embeddings.get(id(entry))
        if embedding == "unsupported_mode":
            self.problem(
                "embedding_mode_unsupported",
                f"The entry in {app} gives an embedding mode that CPersona does not have, so CPersona does not start there.",
                "Set the mode to http, api or none, or remove it together with the address so that CPersona runs its own "
                f"embedding service, which a release after {ai_apps.LAST_WITHOUT_OWN_EMBEDDING} has. Ask the user which.",
                [entry],
                self.keys[id(entry)],
                ["CPERSONA_EMBEDDING_MODE" if entry.env.get("CPERSONA_EMBEDDING_MODE") else "EMBEDDING_MODE"],
            )
        if embedding == "url_without_mode":
            self.problem(
                "embedding_url_without_mode",
                f"The entry in {app} names an embedding server but no embedding mode, so the server is not used and search is "
                "by words only.",
                "Set CPERSONA_EMBEDDING_MODE to http (api for an OpenAI-compatible server), or remove the address and a CPersona "
                f"after {ai_apps.LAST_WITHOUT_OWN_EMBEDDING} can run a server itself. Every entry of the same store has to get the same change.",
                [entry],
                self.keys[id(entry)],
                ["CPERSONA_EMBEDDING_MODE"],
            )

    def _relay_problem(self, entry, app: str) -> None:
        from cpersona import proxy_stdio, remotes

        if entry.remote_id is not None:
            relays = f"The entry in {app} relays to a remote server registered in CPersona+, but"
            match self.not_ready.get(id(entry)):
                case None:
                    pass
                case "address_refused":
                    self.problem(
                        "relay_address_refused",
                        f"{relays} the address registered there is not an https address alone, so it sends nothing.",
                        "Ask the user to open CPersona+ and to register the server again with its https address.",
                        [entry],
                    )
                case why:
                    known = ai_apps.shown_path(os.path.expanduser(remotes.REMOTES_PATH), self.places) or "a file whose path is not shown"
                    what, step = (text.format(app=app, list=known) for text in _NOT_READY[why])
                    self.problem("relay_not_ready", f"{relays} {what}. It answers each request with an error.", step, [entry])
            return
        name = "CPERSONA_REMOTE_URL"
        url = entry.env.get(name, "").strip()  # as the relay reads it
        from_elsewhere = not url and (entry.more_settings or name in entry.names and name not in entry.env)
        if from_elsewhere or "${" in url or proxy_stdio._refused_remote_url(url) is None:
            return
        unless = "" if url else f", unless the app gets {name} from its environment"
        self.problem(
            "relay_address_refused",
            f"The entry in {app} relays to a remote CPersona but gives no https address the relay can use, so it sends nothing{unless}.",
            f"Ask the user for the server's https address and have them put it in the entry's {name} themselves. For a server on "
            "this same computer, use the cpersona command in place of the relay.",
            [entry],
            settings=[name],
        )

    def _embedding_problems(self) -> None:
        own = [entry for entry in self.local if self.embeddings[id(entry)] == "own_service"]
        lacking = [entry for entry in own if entry.brings_model_package is False]
        state = self.model["state"]
        affected = own if state != "ready" else lacking
        if affected:
            why = [f"the model is {state}"] if state != "ready" else []
            last = ai_apps.LAST_WITHOUT_OWN_EMBEDDING
            unnamed = [entry for entry in affected if entry.version is None and entry.started_by != "cpersona_plus"]
            older, steps = "", []
            if unnamed:
                older = f" The release {self.who(unnamed, 'starts', 'start')} is not named: up to {last} it has no such service."
                steps.append(
                    f"Make sure first that {self.who(unnamed, 'starts', 'start')} a release after {last}: the "
                    "check_update tool says it there, as `running`. If not, propose to name a later one in every entry of the store."
                )
            if state != "ready":
                steps.append(f"Ask the user to agree to the download (about 0.6 GB), then run `{self.run} embedding install --yes`.")
            if lacking:
                why.append(f"the {self.entry_in(lacking)} {_form(len(lacking), 'does', 'do')} not bring the cembedding package")
                keys = {self.keys[id(entry)] for entry in lacking}
                stops = [f"`{self.run} service stop {store['service_key']}`" for store in self.stores if store["key"] in keys]
                steps.append(
                    'Have every uvx entry of the store run `uvx --from "cpersona[embedding]" cpersona`, with a release '
                    'that the entry names written inside the quotes, as in `"cpersona[embedding]==2.7.0"`'
                    + (f". Restart the apps and run {_join(stops)} once." if stops else ". Restart the apps.")
                )
            self.problem(
                "embedding_not_set_up",
                f"{self.who(affected, 'leaves', 'leave')} search by meaning to CPersona's own embedding service, "
                f"which is not ready: {_join(why)}. Search is by words only.{older}",
                " ".join(steps),
                affected,
            )
        without = [entry for entry in self.local if self.embeddings[id(entry)] == "no_own_service"]
        if without:
            has_none = self.releases(without, "has no embedding service of its own", "have no embedding service of their own")
            uses = self.releases(without, "does not use it", "do not use it")
            self.problem(
                "embedding_not_set_up",
                f"{self.who(without, 'names', 'name')} no embedding server, and {has_none}. Search is by words only.",
                f"Ask the user which they want: a release after {ai_apps.LAST_WITHOUT_OWN_EMBEDDING}, whose CPersona runs a server "
                "itself, or an embedding server of their own, named with CPERSONA_EMBEDDING_MODE and its address. Every entry of the "
                f"same store has to get the same change. Do not fetch the embedding model before that: {uses}.",
                without,
            )
        off = [entry for entry in self.local if self.embeddings[id(entry)] == "off"]
        if off:
            self.problem(
                "embedding_off",
                f"{self.who(off, 'has', 'have')} search by meaning turned off. CPersona then finds a memory "
                "only by the words it has in common with the question.",
                "This is a supported choice. Tell the user what it costs and offer to turn it on; change nothing if they meant it.",
                off,
            )

    def _connection_problems(self) -> None:
        apps = self.found.apps
        if not apps:
            self.problem(
                "no_app_found",
                "None of the AI apps this command knows was found on this computer.",
                "Ask the user which AI app they use. Any app that takes MCP servers can use CPersona; the getting started guide "
                "has the entry.",
            )
        elif not self.used and not self.unsure and all(row.settings != ai_apps.UNREADABLE for row in apps):
            off = [entry for entry in self.entries if entry.sure and not entry.on]
            turned_off = f" {self.who(off, 'has an entry that is', 'have entries that are')} turned off." if off else ""
            self.problem(
                "no_entry",
                f"No AI app found here has CPersona connected in its settings. Found: {_join(row.app.name for row in apps)}.{turned_off}",
                "Ask the user first whether they use CPersona as a connector of their account or on another computer: this command "
                "cannot see that. "
                + (f"Ask too whether {_form(len(off), 'the entry that is', 'the entries that are')} turned off should be turned on again. " if off else "")
                + "If not, go on with the installation and ask which apps to connect. If stores are listed above, ask whether one "
                "of them is the memory to use, and do not start a new one unasked.",
            )
        stores = {self.keys[id(entry)] for entry in self.local} - {None}
        passing = [entry for entry in self.local if self.kinds[id(entry)] == "memory"]  # each has one of its own
        links = [entry for entry in self.used if entry.connection in ("remote", "relay")]
        # An address that is not known is not told apart from the others.
        addresses = len({ai_apps.address(entry) for entry in links} - {None}) or (1 if links else 0)
        if len(stores) + len(passing) + addresses > 1:
            parts = [_count(len(stores), "store") + " on this computer"] if stores else []
            if passing:
                parts.append(_count(len(passing), "store") + " kept in memory only")
            if links:
                parts.append(_form(addresses, "1 connection to a remote server", f"connections to {addresses} remote addresses"))
            seen = "" if stores or passing else " Two addresses can still lead to one server, which this command cannot see."
            self.problem(
                "memories_apart",
                f"The AI apps do not share one memory: {_join(parts)} are in use. What is saved through one is not found "
                f"through another.{seen}",
                "Ask the user whether that is meant. If not, agree on one of them before changing an entry, and move the memories "
                "of the others into it first.",
                [entry for entry in self.used if entry in links or entry in passing or self.keys[id(entry)] is not None],
            )

    def _app_problems(self, row) -> None:
        app, used = row.app.name, [entry for entry in row.entries if entry in self.used]
        for entry in row.entries:
            if entry.on and not entry.sure:
                self.problem(
                    "entry_not_understood",
                    f"{app} has an entry that may be CPersona, but it is started in a way this command does not know, so its "
                    "version and its store are not known. It may not be CPersona.",
                    f"Ask the user what it is. Do not change or replace it, and do not add another CPersona to {app} until it is known."
                    + ("" if self.used else " Nothing else here is surely CPersona, so ask before anything is installed: it may hold the user's memories."),
                    [entry],
                )
        # Those that hold where this command was run. An entry of the same name in a
        # narrower scope takes the place of the wider one.
        cwd = self.places.cwd
        here = [e for e in used if e.folder is None or (cwd is not None and os.path.normpath(e.folder) == os.path.normpath(cwd))]
        by_name = {entry.name: entry for entry in here}
        if len(by_name) > 1:
            several = list(by_name.values())
            shown = _join(ai_apps.shown_name(entry.name) or "(name not shown)" for entry in several)
            self.problem(
                "several_entries",
                f"{app} starts CPersona {len(several)} times: {shown}. The agent sees the same tools more than once and can save to "
                "the wrong one.",
                "Ask the user which entry to keep, and propose to remove the others with the app's own command.",
                several,
            )
        plugin = row.plugin or {"state": "absent", "from": []}
        if plugin["state"] == "on" and not used and not any(entry in self.unsure for entry in row.entries) and row.settings != ai_apps.UNREADABLE:
            self.problem(
                "plugin_without_entry",
                f"CPersona's plugin is on in {app}, but no CPersona entry was found there. Its reminders ask the agent to use tools "
                "it may not have.",
                f"Ask the user whether CPersona reaches {app} another way, such as a connector or a remote server under another "
                "name. If not, propose to connect it.",
            )
        if plugin["state"] == "on" and len(plugin["from"]) > 1:
            self.problem(
                "plugin_twice",
                f"CPersona's plugin is on {'twice' if len(plugin['from']) == 2 else 'more than twice'} in {app}, so the agent gets "
                "every reminder that many times.",
                "Ask the user which one to keep. If one came with CPersona+, let that app decide.",
            )

    # --- the answer ---

    def told_entry(self, entry) -> dict:
        local = entry.connection == "local"
        store = None
        if local:
            path = entry.env["CPERSONA_DB_PATH"] if self.kinds[id(entry)] == "absolute" else None
            store = {"kind": self.kinds[id(entry)], "path": ai_apps.shown_path(path, self.places), "key": self.keys[id(entry)]}
        return {
            "id": self.ids[id(entry)],
            "name": ai_apps.shown_name(entry.name),
            "settings_file": ai_apps.shown_path(entry.file, self.places),
            "scope": entry.scope,
            "folder": ai_apps.shown_path(entry.folder, self.places),
            "on": entry.on,
            "recognised_by": entry.recognised_by,
            "sure": entry.sure,
            "connection": entry.connection,
            "started_by": entry.started_by,
            "version": entry.version,
            "store": store,
            "settings": ai_apps.shown_settings(entry.names),
            "settings_told": entry.settings_told,
            "embedding": self.embeddings[id(entry)] if local else None,
            "carries_credentials": entry.carries_credentials,
            "remote_id": entry.remote_id,
        }

    def cannot_see(self) -> list[dict]:
        others = sum(row.other_remote_servers for row in self.found.apps)
        named = (
            f" Also, {_count(others, 'server')} reached by address {_form(others, 'has another name', 'have other names')}, "
            f"and {_form(others, 'it', 'any of them')} could be a CPersona."
            if others
            else ""
        )
        looked, skipped = self.found.folders_looked_in, self.found.folders_skipped
        unseen = sum(store["raw"] is not None and store["there"] is None for store in self.stores)
        which = "for which the system could have asked for permission or gone to another computer"
        kept = f" Nor did it look at the files of {_count(unseen, 'store')} {which}." if unseen else ""
        passed = f", and skipped {skipped} {which}" if skipped else ""
        known = _join(_APP_NAMES.values())
        return [
            {"code": code, "says": says}
            for code, says in (
                (
                    "connectors",
                    "Connectors added in an account, such as those of claude.ai: they are kept there and not on this computer.",
                ),
                (
                    "other_computers",
                    "What is behind a remote connection, ssh, a container or a virtual machine: its version, its store and "
                    f"whether it answers.{named}",
                ),
                (
                    "other_folders",
                    f"Settings of project folders it did not look in: it looked in {looked}{passed}.{kept} Run it in a project's folder "
                    "to have that one read.",
                ),
                ("other_apps", f"AI apps it does not know. It knows {known}."),
                (
                    "inherited_settings",
                    "Settings an app gets from the environment it was started in, and not from its settings file.",
                ),
                (
                    "working_now",
                    "Whether an app is connected at this moment or has the server turned off in its own window, and whether search "
                    "by meaning works: ask in that app, with the check_health tool.",
                ),
            )
        ]

    def answer(self) -> dict:
        problems = self.find()
        return {
            "format": FORMAT,
            "cpersona": {"version": self.version, "started_by": self.method, "managed_by": self.managed_by},
            "apps": [
                {
                    "id": row.app.id,
                    "name": row.app.name,
                    "settings": row.settings,
                    "settings_file": ai_apps.shown_path(row.file, self.places),
                    "entries": [self.told_entry(entry) for entry in row.entries],
                    "other_remote_servers": row.other_remote_servers,
                    "also_starts": row.also_starts,
                    "plugin": row.plugin,
                }
                for row in self.found.apps
            ],
            "apps_not_found": [app.id for app in self.found.not_found],
            "stores": [
                {
                    "key": store["key"],
                    "path": store["path"],
                    "there": store["there"],
                    "noted": store["noted"],
                    "last_used": store["last_used"],
                    "held": store["held"],
                    "service": {"state": store["state"], "version": store["version"], "refuses": list(store["refused"])},
                    "used_by": [self.ids[id(entry)] for entry in store["users"]],
                }
                for store in self.stores
            ],
            "embedding": {
                "model": self.model["model"],
                "state": self.model["state"],
                "dir": ai_apps.shown_path(self.model["dir"], self.places),
                "package_beside_this_command": self.model_package,
            },
            "folders": {"looked_in": self.found.folders_looked_in, "skipped": self.found.folders_skipped},
            "problems": problems,
            "cannot_see": self.cannot_see(),
        }


def examine(places) -> dict:
    """How CPersona is connected on the computer ``places`` describes."""
    return _Examination(places).answer()


# --- the text ----------------------------------------------------------------------

_STARTED = {
    "uvx": "uvx",
    "uv": "uv",
    "pipx": "pipx",
    "command": "the cpersona command",
    "python": "python -m",
    "checkout": "a checkout",
    "cpersona_plus": "CPersona+",
}
_STORE_KINDS = {
    "tilde": "not known (the path starts with ~)",
    "relative": "not known (the path is not absolute)",
    "not_set": "not known (no path is given)",
    "variable": "not known (the path comes from the app or its environment)",
    "memory": "in memory, for this app alone",
    "uri": "named by a file: address",
    "network": "on another computer",
    "absolute": "a path that is not shown",
}
_STATES = {"running": "running", "not_running": "not running", "not_answering": "did not answer in time", "unknown": "not known"}
_METHODS = {"pip": "an installed package", "managed": "the program that manages it", "unknown": "a way that is not known"}


def _entry_lines(entry: dict) -> list[str]:
    head = f"    {entry['name'] or '(name not shown)'}"
    if entry["scope"] != "user":
        head += f" ({entry['scope']}, in {entry['folder'] or 'a folder not shown'})"
    if not entry["on"]:
        head += ", turned off"
    lines = []
    if not entry["sure"]:
        lines.append(f"{head}: started in a way this command does not know; may not be CPersona")
    elif entry["connection"] == "local":
        version = f"version {entry['version']}" if entry["version"] else "version not named"
        lines.append(f"{head}: on this computer, started by {_STARTED[entry['started_by']]}, {version}")
        lines.append(f"      store: {entry['store']['path'] or _STORE_KINDS[entry['store']['kind']]}")
    else:
        kind = "relay to a remote server" if entry["connection"] == "relay" else "remote server"
        if entry["remote_id"]:
            kind += f" registered in CPersona+ as {entry['remote_id']}"
        lines.append(f"{head}: {kind}, carries credentials: {'yes' if entry['carries_credentials'] else 'no'}")
        if entry["remote_id"]:
            lines.append("      store: the server's own, not one of this computer")
    if entry["started_by"] == "cpersona_plus":
        lines.append("      made by CPersona+: leave it as it is; change it in that app")
    if entry["settings"]:
        lines.append(f"      settings: {', '.join(entry['settings'])}")
    return lines


def as_text(answer: dict) -> str:
    """The answer for a person to read."""
    mine = answer["cpersona"]
    started = mine["managed_by"] or _METHODS.get(mine["started_by"], _STARTED.get(mine["started_by"], mine["started_by"]))
    lines = [
        f"CPersona {mine['version']}, started by {started}. This is the version of this command; the apps may start another.",
        "",
        "AI apps",
    ]

    def used_by(ids: list[str]) -> str:
        return ", ".join(dict.fromkeys(_APP_NAMES[entry.split(":", 1)[0]] for entry in ids))

    for app in answer["apps"]:
        where = app["settings_file"] or "a file whose path is not shown"
        lines.append(f"  {app['name']} ({where}{', not there' if app['settings'] == 'none' else ''})")
        if app["settings"] == "unreadable":
            lines.append("    its settings could not be read")
        elif not app["entries"]:
            lines.append("    no CPersona entry")
        for entry in app["entries"]:
            lines += _entry_lines(entry)
        if app["plugin"] is not None:
            state = {"on": "on", "off": "off", "absent": "not there", "unknown": "not known"}[app["plugin"]["state"]]
            lines.append(f"    plugin: {state}")
        if app["also_starts"]:
            lines.append(f"    also starts the servers in the settings of: {', '.join(_APP_NAMES[other] for other in app['also_starts'])}")
        others = app["other_remote_servers"]
        if others:
            here = f"{_count(others, 'other server')} here {_form(others, 'is', 'are')} reached by address under another name"
            lines.append(f"    {here}; {_form(others, 'it', 'any of them')} could be a CPersona.")
    if answer["apps_not_found"]:
        lines.append(f"  Not found: {', '.join(_APP_NAMES[app] for app in answer['apps_not_found'])}")
    lines += ["", "Stores"]
    there = {True: "", False: ", not there", None: ", not looked for: the system could have asked for permission"}
    for store in answer["stores"]:
        service, where = store["service"], store["path"]
        # Without a path, "there" is None also when the path is not known.
        seen = "" if where is None and store["there"] is None else there[store["there"]]
        lines.append(f"  {where or 'a store whose path is not known or not shown'} (key {store['key']}){seen}")
        told = _STATES[service["state"]] + (f", version {service['version']}" if service["version"] else "")
        told += "; kept stopped by the user" if store["held"] else ""
        told += f"; refuses {used_by(service['refuses'])}" if service["refuses"] else ""
        lines.append(f"    service: {told}")
        users = used_by(store["used_by"]) or "no entry found here"
        lines.append(f"    used by: {users}" + (f"; last noted {store['last_used']}" if store["last_used"] else ""))
    if not answer["stores"]:
        lines.append("  none known")
    model = answer["embedding"]
    entries = [entry for app in answer["apps"] for entry in app["entries"]]
    needed = any(entry["embedding"] == "own_service" for entry in entries if entry["on"] and entry["sure"])
    lines += [
        "",
        "Embedding model for CPersona's own embedding service",
        f"  {model['model']}: {model['state']} ({model['dir'] or 'path not shown'})." + ("" if needed else " No entry here needs it."),
    ]
    for level, title in ((PROBLEM, "Problems"), (NOTICE, "Notices")):
        rows = [row for row in answer["problems"] if row["level"] == level]
        if rows or level == PROBLEM:
            lines += ["", f"{title} ({len(rows)})"]
        for row in rows:
            lines += [f"  [{row['code']}] {row['says']}", f"    Next: {row['next']}"]
    lines += ["", "What this cannot see"]
    lines += [f"  - {row['says']}" for row in answer["cannot_see"]]
    lines += ["", "Nothing was changed, started or stopped. No token or address is shown, and no setting's value but the path of a store."]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    """``cpersona doctor``: 0 when no problem was found, 1 when one was, 2 when it
    could not look."""
    if any(word in ("--help", "-h") for word in argv):
        print(USAGE)
        return 0
    if any(word != "--json" for word in argv):
        # Not repeated: it is whatever was typed or pasted.
        print("cpersona doctor: unknown argument; it takes --json or --help", file=sys.stderr)
        return 2
    before = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        from cpersona import tool_cli

        places = ai_apps.Places.here()
        if not os.path.isabs(places.home) or not os.path.isdir(places.home):
            print("cpersona doctor: there is no home folder to look in", file=sys.stderr)
            return 2
        answer = examine(places)
        text = json.dumps(answer, indent=2, ensure_ascii=False) if "--json" in argv else as_text(answer)
        tool_cli._write(text, sys.stdout)
        return 1 if any(row["level"] == PROBLEM for row in answer["problems"]) else 0
    except Exception as e:  # noqa: BLE001 - its message may quote a value, so only its type is told
        print(f"cpersona doctor: could not look ({type(e).__name__})", file=sys.stderr)
        return 2
    finally:
        logging.disable(before)
