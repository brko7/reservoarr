"""The Dispatcharr plugin (plugin/plugin.py) on storage that refuses things.

Loads the real plugin.py with its Django import stubbed. `box` is one
install: /data/reservoarr is a folder under tmp_path, and a test sets up what is
in it and what is refused before calling box.load(), which is what Dispatcharr
does (Plugin()). An exception there is "This plugin has no configurable
settings" for the user.
"""
from __future__ import annotations

import contextlib
import errno
import importlib.util
import os
import resource
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = (REPO_ROOT / "reservoarr.py").read_bytes()
OLD = b"#!/usr/bin/env python3\n# an older reservoarr\n"

# Root is not held back by directory and file modes.
not_root = pytest.mark.skipif(os.geteuid() == 0, reason="file modes don't apply to root")


class FakeProfile:
    """StreamProfile with just enough of a table behind it."""
    rows: list

    def __init__(self, **kw):
        self.locked = False
        self.__dict__.update(kw)

    def save(self):
        if self not in self.rows:
            self.rows.append(self)
        self.id = self.rows.index(self) + 1


class Box:
    def __init__(self, plugin_cls, profiles, monkeypatch):
        self.cls = plugin_cls
        self.profiles = profiles
        self.dir = Path(plugin_cls.dst_dir)
        self.script = Path(plugin_cls.dst_script)
        self.stamp = self.dir / ".installed_version"
        self._monkeypatch = monkeypatch

    def load(self):
        return self.cls()

    def old_install(self, version="6.9.0", *, script_mode=0o755, dir_mode=0o755):
        self.dir.mkdir()
        self.script.write_bytes(OLD)
        if version is not None:
            self.stamp.write_text(version + "\n")
        self.script.chmod(script_mode)
        self.dir.chmod(dir_mode)

    def refuse(self, *names):
        """os.chmod / os.utime / os.replace answer EPERM, as for a file owned by
        someone else or on a ZFS dataset with aclmode=restricted."""
        def refused(path, *a, **k):
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        for name in names:
            self._monkeypatch.setattr(os, name, refused)

    def run_as_another_user(self):
        """What the plugin sees as its own user; the files stay the test user's."""
        uid, gid = os.getuid() + 1, os.getgid() + 2
        self._monkeypatch.setattr(os, "getuid", lambda: uid)
        self._monkeypatch.setattr(os, "getgid", lambda: gid)
        return uid, gid

    @property
    def leftovers(self):
        return sorted(p.name for p in self.dir.iterdir() if p not in (self.script, self.stamp))

    def assert_current(self, plugin):
        assert self.script.read_bytes() == SCRIPT
        assert os.access(self.script, os.X_OK)
        assert self.stamp.read_text().strip() == plugin.version
        assert self.leftovers == []
        assert [f["id"] for f in plugin.fields][0] == "profile_name"

    def assert_still_old(self):
        assert self.script.read_bytes() == OLD
        assert self.leftovers == []
        assert self.stamp.read_text().strip() == "6.9.0"


@pytest.fixture
def box(tmp_path, monkeypatch):
    profiles = []

    class Query:
        @staticmethod
        def filter(name__iexact):
            hits = [p for p in profiles if p.name.lower() == name__iexact.lower()]
            return types.SimpleNamespace(first=lambda: hits[0] if hits else None)

    stubs = {
        "core": {},
        "core.models": {
            "StreamProfile": type("StreamProfile", (FakeProfile,), {"rows": profiles, "objects": Query})},
    }
    for name, attrs in stubs.items():
        module = types.ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)

    spec = importlib.util.spec_from_file_location("resv_plugin", REPO_ROOT / "plugin" / "plugin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cls = mod.Plugin
    cls.src_script = REPO_ROOT / "reservoarr.py"      # only the zip has it next to plugin.py
    cls.dst_dir = str(tmp_path / "reservoarr")
    cls.dst_script = cls.dst_dir + "/reservoarr.py"

    box = Box(cls, profiles, monkeypatch)
    yield box
    if box.dir.is_dir():
        monkeypatch.undo()                            # a refused chmod, for one
        box.dir.chmod(0o755)


@contextlib.contextmanager
def no_exec_bit():
    """New files come out as 0644 whatever mode is asked for."""
    before = os.umask(0o133)
    try:
        yield
    finally:
        os.umask(before)


@contextlib.contextmanager
def disk_full_after(size):
    """Every file stops growing at `size` bytes: a write that fails halfway
    (EFBIG where a full disk says ENOSPC)."""
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))


