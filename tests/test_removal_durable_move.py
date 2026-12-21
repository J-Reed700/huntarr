"""B1, n1, n2, m3: a quarantine move survives power loss and SIGKILL — the
source goes only once its copy is on disk, a file that appears at the
destination is never replaced, and a copy cut short never outlives the
next run."""
from __future__ import annotations

import contextlib
import errno
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from music_scout.data.removal import library_remove
from tests.library_fixture import BeetsLibrary

ROOT = Path(__file__).resolve().parents[1]

# Runs the helper's CLI with every move across music/quarantine forced through
# the cross-device copy, SIGKILLed after the copy wrote its first bytes.
_KILLED_MID_COPY = """
import errno, os, shutil, signal, sys
sys.path.insert(0, sys.argv.pop(1))
music = sys.argv.pop(1)
from music_scout.data.removal import library_remove

def across(real):
    def call(a, b, *args, **kw):
        if str(a).startswith(music) != str(b).startswith(music):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real(a, b, *args, **kw)
    return call

def die(fsrc, fdst, *args, **kw):
    fdst.write(fsrc.read(3))
    fdst.flush()
    os.kill(os.getpid(), signal.SIGKILL)

def die_copying(src, dst, *args, **kw):
    with open(src, "rb") as fsrc, open(dst, "wb") as fdst:
        die(fsrc, fdst)

os.rename, os.link = across(os.rename), across(os.link)
shutil.copyfileobj, shutil.copyfile = die, die_copying
sys.exit(library_remove.main(sys.argv[1:]))
"""

# Runs the helper's CLI on mergerfs with link-exdev=*-symlink: a link across
# music/quarantine is answered with a symlink under the name asked for, and
# the run is SIGKILLed before it can look at what it got.
_KILLED_IN_A_SYMLINK_ANSWER = """
import errno, os, signal, sys
sys.path.insert(0, sys.argv.pop(1))
music = sys.argv.pop(1)
from music_scout.data.removal import library_remove

real_link, real_rename = os.link, os.rename

def link(a, b, *args, **kw):
    if str(a).startswith(music) != str(b).startswith(music):
        os.symlink(os.path.abspath(a), b)
        os.kill(os.getpid(), signal.SIGKILL)
    return real_link(a, b, *args, **kw)

def rename(a, b, *args, **kw):
    if str(a).startswith(music) != str(b).startswith(music):
        raise OSError(errno.EXDEV, "Invalid cross-device link")
    return real_rename(a, b, *args, **kw)

os.link, os.rename = link, rename
sys.exit(library_remove.main(sys.argv[1:]))
"""


def _inode(path: Path) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino


