"""The embedding model, fetched only once the user agrees: ``cpersona embedding``.

A local embedding service (CEmbedding run with ``EMBEDDING_TRANSPORT=resident``)
that one user's clients share runs bge-m3 as int8 ONNX. It never downloads a
model itself, and nor does any CPersona process on its own: fetching about
0.6 GB from the internet is for the user to agree to. This module is that
agreement and the fetch.

- ``cpersona embedding install`` says what it will fetch, from where and how
  much, asks, and fetches it. ``--yes`` agrees without asking; ``--from DIR``
  takes the files from a directory instead of the network.
- ``cpersona embedding status`` says whether the model is there.
- ``cpersona embedding remove`` deletes it, and with it the agreement.
- ``cpersona embedding hold`` stops the service that runs it and keeps it stopped, and
  ``cpersona embedding start`` lifts that and starts it (cpersona/embedding_service.py,
  which these two only call). Neither fetches a model.

Once it is agreed to and in place, and the ``cembedding`` package is installed beside
cpersona, CPersona finds or starts that service by itself (cpersona/embedding_service.py).

The files are pinned: a repository commit and each file's size and SHA-256,
written here. A fetch that stops part way is continued from where it stopped
(an HTTP range request), and a file is put in place only once its digest
matches. They live where CEmbedding's local service keeps its files, beside
a record of the agreement that also lists what was agreed to (``consent.json``):
a model directory with no record has not been agreed to, and one whose record
names another revision is out of date, whatever files it holds.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import importlib.util
import json
import os
import shutil
import sys
from dataclasses import dataclass

from cpersona import __version__
from cpersona._vendored_mcp_common import fileperms, resident

#: Where CEmbedding's local service keeps its files, for the user, whatever client.
DEFAULT_DIR = "~/.cembedding"
MODEL = "bge-m3-int8"
SOURCE = "https://huggingface.co"
REPOSITORY = "Xenova/bge-m3"
REVISION = "4de13258303883538bd53b696b452bf8099f0858"
LICENSE = "MIT"
RECORD = "consent.json"
#: The record's layout; a reader refuses a record of another.
RECORD_FORMAT = 1


@dataclass(frozen=True)
class ModelFile:
    name: str  # in the model directory, where the service's ONNX provider reads it
    path: str  # in the repository
    size: int
    sha256: str


FILES = (
    ModelFile(
        "model.onnx",
        "onnx/model_int8.onnx",
        568_456_694,
        "a206e10e995aa2a833924bcd725ba5dd6c3425cd34bac3cf2b5677cd2a1c51d6",
    ),
    ModelFile(
        "tokenizer.json",
        "tokenizer.json",
        17_082_821,
        "6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790",
    ),
    ModelFile(
        "sentencepiece.bpe.model",
        "sentencepiece.bpe.model",
        5_069_051,
        "cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865",
    ),
)


class InstallError(Exception):
    """A fetch or a copy that did not end with the model in place."""


def model_dir() -> str:
    return os.path.join(os.path.expanduser(DEFAULT_DIR), "models", MODEL)


def record_path() -> str:
    return os.path.join(model_dir(), RECORD)


def url(f: ModelFile) -> str:
    return f"{SOURCE}/{REPOSITORY}/resolve/{REVISION}/{f.path}"


def total_size() -> int:
    return sum(f.size for f in FILES)


def _mib(n: int) -> str:
    return f"{n / (1 << 20):.0f} MiB"


def _digest(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _complete(path: str, f: ModelFile) -> bool:
    """Whether ``path`` holds ``f``: its size, then its digest."""
    try:
        if os.path.getsize(path) != f.size:
            return False
    except OSError:
        return False
    return _digest(path) == f.sha256


def _read_record() -> dict | None:
    try:
        with open(record_path(), encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _agreement() -> dict:
    """What a record must hold to be an agreement to the files this version fetches."""
    return {
        "format": RECORD_FORMAT,
        "model": MODEL,
        "revision": REVISION,
        "files": {f.name: {"size": f.size, "sha256": f.sha256} for f in FILES},
    }


def _agreed_to_these(record: dict) -> bool:
    wanted = _agreement()
    return {key: record.get(key) for key in wanted} == wanted


def status(verify: bool = False) -> dict:
    """The model's state, as ``state`` and what led to it.

    ``absent``: not agreed to (no record), whatever files there are.
    ``outdated``: agreed to other files than this version fetches.
    ``incomplete``: agreed to, but a file is missing or of another size.
    ``damaged``: with ``verify``, a file of the right size whose digest differs.
    ``ready``: agreed to and in place (digests read only with ``verify``).
    """
    found = {"state": "absent", "model": MODEL, "dir": model_dir()}
    record = _read_record()
    if record is None:
        return found
    if not _agreed_to_these(record):
        return {**found, "state": "outdated", "revision": record.get("revision")}
    missing = []
    for f in FILES:
        try:
            if os.path.getsize(os.path.join(model_dir(), f.name)) != f.size:
                missing.append(f.name)
        except OSError:
            missing.append(f.name)
    if missing:
        return {**found, "state": "incomplete", "missing": missing}
    if verify:
        damaged = [f.name for f in FILES if _digest(os.path.join(model_dir(), f.name)) != f.sha256]
        if damaged:
            return {**found, "state": "damaged", "damaged": damaged}
    return {**found, "state": "ready"}


#: What a user does about :func:`package_missing`. An environment uvx made is not one to
#: install into, so there it is the client's entry that changes. The last part is for the
#: service that answers the clients of a store: a new entry is not seen by one that runs.
_ADD_PACKAGE = (
    "With uvx: put `--from \"cpersona[embedding]\"` before `cpersona` in the entry of each client, restart the "
    "clients, then run `uvx cpersona service stop` once (a CPersona service that is running keeps the environment it "
    "was started from). Otherwise: run `pip install -U \"cpersona[embedding]\"` where cpersona is installed"
)


def _add_package() -> str:
    # Imported here: a process that only relays reads none of the server's settings.
    from cpersona import config

    if config.MANAGED_BY:
        return (
            f"This install is managed by {config.MANAGED_BY}: the package has to come with it, because one "
            "added by hand would change the environment that program keeps"
        )
    return _ADD_PACKAGE


def package_missing() -> str | None:
    """Why this environment cannot run the model as a local service, or None.

    ``cembedding`` runs it, installed in the environment CPersona runs in, in a
    version that has the service. Asked without importing the service.
    """
    if importlib.util.find_spec("cembedding") is None:
        return f"the cembedding package is not installed beside cpersona. {_add_package()}"
    if importlib.util.find_spec("cembedding.service") is None:
        return f"the installed cembedding package has no local service, which a newer version has. {_add_package()}"
    return None


def _fetch(client, f: ModelFile, part: str, say) -> None:
    """Fetch ``f`` into ``part``, continuing what an earlier fetch left there."""
    import httpx

    try:
        have = os.path.getsize(part)
    except OSError:
        have = 0
    if have >= f.size:  # not a part of this file: as long and wrong, or longer
        os.remove(part)
        have = 0
    headers = {"Range": f"bytes={have}-"} if have else {}
    if have:
        say(f"  continuing {f.name} from {_mib(have)}")
    try:
        with client.stream("GET", url(f), headers=headers) as response:
            # 200 is the whole file, from a host that may have ignored the range;
            # 206 is the rest of it, and only when the rest was asked for.
            mode = {200: "wb", 206: "ab" if have else None}.get(response.status_code)
            if mode is None:
                raise InstallError(
                    f"{response.url.host} answered HTTP {response.status_code} for {f.path} "
                    f"of {REPOSITORY} at {REVISION[:12]}"
                )
            with fileperms.open_private(part, mode) as out:
                # As it arrives, not gathered into larger chunks: what a chunker holds
                # when the connection drops is lost, and the next fetch asks for it again.
                for chunk in response.iter_bytes():
                    out.write(chunk)
    except httpx.HTTPError as e:
        try:
            host = e.request.url.host  # after a redirect, the host that failed
        except RuntimeError:  # an error raised before any request was made
            host = httpx.URL(url(f)).host
        raise InstallError(
            f"fetching {f.path} from {host} failed: {type(e).__name__}: {e}. What was fetched "
            f"is kept and the next install continues from it. Behind a proxy, set HTTPS_PROXY "
            f"(and SSL_CERT_FILE for its certificate); without access, fetch the files another "
            f"way and use --from DIR."
        ) from None


def _place(f: ModelFile, part: str, dest: str) -> None:
    """Put ``part`` at ``dest`` if it holds ``f``; drop it if it does not."""
    if not _complete(part, f):
        size = os.path.getsize(part)
        if size < f.size:
            raise InstallError(f"{f.name} stopped at {_mib(size)} of {_mib(f.size)}; run install again to continue")
        os.remove(part)
        raise InstallError(f"{f.name} did not match its SHA-256 ({f.sha256[:12]}…); it was deleted")
    resident.replace_file(part, dest)


def _source_file(source_dir: str, f: ModelFile) -> str:
    for candidate in (os.path.join(source_dir, f.name), os.path.join(source_dir, f.path)):
        if os.path.isfile(candidate):
            return candidate
    raise InstallError(f"{f.name} is not in {source_dir} (looked for {f.name} and {f.path})")


def install(source_dir: str | None = None, say=print, client=None) -> None:
    """Put the pinned files in place and record the agreement.

    Files already in place and whole are kept. ``source_dir`` takes each file
    from there instead of fetching it; it is checked like a fetched one.
    """
    directory = model_dir()
    fileperms.makedirs_private(directory)
    own_client = None
    try:
        for f in FILES:
            dest = os.path.join(directory, f.name)
            if _complete(dest, f):
                say(f"  {f.name}: already in place")
                continue
            part = dest + ".part"
            if source_dir is not None:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(part)
                shutil.copyfile(_source_file(source_dir, f), part)
            elif not _complete(part, f):  # else an earlier install fetched it all and stopped
                if client is None:
                    import httpx

                    # trust_env: the user's proxy and certificate settings apply to a
                    # fetch they asked for.
                    client = own_client = httpx.Client(
                        follow_redirects=True,
                        timeout=httpx.Timeout(30.0, read=120.0),
                        headers={"User-Agent": f"cpersona/{__version__}"},
                        trust_env=True,
                    )
                say(f"  fetching {f.name} ({_mib(f.size)})")
                _fetch(client, f, part, say)
            _place(f, part, dest)
    finally:
        if own_client is not None:
            own_client.close()
    resident.write_record(
        record_path(),
        {
            **_agreement(),
            "source": SOURCE,
            "repository": REPOSITORY,
            "license": LICENSE,
            "agreed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "fetched": "copied" if source_dir is not None else "downloaded",
        },
    )


def remove() -> list[str]:
    """Delete the record and the files this module puts there; nothing else."""
    directory = model_dir()
    removed = []
    # The record first: a directory left part way still reads as not agreed to.
    for name in [RECORD] + [f.name for f in FILES] + [f.name + ".part" for f in FILES]:
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(directory, name))
            removed.append(name)
    with contextlib.suppress(OSError):
        os.rmdir(directory)  # only when nothing else is in it
    return removed


def _agree(prompt: str) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _status_command(args) -> int:
    # Imported here, as in _add_package.
    from cpersona import embedding_service

    found = {**status(verify=args.verify), "held": embedding_service.is_held()}
    if args.json:
        print(json.dumps(found))
    else:
        print(f"{MODEL}: {found['state']} ({found['dir']})")
        for key in ("missing", "damaged"):
            if found.get(key):
                print(f"  {key}: {', '.join(found[key])}")
        if found["held"]:
            print("  The service that runs it is kept stopped until `cpersona embedding start`.")
    return 0 if found["state"] == "ready" else 1


def _remove_command(args) -> int:
    if not args.yes and not _agree(f"Delete the embedding model in {model_dir()}? [y/N] "):
        print("Nothing was deleted. Add --yes to delete without being asked.", file=sys.stderr)
        return 2
    removed = remove()
    print(f"Deleted {len(removed)} file(s)." if removed else "There was nothing to delete.")
    return 0


def _install_command(args) -> int:
    if args.source_dir is None:
        what = (
            f"This fetches the embedding model {MODEL} (BAAI/bge-m3 as int8 ONNX, {LICENSE} license), "
            f"{_mib(total_size())}, from {SOURCE}/{REPOSITORY} at revision {REVISION[:12]}, "
            f"into {model_dir()}."
        )
    else:
        what = f"This copies the embedding model {MODEL} from {args.source_dir} into {model_dir()}, checking each file."
    print(what)
    if not args.yes and not _agree("Continue? [y/N] "):
        print("Nothing was fetched. Add --yes to agree without being asked.", file=sys.stderr)
        return 2
    try:
        install(source_dir=args.source_dir, say=print)
    except (InstallError, OSError) as e:
        print(f"The embedding model is not in place: {e}", file=sys.stderr)
        return 1
    print(f"The embedding model is in place in {model_dir()}.")
    lacks = package_missing()
    if lacks is None:
        print("CPersona starts the service that runs it when it needs one, unless another embedding backend is configured.")
    else:
        print(f"CPersona cannot run it from this environment yet: {lacks}.")
    return 0


def _hold_command(args) -> int:
    from cpersona import embedding_service, service

    try:
        asked = embedding_service.hold()
    except (service.ServiceError, OSError) as e:
        print(f"cpersona embedding hold: {e}", file=sys.stderr)
        return 1
    print(
        f"{'Stopped the local embedding service.' if asked else 'No local embedding service was running.'} "
        "It stays stopped until `cpersona embedding start`; until then recalls rank by keyword only."
    )
    return 0


def _start_command(args) -> int:
    from cpersona import embedding_service

    was_held = embedding_service.is_held()
    try:
        why = embedding_service.start()
    except OSError as e:  # the hold could not be removed
        why = str(e)
    if why is None:
        print("The local embedding service is running.")
        return 0
    lifted = " It is no longer kept stopped." if was_held and not embedding_service.is_held() else ""
    print(f"The local embedding service was not started: {why}.{lifted}", file=sys.stderr)
    return 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cpersona embedding", description="The embedding model a local service runs.")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("install", help="agree to and fetch the embedding model")
    add.add_argument("--yes", action="store_true", help="agree without being asked")
    add.add_argument("--from", dest="source_dir", metavar="DIR", help="take the files from DIR, not the network")
    add.set_defaults(run=_install_command)
    look = commands.add_parser("status", help="say whether the model is in place")
    look.add_argument("--verify", action="store_true", help="also read each file's SHA-256")
    look.add_argument("--json", action="store_true", help="print the state as JSON")
    look.set_defaults(run=_status_command)
    drop = commands.add_parser("remove", help="delete the model and the agreement")
    drop.add_argument("--yes", action="store_true", help="delete without being asked")
    drop.set_defaults(run=_remove_command)
    keep = commands.add_parser("hold", help="stop the service that runs the model and keep it stopped")
    keep.set_defaults(run=_hold_command)
    begin = commands.add_parser("start", help="lift the hold and start the service")
    begin.set_defaults(run=_start_command)
    args = parser.parse_args(argv)
    return args.run(args)
