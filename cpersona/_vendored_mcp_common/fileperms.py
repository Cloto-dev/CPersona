"""The one place this package brings a file or a directory into existence.

Every path CPersona creates holds either the corpus itself — the database and
the ``-wal`` / ``-shm`` sidecars SQLite derives from it, an export, the
contiguous embedding index — or something that decides who reaches it: the
alias ledger, the calibration sidecar. Created through a bare
``open(path, "w")`` each one lands at ``0o666 & ~umask``, which under the
default ``umask 022`` is ``0o644``. The mode is then not a property of the
data at all; it is a property of whichever shell happened to start the
process, and on a shared host every local account can read the whole memory
corpus.

So creation goes through here, and the modes below are asked for at the moment
the inode appears rather than repaired afterwards — there is no window in which
the corpus exists world-readable. Four primitives, one per way this package
brings a path into being:

``open_private``      a file this process writes itself.
``create_private``    a file another library will open by name (SQLite).
``open_lock``         a lock file this process holds a descriptor on.
``makedirs_private``  the directory any of those needs.

Two things are deliberately NOT here. Files that already exist keep the mode
they have: an operator who widened one meant it, and this module only decides
what a *new* file starts as. And ``tempfile.mkstemp`` / ``mkdtemp`` are already
``0600`` / ``0700`` by their own documented contract, so a caller using them is
not bypassing anything.

Portability is a constraint rather than an afterthought. The package ships as
``Operating System :: OS Independent`` and desktop clients install it on
Windows, where ``os.fchmod`` does not exist and a creation mode is ignored;
a FAT / exFAT / CIFS mount refuses ``fchmod`` with ``EPERM`` on Unix too.
Every helper here therefore *asks* for the narrow mode and never fails the
write when the platform or the filesystem will not honour it — a refused chmod
must not cost the caller its data. Where the request cannot be honoured these
functions degrade to exactly the plain call the caller would have written.
"""

from __future__ import annotations

import logging
import os
import stat
import tempfile

logger = logging.getLogger(__name__)

# Owner-only. Applied to every file this package creates.
PRIVATE_FILE_MODE = 0o600

# Owner-only, traversable by the owner. Applied to directories this package
# creates. Note that a directory mode is defence in depth and not the control
# that matters: a 0600 file inside a 0755 directory is still unreadable by
# anyone else. It is the file mode that protects the corpus.
PRIVATE_DIR_MODE = 0o700

# CPython's own FileIO always passes this on Windows and does newline
# translation in the io layer instead. Omitting it would put the descriptor in
# text mode, which rewrites "\n" as "\r\n" — silently corrupting the embedding
# index, whose bytes are a struct, not a document.
_BINARY = getattr(os, "O_BINARY", 0)
# Absent on Windows, where a symlink needs a privilege to create in the first
# place; 0 there leaves the flag word unchanged.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

_WRITE_MODES = ("w", "wb", "a", "ab")


def tighten(fd: int, path: str) -> None:
    """Best-effort ``fchmod`` on an already-open descriptor.

    ``os.open`` applies its mode argument only when it CREATES the file, so a
    temp path left behind by a killed run is reopened carrying whatever mode it
    already had — and the ``os.replace`` that follows installs that mode over
    the destination. This call is what covers the reused inode; it is not
    redundant with the mode passed to ``os.open``.

    A failure is logged and swallowed, for the reason in the module docstring:
    losing the write is worse than writing at the platform's default mode on a
    platform that has no mode to speak of.
    """
    fchmod = getattr(os, "fchmod", None)
    if fchmod is None:  # Windows
        return
    try:
        fchmod(fd, PRIVATE_FILE_MODE)
    except OSError as exc:
        logger.debug("could not restrict %s to %o: %s", path, PRIVATE_FILE_MODE, exc)


def open_private(path, mode: str = "w", *, encoding: str | None = None):
    """``open(path, mode)`` for writing, with the file created owner-only.

    Accepts the write modes this package actually uses; a read mode is a
    caller error rather than a silently-ignored argument, because a reader
    that reached for this helper is confused about what it does.
    """
    if mode not in _WRITE_MODES:
        raise ValueError(
            f"open_private is for creating files, not reading them: {mode!r} "
            f"is not one of {_WRITE_MODES}"
        )
    # bug-352/bug-359: refuse a symlink at the final component. Following one
    # breaks both halves of this module's contract at once -- the corpus is
    # written into a file this process did not create and does not own, and the
    # mode tightening below lands on the link's target, so a file that already
    # existed does not keep the mode it had. Measured on the update cache: a
    # planted link had its target truncated, rewritten with the verdict, and
    # narrowed from 0644 to 0600.
    flags = os.O_WRONLY | os.O_CREAT | _BINARY | _NOFOLLOW
    flags |= os.O_APPEND if "a" in mode else os.O_TRUNC
    fd = os.open(path, flags, PRIVATE_FILE_MODE)
    try:
        tighten(fd, path)
        return os.fdopen(fd, mode, encoding=encoding)
    except BaseException:
        os.close(fd)
        raise


