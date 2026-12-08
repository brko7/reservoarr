"""reservoarr Dispatcharr plugin.

Installs `reservoarr.py` into /data/reservoarr/ on first load (and on upgrades),
then exposes a "Generate Stream Profile" action that creates a StreamProfile
row pointing at it. The script itself is stdlib-only Python and reads tuning
from environment variables; this plugin intentionally does NOT expose those
as plugin fields. Container environment variables do not reach the script
(Dispatcharr starts its workers through `su -`); they go in a stream profile
with command `/usr/bin/env`.
See https://github.com/brko7/reservoarr/blob/main/docs/TUNABLES.md.

If the script can't be installed the plugin still loads: an exception from
Plugin() leaves the user with "This plugin has no configurable settings" and the
reason only in the container log. What is wrong and how to fix it goes first on
the plugin page instead.
"""
from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import secrets
from pathlib import Path

from apps.plugins.models import PluginConfig
from core.models import StreamProfile

logger = logging.getLogger(__name__)


class Plugin:
    name = "reservoarr"
    version = "6.10.3"
    description = "Delay-buffer stream profile that absorbs IPTV CDN gaps so Plex Live TV stops dying"
    author = "brko7"
    help_url = "https://github.com/brko7/reservoarr"

    dst_dir = "/data/reservoarr"
    dst_script = dst_dir + "/reservoarr.py"

    plugin_dir = Path(__file__).resolve().parent
    src_script = plugin_dir / "reservoarr.py"

    plugin_key = plugin_dir.name.replace(" ", "_").lower()

    @staticmethod
    def _parse_version(s):
        if not s:
            return None
        try:
            return tuple(int(x) for x in s.strip().lstrip("v").split("."))
        except (ValueError, AttributeError):
            return None

    def __init__(self):
        try:
            self.context = PluginConfig.objects.get(key=self.plugin_key)
            self.settings = self.context.settings or {}
        except PluginConfig.DoesNotExist:
            self.context = None
            self.settings = {}

        install_problem = self._ensure_installed()
        if install_problem:
            logger.error("reservoarr.py %s could not be installed. %s", self.version, install_problem)

        self.fields = [
            {
                "id": "profile_name",
                "label": "Profile Name *",
                "type": "string",
                "default": "reservoarr",
                "description": "Name shown in Dispatcharr's Stream Profile picker.",
            },
            {
                "id": "set_as_default",
                "label": "Set as default Stream Profile",
                "type": "boolean",
                "default": False,
                "description": "Make this the instance-wide default after creation. "
                               "Leave off to set it manually per-channel.",
            },
            {
                "id": "next_steps",
                "label": "After you click Generate",
                "type": "info",
                "description": "1) A Stream Profile named 'reservoarr' appears in Settings → "
                               "Stream Profiles. 2) If you ticked 'Set as default' "
                               "above, every channel uses it automatically; otherwise assign "
                               "it per-channel under Channels → Edit. 3) Tune a channel in "
                               "your client and tail /data/scripts/logs/delaybuf.log — you "
                               "should see 'cushion=NNs(pcr)' climb to ~30s within ~60s. "
                               "Full walkthrough + troubleshooting at the GitHub link below.",
            },
            {
                "id": "tuning_note",
                "label": "Tuning",
                "type": "info",
                "description": "Defaults are production-validated and fit most providers. "
                               "To override (cushion target, watchdog thresholds, audio language, "
                               "TS-corruption detector arming, etc.), create a separate stream "
                               "profile with command /usr/bin/env and parameters "
                               "'RESV_X=value /data/reservoarr/reservoarr.py {streamUrl} {userAgent}'. "
                               "Variables set on the Dispatcharr container are NOT seen by the "
                               "script. Generate Stream Profile resets any profile of its name, so don't "
                               "edit that one. Full reference at the GitHub link.",
            },
        ]

        if install_problem:
            self.fields.insert(0, {
                "id": "install_problem",
                "label": f"Problem: reservoarr.py {self.version} could not be installed",
                "type": "info",
                "description": install_problem,
            })

        self.actions = [
            {
                "id": "generate_profile",
                "label": "Generate Stream Profile",
                "button_label": "Generate Stream Profile",
                "button_color": "green",
                "description": "Create the reservoarr Stream Profile (or update it if it exists).",
                "confirm": {
                    "required": True,
                    "title": "Create reservoarr Stream Profile?",
                    "message": "Refresh Dispatcharr in your browser after this completes for "
                               "the new profile to appear in the picker.",
                },
            },
            {
                "id": "reinstall",
                "label": "Reinstall script",
                "button_label": "Reinstall reservoarr.py",
                "button_color": "blue",
                "description": "Re-copy reservoarr.py into /data/reservoarr/ (useful after a "
                               "plugin update if the install step was skipped).",
            },
        ]

    def _read_installed_version(self):
        """Read the version stamped by the most recent _install() into
        <dst_dir>/.installed_version. None if missing or unparseable — the
        upgrade gate in _ensure_installed() treats that as "unknown: reinstall".
        (_install() is an idempotent copy, so reinstalling is always safe.
        Treating unknown as "no upgrade" wedged the auto-update path forever
        whenever the sentinel write had failed while the script existed —
        the sentinel write is suppress(OSError)-wrapped in _install().)"""
        sentinel = Path(self.dst_dir) / ".installed_version"
        try:
            return self._parse_version(sentinel.read_text().strip())
        except (OSError, UnicodeDecodeError):
            return None

    def _ensure_installed(self):
        """Install the script if it is missing, not executable or older than this
        plugin. Returns None, or what went wrong and how to fix it. Only OSError:
        a bug in here should still be loud."""
        try:
            packaged = self._parse_version(self.version)
            local = self._read_installed_version()
            if not self._script_usable() or (packaged is not None and (local is None or packaged > local)):
                self._install()
        except OSError as e:
            return self._install_advice(e)
        return None

    def _script_usable(self):
        return os.path.isfile(self.dst_script) and os.access(self.dst_script, os.X_OK)

    def _install(self):
        """Put the packaged script at dst_script, executable. Never depends on
        chmod: Linux allows it to the owner only, and some storage (ZFS with
        aclmode=restricted, network shares) to nobody."""
        code = Path(self.src_script).read_bytes()
        os.makedirs(self.dst_dir, exist_ok=True)
        try:
            self._swap_script(code)
        except OSError as e:
            # The folder allows no new file, the script can't be replaced (EBUSY: it
            # is a bind mount), or new files can't be executable here. The script
            # that is there may still be writable. Not for a full disk: writing in
            # place empties the old script first.
            if (e.errno not in (errno.EACCES, errno.EPERM, errno.EBUSY, errno.EROFS, errno.EXDEV)
                    or not os.access(self.dst_script, os.W_OK)):
                raise
            self._overwrite_script(code)
        with contextlib.suppress(OSError):
            (Path(self.dst_dir) / ".installed_version").write_text(self.version + "\n")

    def _swap_script(self, code):
        """Write a new file next to the script and rename it over. A channel that
        starts meanwhile gets the old script or the new one, and a copy that fails
        halfway costs nothing. The name is random because every Dispatcharr worker
        loads the plugin, possibly at the same time."""
        tmp = f"{self.dst_script}.{secrets.token_hex(4)}.tmp"
        try:
            # Created as 0755, so that it normally needs no chmod. Readable by every
            # user on purpose, see _make_executable().
            # codeql[py/overly-permissive-file]
            with open(tmp, "xb", opener=lambda path, flags: os.open(path, flags, 0o755)) as f:
                f.write(code)
            self._make_executable(tmp)
            os.replace(tmp, self.dst_script)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp)

    def _overwrite_script(self, code):
        script = Path(self.dst_script)
        old = script.read_bytes()
        if old != code:     # where the stamp can't be written this runs on every load
            try:
                script.write_bytes(code)
            except OSError:
                with contextlib.suppress(OSError):
                    script.write_bytes(old)
                raise
        self._make_executable(self.dst_script)

    @staticmethod
    def _make_executable(path):
        # Readable and executable by every user on purpose, writable only by the
        # owner. The script is public code with no secrets in it, and after a PUID
        # change the new user must still be able to run it, or every channel stops.
        with contextlib.suppress(OSError):
            # codeql[py/overly-permissive-file]
            os.chmod(path, 0o755)
        if not os.access(path, os.X_OK):
            raise PermissionError(errno.EACCES, "The file can't be made executable", path)

    def _install_advice(self, e):
        """What to tell the user about a failed install. One paragraph of plain
        text: the plugin page shows neither line breaks nor links."""
        uid, gid = os.getuid(), os.getgid()
        storage = (f"(a ZFS/TrueNAS ACL, a network share, a noexec mount): allow user {uid} to modify "
                   f"and execute files in {self.dst_dir} there. ")
        text = f"Copying reservoarr.py to {self.dst_dir} failed: {type(e).__name__}: {e}. "
        if not isinstance(e, PermissionError) or e.filename == str(self.src_script):
            text += "Fix that. "
        elif not os.path.isdir(self.dst_dir):
            text += (f"Dispatcharr runs as {uid}:{gid} and can't create {self.dst_dir}. Create it for that user, with "
                     f"the name of your Dispatcharr container: 'docker exec -u root <container> install -d -o {uid} -g {gid} {self.dst_dir}'. "
                     f"If that fails too, the storage itself refuses it {storage}")
        elif owner := self._other_owner():
            text += (f"Dispatcharr runs as {uid}:{gid}, but {owner}. Change that, with "
                     f"the name of your Dispatcharr container: 'docker exec -u root <container> chown -R {uid}:{gid} {self.dst_dir}'. "
                     f"If that fails or doesn't help, the storage itself refuses it {storage}")
        else:
            text += (f"{self.dst_dir} already belongs to the user Dispatcharr runs as ({uid}:{gid}), so "
                     f"the file permissions or the storage refuse it {storage}")
        text += "Then reload the plugin. "
        if self._script_usable():
            local = self._read_installed_version()
            version = ", " + ".".join(map(str, local)) if local else ""
            return text + f"Until then channels keep running on the installed version{version}."
        return text + "Until then no channel can use reservoarr."

    def _other_owner(self):
        """Says who owns the folder or the script, if either is not ours."""
        for path in (self.dst_dir, self.dst_script):
            with contextlib.suppress(OSError):
                st = os.stat(path)
                if st.st_uid != os.getuid():
                    return f"{path} belongs to {st.st_uid}:{st.st_gid}"
        return None

    @staticmethod
    def _valid_profile_name(name):
        return bool(name) and bool(re.match(r"^[\w .\-]{1,64}$", name))

    def _generate_profile(self):
        name = (self.settings.get("profile_name") or "reservoarr").strip()
        if not self._valid_profile_name(name):
            return {"status": "error",
                    "message": "Profile name must be 1-64 chars, letters/digits/space/.-_ only."}

        install_problem = self._ensure_installed()
        if install_problem and not self._script_usable():
            return {"status": "error", "message": install_problem}

        existing = StreamProfile.objects.filter(name__iexact=name).first()
        defaults = {
            "command": self.dst_script,
            "parameters": "{streamUrl} {userAgent}",
            "is_active": True,
            "locked": False,
        }
        if existing:
            if existing.locked:
                return {"status": "error",
                        "message": f"Profile '{name}' exists and is locked — pick a different name."}
            for k, v in defaults.items():
                setattr(existing, k, v)
            existing.save()
            profile = existing
            verb = "Updated"
        else:
            profile = StreamProfile(name=name, **defaults)
            profile.save()
            verb = "Created"

        msg = f"{verb} '{name}' profile (command={self.dst_script})"

        if self.settings.get("set_as_default"):
            try:
                from core.models import CoreSettings
                CoreSettings._update_group(
                    "stream_settings", "Stream Settings",
                    {"default_stream_profile": profile.id},
                )
                msg += "; set as default Stream Profile"
            except Exception as e:
                msg += f"; (could not set as default: {type(e).__name__}: {e})"

        msg += ". Refresh Dispatcharr in your browser to see the change."
        if install_problem:
            msg += f" But reservoarr.py {self.version} could not be installed. {install_problem}"
        return {"status": "ok", "message": msg}

    def _reinstall(self):
        try:
            self._install()
        except OSError as e:
            return {"status": "error", "message": self._install_advice(e)}
        return {"status": "ok",
                "message": f"Reinstalled reservoarr.py at {self.dst_script}. If this page shows an "
                           "install problem, reload the plugin to clear it."}

    def run(self, action: str, params: dict, context: dict):
        self.settings = context.get("settings", {}) or {}
        if action == "generate_profile":
            result = self._generate_profile()
        elif action == "reinstall":
            result = self._reinstall()
        else:
            result = {"status": "error", "message": f"Unknown action: {action}"}
        if result["status"] == "error":
            # Dispatcharr 0.25.0 shows a returned error as a green notification, an
            # exception as a red one. RuntimeError because newer versions pass it
            # through Celery as JSON, where an OSError loses its path.
            raise RuntimeError(result["message"])
        return result