class _SyncTrace:
    """Records, in order, which inodes were fsynced and which paths unlinked."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self._fsync, self._unlink = os.fsync, os.unlink

    def fsync(self, fd: int) -> None:
        st = os.fstat(fd)
        self.calls.append(("fsync", (st.st_dev, st.st_ino)))
        self._fsync(fd)

    def unlink(self, path, *args, **kw) -> None:
        self.calls.append(("unlink", os.fspath(path)))
        self._unlink(path, *args, **kw)

    def patches(self):
        return mock.patch("os.fsync", self.fsync), mock.patch("os.unlink", self.unlink)

    def index(self, call: tuple[str, object]) -> int:
        return self.calls.index(call) if call in self.calls else len(self.calls) + 1


class DurableMoveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.music, self.quarantine = root / "music", root / "quarantine"
        self.quarantine.mkdir()
        self.src = self.music / "A" / "x.flac"
        self.src.parent.mkdir(parents=True)
        self.src.write_bytes(b"audio" * 1000)
        self.dst = self.quarantine / "files" / "A" / "B" / "x.flac"

    def tearDown(self) -> None:
        self._td.cleanup()

    def _across(self, real):
        music = str(self.music)

        def call(a, b, *args, **kw):
            if str(a).startswith(music) != str(b).startswith(music):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(a, b, *args, **kw)
        return call

    def _move(self, trace: _SyncTrace, *, cross_device: bool, hard_links: bool = True) -> None:
        with contextlib.ExitStack() as stack:
            for patch in trace.patches():
                stack.enter_context(patch)
            if cross_device:
                stack.enter_context(mock.patch("os.rename", self._across(os.rename)))
                stack.enter_context(mock.patch("os.link", self._across(os.link)))
            if not hard_links:
                stack.enter_context(mock.patch("os.link", side_effect=OSError(errno.EPERM, "Operation not permitted")))
            library_remove._move_exact(self.src, self.dst)

    def _new_dirs(self) -> list[Path]:
        """Where the move's new entries live: the destination folder, and the
        parent of every folder the move had to create."""
        return [self.dst.parent, self.dst.parent.parent, self.quarantine / "files", self.quarantine]

    def test_a_cross_device_move_syncs_the_copy_before_dropping_the_source(self) -> None:
        """B1: the copy's data and its directory entries reach the disk before
        the source is unlinked, and the source's removal is synced after."""
        trace = _SyncTrace()
        self._move(trace, cross_device=True)

        self.assertEqual(self.dst.read_bytes(), b"audio" * 1000)
        gone = trace.index(("unlink", str(self.src)))
        self.assertLessEqual(gone, len(trace.calls), "B1: the source was never unlinked")
        self.assertLess(trace.index(("fsync", _inode(self.dst))), gone,
                        "B1: the source was unlinked before its copy's data was fsynced")
        for d in self._new_dirs():
            self.assertLess(trace.index(("fsync", _inode(d))), gone,
                            f"B1: the source was unlinked before {d} was fsynced")
        self.assertIn(("fsync", _inode(self.src.parent)), trace.calls[gone:],
                      "B1: the source's removal was never fsynced")

    def test_a_same_filesystem_move_syncs_the_folders_it_created(self) -> None:
        """n1: a rename on one filesystem is on disk when the move returns,
        the folders it created included."""
        trace = _SyncTrace()
        self._move(trace, cross_device=False)

        self.assertFalse(self.src.exists())
        for d in self._new_dirs():
            self.assertIn(("fsync", _inode(d)), trace.calls, f"n1: {d} was never fsynced")

    def test_a_move_by_rename_syncs_both_folders(self) -> None:
        """R3-n2, R3-m3 (D8): a rename takes the name out of the source's
        folder and puts it in the destination's; both reach the disk."""
        trace = _SyncTrace()
        self._move(trace, cross_device=False, hard_links=False)

        self.assertFalse(self.src.exists())
        for d in [*self._new_dirs(), self.src.parent]:
            self.assertIn(("fsync", _inode(d)), trace.calls, f"R3-m3: {d} was never fsynced after the rename")

    def test_a_move_never_replaces_a_file_that_appears_at_its_destination(self) -> None:
        """n2: a file created at the destination after any check the move made
        is refused, not overwritten."""
        dst = self.dst
        planted: list[bool] = []

        def racing(real):
            def call(a, b, *args, **kw):
                if Path(b) == dst and not planted:
                    planted.append(True)
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(b"stranger")
                return real(a, b, *args, **kw)
            return call

        with mock.patch("os.rename", racing(os.rename)), mock.patch("os.link", racing(os.link)), \
                contextlib.suppress(FileExistsError):
            library_remove._move_exact(self.src, dst)

        self.assertEqual(dst.read_bytes(), b"stranger", "n2: the move replaced a file at its destination")
        self.assertEqual(self.src.read_bytes(), b"audio" * 1000, "n2: the source was dropped")

    def test_without_hard_links_a_file_that_appears_while_copying_is_not_replaced(self) -> None:
        """n2: a quarantine on its own filesystem without hard links (an exFAT
        disk) commits the copy by rename, which replaces; a file that appeared
        at the destination while the copy ran is refused, not overwritten."""
        dst, real_copy, music = self.dst, library_remove.shutil.copyfileobj, str(self.music)

        def no_hard_links(a, b, *args, **kw):
            across = str(a).startswith(music) != str(b).startswith(music)
            raise OSError(errno.EXDEV if across else errno.EPERM, "no hard link")

        def copy_while_a_stranger_arrives(fsrc, fdst, *args, **kw):
            dst.write_bytes(b"stranger")
            return real_copy(fsrc, fdst, *args, **kw)

        with mock.patch("os.link", no_hard_links), mock.patch("os.rename", self._across(os.rename)), \
                mock.patch.object(library_remove.shutil, "copyfileobj", copy_while_a_stranger_arrives), \
                contextlib.suppress(FileExistsError):
            library_remove._move_exact(self.src, dst)

        self.assertEqual(dst.read_bytes(), b"stranger", "n2: without hard links the move replaced a file")
        self.assertEqual(self.src.read_bytes(), b"audio" * 1000, "n2: the source was dropped")

    def _partials(self) -> list[str]:
        return sorted(p.name for p in Path(self._td.name).rglob("*partial"))

    def test_without_hard_links_a_move_on_one_filesystem_is_a_rename(self) -> None:
        """R3-n2: on exFAT, or SMB without link support, a move within one
        filesystem renames the file instead of copying every byte of it."""
        before = _inode(self.src)

        with mock.patch("os.link", side_effect=OSError(errno.EPERM, "Operation not permitted")):
            library_remove._move_exact(self.src, self.dst)

        self.assertEqual(_inode(self.dst), before, "R3-n2: a move within one filesystem copied the file")
        self.assertFalse(self.src.exists())
        self.assertEqual(self._partials(), [])

    def test_a_link_that_names_another_file_leads_to_a_rename(self) -> None:
        """R3-n2: mergerfs with path-hash inodes gives a hard link an inode
        number of its own, which the move cannot tell from another file; it
        renames instead of copying."""
        before = _inode(self.src)

        with mock.patch("os.link", lambda a, b, *args, **kw: shutil.copyfile(a, b)):
            library_remove._move_exact(self.src, self.dst)

        self.assertEqual(_inode(self.dst), before, "R3-n2: a link to another inode number led to a copy")
        self.assertFalse(self.src.exists())
        self.assertEqual(self._partials(), [])

    def test_across_filesystems_a_move_still_copies(self) -> None:
        """R3-n2: where link and rename both answer EXDEV, the move copies."""
        before = _inode(self.src)

        self._move(_SyncTrace(), cross_device=True)

        self.assertNotEqual(_inode(self.dst), before)
        self.assertEqual(self.dst.read_bytes(), b"audio" * 1000)
        self.assertFalse(self.src.exists())
        self.assertEqual(self._partials(), [])

    def test_dropping_a_partial_that_is_a_symlink_keeps_what_it_names(self) -> None:
        """R3-M1: a link killed inside mergerfs' symlink answer leaves a
        symlink as the partial; dropping it removes the link, not its target."""
        part = library_remove._partial_of(self.dst)
        part.parent.mkdir(parents=True)
        os.symlink(self.src, part)

        library_remove._drop_partials({part.parent})

        self.assertFalse(os.path.lexists(part), "R3-M1: a symlink partial was left behind")
        self.assertEqual(self.src.read_bytes(), b"audio" * 1000)

    def test_a_leftover_partial_that_names_a_finished_file_is_not_written_through(self) -> None:
        """n2, m3: a move killed between linking its partial into place and
        unlinking it leaves the partial as a second name for a finished file;
        the next copy to that name must not truncate that file."""
        finished = self.dst.with_name("finished.flac")
        finished.parent.mkdir(parents=True)
        finished.write_bytes(b"finished")
        os.link(finished, library_remove._partial_of(self.dst))

        self._move(_SyncTrace(), cross_device=True)

        self.assertEqual(finished.read_bytes(), b"finished", "n2: the copy wrote through a leftover partial")
        self.assertEqual(self.dst.read_bytes(), b"audio" * 1000)

    def test_a_track_whose_name_nearly_fills_the_limit_moves_across_filesystems(self) -> None:
        """SR2: names are capped at 255 bytes; the copy's partial file must
        fit wherever the track's own name does."""
        src = self.src.with_name("x" * 245 + ".flac")
        self.src.rename(src)
        dst = self.dst.with_name(src.name)

        with mock.patch("os.rename", self._across(os.rename)), mock.patch("os.link", self._across(os.link)):
            try:
                library_remove._move_exact(src, dst)
            except OSError as exc:
                self.fail(f"SR2: a long name could not be moved: {exc}")

        self.assertEqual(dst.read_bytes(), b"audio" * 1000)
        self.assertFalse(src.exists())

    def test_an_unlink_that_removed_the_source_but_failed_keeps_the_copy(self) -> None:
        """SR4: an unlink can remove the file and still report an error (NFS
        answers a retransmitted REMOVE with ENOENT); the copy is then the only
        one left and must not be deleted as a failed move's leftover."""
        src, real_unlink = self.src, os.unlink

        def unlink_then_fail(path, *args, **kw):
            real_unlink(path, *args, **kw)
            if Path(path) == src:
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))

        with mock.patch("os.unlink", unlink_then_fail), contextlib.suppress(OSError):
            library_remove._move_exact(src, self.dst)

        self.assertTrue(self.dst.is_file(), "SR4: the move deleted the only copy left")
        self.assertEqual(self.dst.read_bytes(), b"audio" * 1000)

    def test_a_link_answered_with_a_symlink_does_not_let_the_source_go(self) -> None:
        """SR6: mergerfs with link-exdev=*-symlink answers a link it cannot make
        with a symlink and success; only a second name for the very file may
        let the source go."""
        def symlinking(a, b, *args, **kw):
            os.symlink(a, b)

        with mock.patch("os.link", symlinking):
            library_remove._move_exact(self.src, self.dst)

        self.assertFalse(self.dst.is_symlink(), "SR6: the quarantine holds a symlink to a deleted file")
        self.assertEqual(self.dst.read_bytes(), b"audio" * 1000)
        self.assertFalse(self.src.exists())

    def test_a_partial_that_cannot_be_dropped_is_never_written_through(self) -> None:
        """R3-n2: a symlink answer that cannot be undone leaves the partial
        naming the source; the copy that follows must fail on it rather than
        write through it into the source."""
        part, real_unlink, refused = library_remove._partial_of(self.dst), os.unlink, []

        def symlinking(a, b, *args, **kw):
            os.symlink(a, b)

        def unlink(path, *args, **kw):
            if os.fspath(path) == os.fspath(part) and os.path.islink(part) and not refused:
                refused.append(part)
                raise OSError(errno.EIO, os.strerror(errno.EIO), os.fspath(path))
            real_unlink(path, *args, **kw)

        with mock.patch("os.link", symlinking), mock.patch("os.unlink", unlink), \
                mock.patch("os.rename", self._across(os.rename)), self.assertRaises(OSError):
            library_remove._move_exact(self.src, self.dst)

        self.assertEqual(refused, [part])
        self.assertEqual(self.src.read_bytes(), b"audio" * 1000, "R3-n2: the copy wrote through a partial into the source")
        self.assertFalse(os.path.lexists(self.dst))
        self.assertEqual(self._partials(), [])

    def _move_with_failing_folder_sync(self) -> None:
        real_fsync = os.fsync

        def failing_dir_fsync(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            real_fsync(fd)

        with mock.patch("os.fsync", failing_dir_fsync), \
                self.assertRaises(OSError, msg="SR3: a folder that failed to sync was taken as synced"):
            library_remove._move_exact(self.src, self.dst)

        self.assertEqual(self.src.read_bytes(), b"audio" * 1000, "SR3: the source went with its copy unsynced")
        self.assertFalse(self.dst.exists())

    def test_a_folder_that_fails_to_sync_keeps_the_source(self) -> None:
        """SR3: only a filesystem that cannot fsync a directory at all is let
        off; a folder whose sync fails (EIO) fails the move, source kept."""
        self._move_with_failing_folder_sync()

    def test_without_hard_links_a_folder_that_fails_to_sync_keeps_the_source(self) -> None:
        """SR3, R3-n2: a move by rename whose folder then fails to sync puts
        the file back under its own name."""
        with mock.patch("os.link", side_effect=OSError(errno.EPERM, "Operation not permitted")):
            self._move_with_failing_folder_sync()

    def test_turning_a_rename_back_never_replaces_a_file_that_took_the_sources_name(self) -> None:
        """R4-n1: a move by rename whose folder fails to sync turns the rename
        back; a file that took the source's name meanwhile is kept, and the
        move fails with the sync's error."""
        src, stranger = self.src, b"stranger"

        def appear_then_fail(path: Path) -> None:
            src.write_bytes(stranger)
            raise OSError(errno.EIO, os.strerror(errno.EIO), str(path))

        with mock.patch("os.link", side_effect=OSError(errno.EPERM, "Operation not permitted")), \
                mock.patch.object(library_remove, "_fsync_dir", appear_then_fail), \
                self.assertRaises(OSError) as failed:
            library_remove._move_exact(self.src, self.dst)

        self.assertEqual(failed.exception.errno, errno.EIO, "R4-n1: the move did not fail with the sync's error")
        self.assertEqual(self.src.read_bytes(), stranger, "R4-n1: turning the rename back replaced a file")
        self.assertEqual(self.dst.read_bytes(), b"audio" * 1000)


class DurableRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.lib = BeetsLibrary(Path(self._td.name))
        self.album_id = self.lib.add_album("A", "Alb")
        self.tracks = [self.lib.add_item(self.album_id, "A", "Alb", f"0{i}") for i in (1, 2)]

    def tearDown(self) -> None:
        self._td.cleanup()

    def _item_ids(self) -> list[int]:
        return sorted(r[0] for r in self.lib.sql("SELECT id FROM items"))

    def _partials(self) -> list[str]:
        return sorted(str(p.relative_to(self.lib.root)) for p in self.lib.root.rglob("*partial"))

    def _symlinks(self) -> list[str]:
        return sorted(str(p.relative_to(self.lib.root)) for p in self.lib.root.rglob("*") if p.is_symlink())

    def _killed(self, script_text: str, *args: str) -> None:
        """Runs the helper's CLI under *script_text*, which SIGKILLs it."""
        script = self.lib.root / "killed.py"
        script.write_text(script_text)
        proc = subprocess.run(
            [sys.executable, str(script), str(ROOT), str(self.lib.music), "--db", str(self.lib.db),
             "--music-root", str(self.lib.music), "--quarantine-root", str(self.lib.quarantine), *args],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, -9, f"the run was not killed: {proc.stdout}{proc.stderr}")

    def test_the_first_run_syncs_the_quarantine_root(self) -> None:
        """n1: creating <quarantine>/library_prune is a new entry in the
        quarantine root, which must reach the disk with the run."""
        trace = _SyncTrace()
        fsync, unlink = trace.patches()
        with fsync, unlink:
            _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)
        self.assertIn(("fsync", _inode(self.lib.quarantine)), trace.calls,
                      "n1: the quarantine root was never fsynced after library_prune was created")

    def test_folders_that_cannot_be_fsynced_neither_fail_a_removal_nor_its_undo(self) -> None:
        """SR3: some filesystems refuse fsync on a directory (EINVAL or EBADF;
        PostgreSQL ignores both there); that is no failed move, and the
        source's folder is synced only after the move is already done."""
        real_fsync = os.fsync

        def no_dir_fsync(fd: int) -> None:
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))
            real_fsync(fd)

        with mock.patch("os.fsync", no_dir_fsync):
            try:
                _, removed = self.lib.run("--artist=A", "--apply")
                rows_after_removal = self._item_ids()
                _, undone = self.lib.undo()
            except OSError as exc:
                self.fail(f"SR3: a folder that cannot be fsynced failed the run: {exc}")

        self.assertEqual((removed["ok"], removed["moved"]), (True, 2), f"SR3: {removed}")
        self.assertEqual(rows_after_removal, [], "SR3: beets kept the rows of files that left")
        self.assertTrue(undone["ok"], f"SR3: {undone}")
        self.assertEqual([p.read_bytes() for _, p in self.tracks], [b"audio", b"audio"])

    def test_the_journal_is_on_disk_before_its_first_record(self) -> None:
        """R3-m3 (D9): a record synced into a journal whose own name is not
        on disk yet can vanish with it; the run's folder is synced once the
        journal exists, before any record is written."""
        real_fsync, synced = os.fsync, []

        def fsync(fd: int) -> None:
            st = os.fstat(fd)
            journal_made = any(self.lib.quarantine.glob(f"library_prune/*/{library_remove.JOURNAL_NAME}"))
            synced.append(((st.st_dev, st.st_ino), journal_made))
            real_fsync(fd)

        with mock.patch("os.fsync", fsync):
            _, res = self.lib.run("--artist=A", "--apply")

        self.assertTrue(res["ok"], res)
        journal = self.lib.manifest().parent / library_remove.JOURNAL_NAME
        first_record = [inode for inode, _ in synced].index(_inode(journal))
        self.assertIn((_inode(journal.parent), True), synced[:first_record],
                      "R3-m3: the journal's first record was synced before the journal's name was")

    def test_a_removal_drops_the_partial_a_killed_undo_left_in_its_folder(self) -> None:
        """R3-m3 (P6): an undo killed mid-copy leaves a partial in the music
        folder; the next removal from that folder drops it, rather than
        sweeping it into quarantine with the album's leftovers."""
        _, path = self.tracks[0]
        library_remove._partial_of(path).write_bytes(b"aud")

        _, res = self.lib.run("--artist=A", "--apply")

        self.assertTrue(res["ok"], res)
        self.assertEqual(self._partials(), [], "R3-m3: a killed undo's partial outlived the next removal")

    def test_a_source_folder_that_fails_to_sync_does_not_fail_the_removal(self) -> None:
        """R3-n1: once a file's source is unlinked its move is done; a failed
        sync of the source's folder only risks the source coming back after
        power loss as a duplicate, the safe direction. It is a warning."""
        real_fsync, album_dir = os.fsync, self.tracks[0][1].parent
        album_dir_inode = _inode(album_dir)

        def failing_album_dir_fsync(fd: int) -> None:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) == album_dir_inode:
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            real_fsync(fd)

        err = io.StringIO()
        with mock.patch("os.fsync", failing_album_dir_fsync), contextlib.redirect_stderr(err):
            _, res = self.lib.run("--artist=A", "--apply")

        self.assertEqual((res["ok"], res["moved"]), (True, 2), f"R3-n1: a finished move was failed: {res}")
        self.assertEqual(self._item_ids(), [], "R3-n1: beets kept the rows of files that left")
        self.assertIn(f"WARNING: {album_dir}", err.getvalue())

    def test_an_undo_killed_between_link_and_unlink_can_be_rerun(self) -> None:
        """n2: a move on one filesystem links the destination before it drops
        the source; killed in between, both names are the same file, and
        re-running undo keeps it instead of refusing a conflict forever."""
        _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)
        _, path = self.tracks[0]
        (quarantined,) = self.lib.quarantine.rglob(path.name)
        path.parent.mkdir(parents=True)
        os.link(quarantined, path)

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], f"n2: a hard-linked pair left by a killed move is a conflict: {res}")
        self.assertEqual([p.read_bytes() for _, p in self.tracks], [b"audio", b"audio"])
        self.assertEqual(sorted(self.lib.quarantine.rglob("*.flac")), [])
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def test_a_removal_killed_mid_copy_leaves_nothing_behind_its_undo(self) -> None:
        """m3: SIGKILL skips every cleanup handler; the partial copy it leaves
        in quarantine is gone once the run is undone."""
        self._killed(_KILLED_MID_COPY, "--artist=A", "--apply")

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], res)
        self.assertEqual(self._partials(), [], "m3: a killed copy left a partial file behind")
        self.assertEqual([p.read_bytes() for _, p in self.tracks], [b"audio", b"audio"])
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def test_an_undo_killed_mid_copy_leaves_nothing_in_the_music_folder(self) -> None:
        """m3: an undo killed mid-copy leaves its partial in the live music
        folder; re-running the undo removes it."""
        _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)
        self._killed(_KILLED_MID_COPY, "--undo", str(self.lib.manifest()), "--apply")

        _, res = self.lib.undo()

        self.assertTrue(res["ok"], res)
        self.assertEqual(self._partials(), [], "m3: a killed undo left a partial file in the music folder")
        self.assertEqual([p.read_bytes() for _, p in self.tracks], [b"audio", b"audio"])
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def _assert_all_back(self, res: dict | None, what: str) -> None:
        self.assertTrue(res["ok"], f"R3-M1: {what} can never be undone: {res}")
        self.assertEqual(self._symlinks(), [], f"R3-M1: {what} left a symlink behind")
        self.assertEqual([p.read_bytes() for _, p in self.tracks], [b"audio", b"audio"])
        self.assertEqual(self._item_ids(), [iid for iid, _ in self.tracks])

    def test_a_removal_killed_inside_a_symlink_answer_can_be_undone(self) -> None:
        """R3-M1: mergerfs with link-exdev=*-symlink answers the move's link
        with a symlink; a run killed before it could drop that symlink must
        still undo, and leave none behind."""
        self._killed(_KILLED_IN_A_SYMLINK_ANSWER, "--artist=A", "--apply")

        _, res = self.lib.undo()

        self._assert_all_back(res, "a removal killed inside a symlink answer")

    def test_an_undo_killed_inside_a_symlink_answer_can_be_rerun(self) -> None:
        """R3-M1: killed the same way, an undo would leave a symlink into
        quarantine in the music folder; the re-run must finish the undo."""
        _, res = self.lib.run("--artist=A", "--apply")
        self.assertTrue(res["ok"], res)
        self._killed(_KILLED_IN_A_SYMLINK_ANSWER, "--undo", str(self.lib.manifest()), "--apply")

        _, res = self.lib.undo()

        self._assert_all_back(res, "an undo killed inside a symlink answer")

    def _across_mergerfs_branches(self):
        """os.link and os.rename as mergerfs answers them between music and
        quarantine on different branches, with link-exdev=abs-symlink and
        rename-exdev=abs-symlink: a link is a symlink to the source; a rename
        moves the source into a hidden folder of its branch and leaves a
        symlink to it under the name asked for."""
        music, hidden = str(self.lib.music), self.lib.root / ".mergerfs_rename_exdev"
        real_link, real_rename = os.link, os.rename

        def across(a, b) -> bool:
            return str(a).startswith(music) != str(b).startswith(music)

        def link(a, b, *args, **kw):
            if not across(a, b):
                return real_link(a, b, *args, **kw)
            os.symlink(os.path.abspath(a), b)

        def rename(a, b, *args, **kw):
            if not across(a, b):
                return real_rename(a, b, *args, **kw)
            hidden.mkdir(exist_ok=True)
            moved = hidden / f"{Path(a).name}.{len(list(hidden.iterdir()))}"
            real_rename(a, moved)
            os.symlink(moved, b)

        return mock.patch("os.link", link), mock.patch("os.rename", rename)

    def test_across_mergerfs_branches_the_files_move_not_symlinks(self) -> None:
        """R4-M1: across mergerfs branches, a move must neither take a symlink
        answer to its link nor rename into rename-exdev's symlink: either
        would quarantine a symlink to a file the removal never moved, and an
        undo would restore a symlink into mergerfs' hidden folder. It copies."""
        link, rename = self._across_mergerfs_branches()
        with link, rename:
            _, removed = self.lib.run("--artist=A", "--apply")
            in_quarantine = sorted((p.name, p.is_symlink()) for p in self.lib.quarantine.rglob("*.flac"))
            _, undone = self.lib.undo()

        self.assertEqual((removed["ok"], removed["moved"]), (True, 2), f"R4-M1: {removed}")
        self.assertEqual(in_quarantine, [("01.flac", False), ("02.flac", False)],
                         "R4-M1: the quarantine holds symlinks, not the files")
        self.assertTrue(undone["ok"], f"R4-M1: {undone}")
        self.assertEqual(self._symlinks(), [], "R4-M1: the undo restored symlinks, not the files")
        self.assertEqual([p.read_bytes() for _, p in self.tracks], [b"audio", b"audio"])


if __name__ == "__main__":
    unittest.main()