def create_private(path: str) -> bool:
    """Create ``path`` as an empty owner-only file; report whether we made it.

    For a file some other library opens by name. SQLite is the case that
    motivates it, and the reason pre-creation beats a chmod afterwards is that
    SQLite copies the database file's mode onto the ``-wal`` and ``-shm``
    sidecars it derives from it — measured on 3.40.1 and 3.53.1: handing it a
    file that is already ``0600`` yields ``0600`` for all three, while creating
    the database itself yields ``0644`` for all three under ``umask 022``. A
    zero-length file is a valid empty database, so SQLite initialises it
    exactly as it would one of its own.

    Returns False when the path already exists — an existing file's mode is the
    operator's — and also when creation failed for any other reason, so that
    the library opening the path next produces its own diagnostic rather than
    this call replacing it with a less specific one.
    """
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE)
    except FileExistsError:
        return False
    except OSError as exc:
        logger.debug("could not pre-create %s: %s", path, exc)
        return False
    os.close(fd)
    return True


def open_lock(path: str) -> int:
    """Open ``path`` for an advisory lock, creating it owner-only; return the descriptor.

    For a sidecar that exists only to be locked: nothing is written to it, so
    the descriptor is all a caller needs, and an existing file keeps the mode it
    has like every other file here. A symlink at the final component is refused
    for the reason ``open_private`` refuses one -- the lock would be taken on,
    and the create would land at, a file this process did not choose.
    """
    return os.open(path, os.O_RDWR | os.O_CREAT | _BINARY | _NOFOLLOW, PRIVATE_FILE_MODE)