def problem(plugin):
    """The text of the error shown first on the plugin page."""
    field = plugin.fields[0]
    assert field["type"] == "info"
    assert "could not be installed" in field["label"]
    assert [f["id"] for f in plugin.fields[1:]][0] == "profile_name"
    assert {a["id"] for a in plugin.actions} == {"generate_profile", "reinstall"}
    return field["description"]


def run(plugin, action, **settings):
    return plugin.run(action, {}, {"settings": settings})


# ---- installing -----------------------------------------------------------

def test_loading_reads_no_settings_from_the_database(box, monkeypatch):
    """Plugin() used to look its settings up in PluginConfig and never use them
    (each action brings its own), and a database error there kept the plugin
    from loading."""
    models = types.ModuleType("apps.plugins.models")

    class PluginConfig:
        class DoesNotExist(Exception):
            pass

        class objects:
            @staticmethod
            def get(**kw):
                raise RuntimeError("database is down")

    models.PluginConfig = PluginConfig
    for name in ("apps", "apps.plugins"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "apps.plugins.models", models)
    plugin = box.load()
    assert plugin.settings == {}
    box.assert_current(plugin)


def test_first_install(box):
    box.assert_current(box.load())


def test_script_that_belongs_to_someone_else_but_is_writable(box):
    box.old_install()
    box.refuse("utime", "chmod")
    box.assert_current(box.load())


def test_storage_that_refuses_chmod_to_the_owner(box):
    box.refuse("chmod")
    box.assert_current(box.load())


@not_root
def test_folder_not_writable_and_nothing_installed(box):
    box.dir.mkdir(mode=0o555)
    plugin = box.load()
    assert "Permission denied" in problem(plugin)
    assert list(box.dir.iterdir()) == []


@not_root
def test_upgrade_in_a_folder_that_is_not_writable(box):
    box.old_install(dir_mode=0o555)
    box.assert_current(box.load())


@not_root
def test_upgrade_in_a_folder_that_is_not_writable_with_chmod_refused(box):
    box.old_install(dir_mode=0o555)
    box.refuse("utime", "chmod")
    box.assert_current(box.load())


@not_root
def test_upgrade_with_nothing_writable_keeps_the_old_script(box):
    box.old_install(script_mode=0o555, dir_mode=0o555)
    assert "Permission denied" in problem(box.load())
    box.assert_still_old()


def test_writable_script_in_a_read_only_folder(box, monkeypatch):
    """The folder is mounted read-only, the script is a writable bind mount in it."""
    real_open = os.open

    def read_only(path, flags, *a, **k):
        if flags & os.O_CREAT and not os.path.exists(path):
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), path)
        return real_open(path, flags, *a, **k)
    box.old_install()
    monkeypatch.setattr(os, "open", read_only)
    box.assert_current(box.load())


@pytest.mark.parametrize("code", [errno.EPERM, errno.EBUSY, errno.EXDEV])
def test_script_that_cannot_be_replaced_is_written_in_place(box, monkeypatch, code):
    """EBUSY: reservoarr.py is itself a bind mount. EPERM: a sticky folder and
    someone else's script. EXDEV: a union filesystem."""
    def refused(src, dst):
        raise OSError(code, os.strerror(code), src, None, dst)
    box.old_install()
    monkeypatch.setattr(os, "replace", refused)
    box.assert_current(box.load())