# The advisory lock a descriptor from ``open_lock`` is held with: an exclusive lock,
# waited for: on macOS and Linux for as long as another holds it, on Windows for ten
# seconds. For files several server processes rewrite whole, such as the alias ledger
# and the calibration sidecar, where it is held for milliseconds.
#
# ``try_lock_file`` takes the same lock without waiting: True when the descriptor
# now holds it, False when another descriptor holds it; any other failure raises.
# For a lock that may be held for long, by a caller that sets its own limit on the
# wait (``resident.start_lock``), and for one that stands for a process being alive:
# whoever finds it held knows the holder is still running, and the system drops it
# when the holder ends, however it ends.
if os.name == "nt":
    import msvcrt

    def lock_file(fd: int) -> None:
        # Byte 0 of the lock file stands for the whole file it guards. LK_LOCK
        # retries for ten seconds before raising; the sections it guards take
        # milliseconds.
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

    def try_lock_file(fd: int) -> bool:
        # LK_NBLCK tries once; a byte locked through another handle is refused
        # with EACCES, which Python raises as PermissionError.
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except PermissionError:
            return False
        return True

    def unlock_file(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def lock_file(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def try_lock_file(fd: int) -> bool:
        # flock belongs to the open file description, so another open() of the
        # same file is refused here even in the process that holds the lock.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def unlock_file(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def temp_beside(path: str, tag: str = ".tmp") -> str:
    """Create a new, empty, owner-only temp file next to ``path``; return its name.

    For a write that publishes with ``os.replace(temp, path)``: the temp file has
    to share ``path``'s directory for the rename to stay on one filesystem, and
    it has to be this call's own. A name derived from ``path`` alone is shared by
    every writer of that path, so two builds running at once opened one inode
    with ``O_TRUNC``, wrote into each other's bytes, and unlinked each other's
    file in cleanup -- the first rename could then publish the inode the second
    was still writing. ``mkstemp`` mints a name no other call holds (``O_EXCL``)
    at ``0600``; the descriptor is closed so the caller reopens the name through
    ``open_private`` like any other file it writes. The caller removes only the
    names it was given here.
    """
    fd, name = tempfile.mkstemp(
        dir=os.path.dirname(path) or ".", prefix=os.path.basename(path) + tag + "."
    )
    os.close(fd)
    return name


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    def _windows_error(path: str | None = None) -> OSError:
        return ctypes.WinError(ctypes.get_last_error(), path)

    def _user_sid() -> str:
        """The account this process runs as, ``S-1-5-21-...``, elevated or not."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        token_query, token_user = 0x0008, 1
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)):
            raise _windows_error()
        try:
            size = wintypes.DWORD()
            advapi32.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
            user = ctypes.create_string_buffer(size.value)
            if not advapi32.GetTokenInformation(token, token_user, user, size, ctypes.byref(size)):
                raise _windows_error()
            # TOKEN_USER starts with the pointer to the SID, which is in the same buffer.
            sid = ctypes.c_void_p.from_buffer(user)
            text = ctypes.c_void_p()
            if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
                raise _windows_error()
            try:
                return ctypes.wstring_at(text)
            finally:
                kernel32.LocalFree(text)
        finally:
            kernel32.CloseHandle(token)

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.DWORD),
            ("descriptor", ctypes.c_void_p),
            ("inherit_handle", wintypes.BOOL),
        ]

    def _mkdir_private(directory: str) -> None:
        # bug-1089: os.mkdir with 0o700 names the folder's owner and not the user.
        # They differ in a program that runs as administrator, whose folders belong
        # to the administrators: the same user's ordinary programs, the AI apps
        # among them, were then shut out of the folder for good. So the user is
        # named, on the folder and on whatever is made in it later.
        try:
            sid = _user_sid()
        except OSError as e:
            logger.debug("the account is not known, so %s is its owner's: %s", directory, e)
            os.mkdir(directory, PRIVATE_DIR_MODE)
            return
        everything = "".join(f"(A;OICI;FA;;;{who})" for who in ("SY", "BA", sid))
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_SecurityAttributes)]
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        describe = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
        describe.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
        ]
        descriptor = ctypes.c_void_p()
        if not describe(f"D:P{everything}", 1, ctypes.byref(descriptor), None):
            raise _windows_error(directory)
        try:
            attributes = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
            if not kernel32.CreateDirectoryW(directory, ctypes.byref(attributes)):
                raise _windows_error(directory)
        finally:
            kernel32.LocalFree(descriptor)

    def giving_back(directory: str) -> str | None:
        """The command with which an administrator gives ``directory`` back to this user."""
        try:
            return f'icacls "{directory}" /grant "*{_user_sid()}:(OI)(CI)F" /T'
        except OSError:
            return None

else:

    def _mkdir_private(directory: str) -> None:
        os.mkdir(directory, PRIVATE_DIR_MODE)

    def giving_back(directory: str) -> str | None:
        """None: only on Windows can a user's own program shut the user out of a folder."""
        return None


def makedirs_private(path: str) -> None:
    """``os.makedirs(path, exist_ok=True)`` with every directory it creates owner-only.

    ``os.makedirs`` applies its mode to the leaf only (since 3.7), so a parent it
    had to create came out at the default mode: making ``~/.cpersona/services``
    on a new account left ``~/.cpersona`` open to every local account (bug-1069).
    Each missing component is created here with the private mode instead. The
    mode is still masked by the umask, which can narrow it further but never
    widen it, and a directory that already exists is left exactly as it is: its
    mode belongs to whoever set it, and it may be one the operator chose.

    On Windows the folder's access list does what the mode does elsewhere: the
    user, the administrators and the system, for the folder and what is made in it.
    """
    if not path:
        os.makedirs(path, mode=PRIVATE_DIR_MODE, exist_ok=True)  # raises, as it always did
    missing = []
    head = os.path.abspath(path)
    while not os.path.isdir(head):
        missing.append(head)
        parent = os.path.dirname(head)
        if parent == head:
            break
        head = parent
    for directory in reversed(missing):
        try:
            _mkdir_private(directory)
        except FileExistsError:
            # Made meanwhile by another process; anything but a directory is the
            # caller's error, as it is for os.makedirs.
            if not os.path.isdir(directory):
                raise


# --- Reading a mode back ---------------------------------------------------


def mode_bits_are_enforced(platform_name: str | None = None) -> bool:
    """Whether this platform's permission bits are the access control.

    On Windows they are not: the ACL decides, ``os.chmod`` honours only the
    read-only flag by its own documented limit, and the rest of the mode is not
    a statement anything enforces. A reader that scored those bits there would
    report every install as reachable by everyone and offer a repair that
    changes nothing -- so it declines to have an opinion instead. This is the
    same rule the creators above already follow for writes, stated for reads.

    ``platform_name`` defaults to ``os.name`` and exists so both answers can be
    measured. Rebinding ``os.name`` to do that is not an option: it is global,
    and it makes ``pathlib`` mint a ``WindowsPath`` -- which pytest constructs
    while formatting a failure, so a test written that way passes cleanly and
    then crashes the run the first time it has something to report.
    """
    return (os.name if platform_name is None else platform_name) == "posix"


def read_private(path: str, encoding: str | None = None) -> str:
    """The text of ``path``, a regular file this user owns that no one else can reach.

    For a secret this package wrote with ``open_private`` and reads back by name.
    A file that is not that one would choose the secret for whoever placed it, so
    it raises: ``OSError`` for a symlink at the final component (refused as
    ``open_private`` refuses one), ``ValueError`` for anything but a regular file,
    and, where mode bits are the access control, for another owner or any group or
    other bit.

    ``encoding`` is the file's, for one another program wrote; without it the text is
    read in this system's own encoding, which on Windows is not UTF-8.
    """
    # bug-916: O_NONBLOCK so a FIFO at the path cannot block the open.
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path} is not a regular file")
        if mode_bits_are_enforced() and (st.st_uid != os.geteuid() or st.st_mode & 0o077):
            raise ValueError(f"{path} is not owner-only")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, encoding=encoding) as f:
        return f.read()