def test_copy_that_fails_halfway_keeps_the_old_script(box, monkeypatch):
    """Nor is it tried in place then, which would empty the old one first."""
    def in_place(self, code):
        raise AssertionError("wrote over the old script")
    monkeypatch.setattr(box.cls, "_overwrite_script", in_place, raising=False)
    box.old_install()
    with disk_full_after(len(SCRIPT) // 2):
        plugin = box.load()
    assert os.strerror(errno.EFBIG) in problem(plugin)
    box.assert_still_old()


@not_root
def test_copy_in_place_that_fails_halfway_puts_the_old_script_back(box):
    box.old_install(dir_mode=0o555)
    with disk_full_after(len(SCRIPT) // 2):
        plugin = box.load()
    assert os.strerror(errno.EFBIG) in problem(plugin)
    box.assert_still_old()


@not_root
def test_script_that_cannot_run_never_replaces_one_that_can(box):
    box.old_install(script_mode=0o555)
    box.refuse("chmod")
    with no_exec_bit():
        plugin = box.load()
    assert "can't be made executable" in problem(plugin)
    box.assert_still_old()


def test_old_script_keeps_its_exec_bit_where_new_files_get_none(box):
    box.old_install()
    box.refuse("chmod")
    with no_exec_bit():
        plugin = box.load()
    box.assert_current(plugin)


def test_first_install_where_nothing_can_be_executable(box):
    box.dir.mkdir()
    box.refuse("chmod")
    with no_exec_bit():
        plugin = box.load()
    assert "can't be made executable" in problem(plugin)
    assert list(box.dir.iterdir()) == []


@not_root
def test_script_written_in_place_is_made_executable(box):
    box.old_install(script_mode=0o644, dir_mode=0o555)
    box.assert_current(box.load())


@not_root
def test_stamp_that_cannot_be_written(box):
    """The script is installed, so there is nothing to report."""
    box.old_install()
    box.stamp.chmod(0o444)
    plugin = box.load()
    assert box.script.read_bytes() == SCRIPT
    assert plugin.fields[0]["id"] == "profile_name"


@not_root
def test_current_script_is_not_rewritten_in_place_on_every_load(box):
    box.old_install(dir_mode=0o555)
    box.stamp.chmod(0o444)
    box.load()
    os.utime(box.script, (1, 1))
    box.load()
    assert box.script.read_bytes() == SCRIPT
    assert box.script.stat().st_mtime == 1


def test_umask_that_hides_the_script_from_others(box):
    before = os.umask(0o077)
    try:
        box.assert_current(box.load())
    finally:
        os.umask(before)
    assert box.script.stat().st_mode & 0o777 == 0o755


def test_workers_installing_at_once(box):
    box.old_install()
    plugins = [object.__new__(box.cls) for _ in range(8)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda p: [p._install() for _ in range(20)], plugins))
    box.assert_current(box.load())


def test_a_programming_error_is_not_hidden(box, monkeypatch):
    def broken(self):
        raise TypeError("bug")
    monkeypatch.setattr(box.cls, "_install", broken)
    with pytest.raises(TypeError):
        box.load()


# ---- the version gate -----------------------------------------------------

@pytest.mark.parametrize("stamp, reinstalls", [
    (None, True), ("garbage", True), ("6.9.0", True), ("same", False), ("99.0.0", False),
])
def test_version_gate(box, stamp, reinstalls):
    box.old_install(box.cls.version if stamp == "same" else stamp)
    box.load()
    assert (box.script.read_bytes() == SCRIPT) is reinstalls


@pytest.mark.parametrize("script_exists", [True, False])
def test_stamp_that_is_not_text(box, script_exists):
    box.old_install()
    box.stamp.write_bytes(b"\xff\xfe6.9.0")
    if not script_exists:
        box.script.unlink()
    box.assert_current(box.load())


# ---- the actions ----------------------------------------------------------

def test_generate_and_reinstall_when_all_is_well(box):
    plugin = box.load()
    result = run(plugin, "generate_profile")
    assert result["status"] == "ok"
    assert "could not be installed" not in result["message"]
    assert [(p.name, p.command) for p in box.profiles] == [("reservoarr", str(box.script))]
    box.script.write_bytes(OLD)
    assert run(plugin, "reinstall")["status"] == "ok"
    box.assert_current(plugin)


@not_root
def test_actions_with_nothing_installed(box):
    box.dir.mkdir(mode=0o555)
    plugin = box.load()
    for action in ("generate_profile", "reinstall"):
        with pytest.raises(RuntimeError) as e:
            run(plugin, action)
        assert "Permission denied" in str(e.value)
        assert "Then reload the plugin." in str(e.value)
    assert box.profiles == []


@not_root
def test_actions_with_an_older_script_in_place(box):
    box.old_install(script_mode=0o555, dir_mode=0o555)
    plugin = box.load()
    result = run(plugin, "generate_profile")
    assert result["status"] == "ok"
    assert "6.9.0" in result["message"]
    assert f"{plugin.version} could not be installed" in result["message"]
    assert len(box.profiles) == 1
    with pytest.raises(RuntimeError, match="Permission denied"):
        run(plugin, "reinstall")


@not_root
def test_generate_works_once_the_permissions_are_fixed(box):
    box.dir.mkdir(mode=0o555)
    plugin = box.load()
    box.dir.chmod(0o755)
    assert run(plugin, "generate_profile")["status"] == "ok"
    assert box.script.read_bytes() == SCRIPT


def test_script_without_exec_bit_gets_it_back(box):
    """A profile that points at it would fail on every channel."""
    plugin = box.load()
    box.script.chmod(0o644)
    assert run(plugin, "generate_profile")["status"] == "ok"
    assert os.access(box.script, os.X_OK)


def test_every_error_is_raised(box):
    """Dispatcharr 0.25.0 shows a returned error as a green notification."""
    plugin = box.load()
    with pytest.raises(RuntimeError, match="Profile name must be"):
        run(plugin, "generate_profile", profile_name="no/slashes")
    with pytest.raises(RuntimeError, match="Unknown action"):
        run(plugin, "nope")
    run(plugin, "generate_profile")
    box.profiles[0].locked = True
    with pytest.raises(RuntimeError, match="locked"):
        run(plugin, "generate_profile")


# ---- the advice -----------------------------------------------------------

@not_root
def test_advice_when_the_folder_belongs_to_someone_else(box, caplog):
    box.dir.mkdir(mode=0o555)
    st = box.dir.stat()
    uid, gid = box.run_as_another_user()
    text = problem(box.load())
    assert "[Errno 13] Permission denied" in text
    assert f"runs as {uid}:{gid}" in text
    assert f"{box.dir} belongs to {st.st_uid}:{st.st_gid}" in text
    assert f"'docker exec -u root <container> chown -R {uid}:{gid} {box.dir}'" in text
    assert "ACL" in text                              # chown is not the only way out
    assert "Then reload the plugin." in text
    assert "no channel can use reservoarr" in text
    assert [r.levelname for r in caplog.records if text in r.getMessage()] == ["ERROR"]


@not_root
def test_advice_when_only_the_script_belongs_to_someone_else(box, monkeypatch):
    box.old_install(script_mode=0o555, dir_mode=0o555)
    real_stat = os.stat

    def roots_script(path, *a, **k):
        st = real_stat(path, *a, **k)
        return os.stat_result(st[:4] + (0, 0) + st[6:]) if path == str(box.script) else st
    monkeypatch.setattr(os, "stat", roots_script)
    text = problem(box.load())
    assert f"{box.script} belongs to 0:0" in text
    assert f"chown -R {os.getuid()}:{os.getgid()} {box.dir}'" in text


@not_root
def test_advice_when_it_is_already_ours(box):
    box.old_install(script_mode=0o555, dir_mode=0o555)
    text = problem(box.load())
    assert "[Errno 13] Permission denied" in text
    assert "docker exec" not in text
    assert "ACL" in text
    assert f"allow user {os.getuid()} to modify and execute files in {box.dir}" in text
    assert "Then reload the plugin." in text
    assert "keep running on the installed version, 6.9.0" in text


@not_root
def test_advice_when_the_folder_cannot_be_created(box, tmp_path):
    uid, gid = box.run_as_another_user()
    tmp_path.chmod(0o555)
    try:
        text = problem(box.load())
    finally:
        tmp_path.chmod(0o755)
    assert f"'docker exec -u root <container> install -d -o {uid} -g {gid} {box.dir}'" in text
    assert "chown" not in text
    assert "Then reload the plugin." in text


def test_advice_on_other_errors_is_the_error(box):
    with disk_full_after(len(SCRIPT) // 2):
        text = problem(box.load())
    assert os.strerror(errno.EFBIG) in text
    assert "docker exec" not in text
    assert "ACL" not in text
    assert "Then reload the plugin." in text


@not_root
def test_advice_when_the_packaged_script_is_unreadable(box, tmp_path):
    """A PermissionError, but not about /data/reservoarr."""
    box.cls.src_script = tmp_path / "packaged.py"
    box.cls.src_script.write_bytes(SCRIPT)
    box.cls.src_script.chmod(0)
    text = problem(box.load())
    assert "packaged.py" in text
    assert "docker exec" not in text
    assert "ACL" not in text


@not_root
def test_advice_without_a_known_installed_version(box):
    box.old_install(None, script_mode=0o555, dir_mode=0o555)
    assert "keep running on the installed version." in problem(box.load())
