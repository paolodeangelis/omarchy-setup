from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TextIO

from omarchy_setup.progress import ProgressDisplay
from omarchy_setup.modules.theme import host_integration


THEME_NAME = "olio-su-silicio"
CARD_MARKER = "  // --- card ----------------------------------------------------------------"
UWSM_MARKER = "# Managed by omarchy-setup theme"
SUPPORTED_KEYBOARD_PANEL_SHA256 = {
    "96245f2da8d38baa0017caa285d596c485bd19a3a4d2cd1675bee9d84ffba42d",
    "c8b3b0fd52d8a79469675e925ff851e1dd0588eb1eeb90bd4df004a4c7d72a0a",
    "e8e0779598c9aaec0fb084a98c60178ab4fcfee87664a41e30f8e481684c4af9",
    "083480613764e8342c254cfab8a4efd7e882b835e3b3717292b96e79989fda82",
}
OMARCHY_45_KEYBOARD_PANEL_SHA256 = "e8e0779598c9aaec0fb084a98c60178ab4fcfee87664a41e30f8e481684c4af9"
OMARCHY_46_KEYBOARD_PANEL_SHA256 = "083480613764e8342c254cfab8a4efd7e882b835e3b3717292b96e79989fda82"
OMARCHY_46_ADAPTED_KEYBOARD_PANEL_SHA256 = "98eab9e6a905fff848b43828045fa71c7e4fa9b25b562083a11561029cd6c824"
ARTWORK_INFO_SHA256 = "ead346992d4f085ff23ceec05dbac359474e04b0db4c59144e986058f036d9d1"
SUPPORTED_PLUGIN_BAR_API_SHA256 = {
    "91964a42b92c58476a4f961df35148d4c94071344ef1a69eab1563d1496705a7",
    "182bed4f712c14f50adb78cea6e4d9634ec20d42c40d22fa5eb1d5e18f8f5675",
    "eaa6aee46400ffc2187e4f53f6e817045906a8083f0f57dd93585b8862c4558d",
}
SUPPORTED_STOCK_BAR_SHA256 = {
    "865998cec3114a395e130e1ff16f92486c3fad8da59400035b95c11522c2b235",
    "c6de96efd2f7f52fe64e83c580a37b80a9f209560a3d6d0012f3c77d472986dd",
}
SUPPORTED_POPUP_CARD_SHA256 = {
    "7138ab57505734e74084f8af1816206b3db0c6bc659f1f83a419638238b2d550",
    "24a11bede86198847a6b01df29a6a7ce4df500dc478e4bbfea18254c6e5d0d16",
}


class ThemeError(RuntimeError):
    """A user-facing theme compatibility or activation failure."""


def _validate_theme_toml(path: Path) -> None:
    try:
        tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ThemeError(f"invalid theme TOML {path}: {error}") from error


def _validate_background_metadata(backgrounds: Path) -> None:
    if not backgrounds.is_dir():
        raise ThemeError(f"theme backgrounds directory is missing: {backgrounds}")
    image_extensions = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
    images = {path.stem: path for path in backgrounds.iterdir() if path.suffix.lower() in image_extensions}
    metadata = {path.stem: path for path in backgrounds.glob("*.json")}
    if missing := sorted(images.keys() - metadata.keys()):
        raise ThemeError(f"background metadata is missing for: {', '.join(missing)}")
    if orphaned := sorted(metadata.keys() - images.keys()):
        raise ThemeError(f"background image is missing for metadata: {', '.join(orphaned)}")

    required = {
        "title", "artist", "date", "medium", "collection", "source_name",
        "source_url", "rights", "identification",
    }
    for path in sorted(metadata.values()):
        try:
            record = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as error:
            raise ThemeError(f"invalid background metadata {path}: {error}") from error
        if not isinstance(record, dict) or record.get("schema_version") != 1:
            raise ThemeError(f"background metadata {path} must use schema_version 1")
        missing = sorted(key for key in required if not isinstance(record.get(key), str) or not record[key].strip())
        if missing:
            raise ThemeError(f"background metadata {path} has empty fields: {', '.join(missing)}")
        if record["identification"] not in {"verified", "unverified"}:
            raise ThemeError(f"background metadata {path} has invalid identification status")


def _toml_literal(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise ThemeError(f"unsupported mode-specific theme value: {value!r}")


def _merge_toml_override(base: str, override: str) -> str:
    base_values = tomllib.loads(base)
    override_values = tomllib.loads(override)
    replacements: dict[tuple[str, str], object] = {}
    for section, values in override_values.items():
        if not isinstance(values, dict) or not isinstance(base_values.get(section), dict):
            raise ThemeError(f"unknown shell theme section in mode override: {section}")
        for key, value in values.items():
            if key not in base_values[section]:
                raise ThemeError(f"unknown shell theme key in mode override: {section}.{key}")
            replacements[(section, key)] = value

    lines = base.splitlines()
    section = ""
    replaced: set[tuple[str, str]] = set()
    for index, line in enumerate(lines):
        section_match = re.match(r"^\s*\[([A-Za-z0-9_-]+)\]\s*$", line)
        if section_match:
            section = section_match.group(1)
            continue
        key_match = re.match(r"^(\s*)([A-Za-z0-9_-]+)\s*=", line)
        if not key_match:
            continue
        pair = (section, key_match.group(2))
        if pair in replacements:
            lines[index] = f"{key_match.group(1)}{pair[1]} = {_toml_literal(replacements[pair])}"
            replaced.add(pair)

    missing = sorted(set(replacements) - replaced)
    if missing:
        names = ", ".join(f"{section}.{key}" for section, key in missing)
        raise ThemeError(f"shell theme override keys were not found in source text: {names}")
    merged = "\n".join(lines) + "\n"
    tomllib.loads(merged)
    return merged


def _resolve_palette_references(shell: str, colors: str) -> str:
    """Resolve quoted ``palette.<key>`` values from the native colors.toml."""
    palette = tomllib.loads(colors)
    pattern = re.compile(
        r'^(?P<prefix>\s*[A-Za-z0-9_-]+\s*=\s*)["\']palette\.(?P<key>[A-Za-z0-9_-]+)["\']'
        r'(?P<suffix>\s*(?:#.*)?)$',
        re.MULTILINE,
    )

    def replace(match: re.Match[str]) -> str:
        key = match.group("key")
        value = palette.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?", value):
            raise ThemeError(f"unknown or non-color palette reference in shell theme: palette.{key}")
        return f'{match.group("prefix")}{json.dumps(value)}{match.group("suffix")}'

    rendered = pattern.sub(replace, shell)
    unresolved = re.findall(r'["\']palette\.([A-Za-z0-9_-]+)["\']', rendered)
    if unresolved:
        raise ThemeError(f"unresolved palette reference in shell theme: palette.{unresolved[0]}")
    tomllib.loads(rendered)
    return rendered


@dataclass(frozen=True)
class ThemePaths:
    repo_root: Path
    state_root: Path
    home: Path
    system_omarchy: Path = Path("/usr/share/omarchy")

    @classmethod
    def for_user(cls) -> "ThemePaths":
        configured_root = os.environ.get("OMARCHY_SETUP_ROOT")
        repo_root = (
            Path(configured_root).resolve()
            if configured_root
            else Path(__file__).resolve().parents[4]
        )
        state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
        return cls(repo_root, state_home / "omarchy-setup", Path.home())

    @property
    def theme_root(self) -> Path:
        return self.state_root / "themes" / THEME_NAME

    @property
    def overlay_root(self) -> Path:
        return self.theme_root / "omarchy"

    @property
    def overlay_shell(self) -> Path:
        return self.overlay_root / "shell"

    @property
    def state_file(self) -> Path:
        return self.theme_root / "state.json"

    @property
    def uv(self) -> Path:
        return self.state_root / "bin" / "uv"

    @property
    def keyboard_panel_template(self) -> Path:
        return self.repo_root / "themes" / THEME_NAME / "shell" / "KeyboardPanel.qml"

    @property
    def launcher_template(self) -> Path:
        return self.repo_root / "themes" / THEME_NAME / "bin" / "omarchy-launch-shell"

    @property
    def theme_assets(self) -> Path:
        return self.repo_root / "themes" / THEME_NAME / "omarchy-theme"

    @property
    def rendered_theme_assets(self) -> Path:
        return self.theme_root / "rendered-theme"

    @property
    def rendered_bar_plugin(self) -> Path:
        return self.theme_root / "rendered-bar"

    @property
    def bar_plugin_source(self) -> Path:
        return self.repo_root / "themes" / THEME_NAME / "plugins" / "olio.bar"

    @property
    def user_theme(self) -> Path:
        return self.home / ".config" / "omarchy" / "themes" / THEME_NAME

    @property
    def user_bar_plugin(self) -> Path:
        return self.home / ".config" / "omarchy" / "plugins" / "olio.bar"

    @property
    def user_bar_config(self) -> Path:
        return self.home / ".config" / "omarchy" / "olio-bar.toml"

    @property
    def legacy_user_bar_plugin(self) -> Path:
        return self.home / ".config" / "omarchy" / "plugins" / "paolo.bar"

    @property
    def bar_config(self) -> Path:
        return self.bar_plugin_source / "bar.toml"

    @property
    def shell_config(self) -> Path:
        return self.home / ".config" / "omarchy" / "shell.json"

    @property
    def current_theme_name(self) -> Path:
        return self.home / ".local" / "state" / "omarchy" / "current" / "theme.name"

    @property
    def current_theme(self) -> Path:
        return self.home / ".local" / "state" / "omarchy" / "current" / "theme"

    @property
    def current_background(self) -> Path:
        return self.home / ".local" / "state" / "omarchy" / "current" / "background"

    @property
    def backups_root(self) -> Path:
        return self.theme_root / "backups"

    @property
    def hypr_looknfeel_source(self) -> Path:
        return self.repo_root / "dotfiles" / "hypr" / "looknfeel.lua"

    @property
    def user_hypr_looknfeel(self) -> Path:
        return self.home / ".config" / "hypr" / "looknfeel.lua"

    @property
    def blobs_source(self) -> Path:
        return self.repo_root / "vendor" / "caelestia-blobs"

    @property
    def uwsm_override(self) -> Path:
        return self.home / ".config" / "uwsm" / "env.d" / "90-omarchy-setup-theme"

    @property
    def post_update_hook(self) -> Path:
        return self.repo_root / "themes" / THEME_NAME / "hooks" / "refresh-overlay.hook"


class ThemeBackend(Protocol):
    def build_blobs(self, paths: ThemePaths, destination: Path) -> None: ...

    def validate_overlay(self, overlay_shell: Path) -> None: ...

    def switch_shell(self, target_root: Path, previous_root: Path) -> None: ...

    def restart_shell(self, target_root: Path) -> None: ...

    def active_omarchy_path(self) -> Path | None: ...

    def validate_bar_plugin(self, source: Path) -> None: ...

    def set_theme(self, name: str, *, preserve_background: bool = False) -> None: ...

    def validate_hyprland(self) -> None: ...

    def install_post_update_hook(self, source: Path) -> None: ...


def _run(command: tuple[str, ...], *, environment: dict[str, str] | None = None) -> str:
    try:
        result = subprocess.run(
            command,
            check=True,
            text=True,
            capture_output=True,
            env=environment,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            details = (error.stderr or error.stdout or "command failed").strip().splitlines()
            message = details[-1] if details else "command failed"
        else:
            message = str(error)
        raise ThemeError(f"{' '.join(command)}: {message}") from error
    return result.stdout.strip()


class OmarchyThemeBackend:
    @staticmethod
    def _ensure_blob_build_dependencies() -> None:
        package = "qt6-shadertools"
        installed = subprocess.run(
            ("pacman", "-Q", package), text=True, capture_output=True, check=False
        )
        if installed.returncode == 0:
            return

        repositories = subprocess.run(
            ("pacman", "-Sl", "core"), text=True, capture_output=True, check=False
        )
        try:
            # ShaderTools is a build-time dependency and can be dropped by
            # upstream package transitions. Reacquire it through Omarchy's
            # supported package helper before rebuilding the optional module.
            if repositories.returncode == 0 and repositories.stdout.strip():
                subprocess.run(("omarchy", "pkg", "add", package), check=True)
            else:
                subprocess.run(
                    ("omarchy-update-pacman", "-Sy", "--noconfirm", "--needed", "--", package),
                    check=True,
                )
        except (OSError, subprocess.CalledProcessError) as error:
            raise ThemeError(
                f"could not install required theme build dependency {package}"
            ) from error

        installed = subprocess.run(
            ("pacman", "-Q", package), text=True, capture_output=True, check=False
        )
        if installed.returncode != 0:
            raise ThemeError(
                f"Omarchy package helper returned without installing {package}"
            )

    def build_blobs(self, paths: ThemePaths, destination: Path) -> None:
        if not paths.uv.is_file():
            raise ThemeError("uv is not initialized; run 'omarchy-setup init' first")
        if not paths.blobs_source.joinpath("CMakeLists.txt").is_file():
            raise ThemeError(f"missing vendored Caelestia Blobs source: {paths.blobs_source}")

        self._ensure_blob_build_dependencies()
        paths.theme_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="blobs-build-", dir=paths.theme_root) as temporary:
            build = Path(temporary) / "build"
            environment = os.environ.copy()
            environment.update(
                {
                    "UV_CACHE_DIR": str(paths.state_root / "uv-cache"),
                    "UV_TOOL_DIR": str(paths.state_root / "uv-tools"),
                    "UV_TOOL_BIN_DIR": str(paths.state_root / "uv-tool-bin"),
                }
            )
            base = (str(paths.uv), "tool", "run", "cmake")
            _run(
                base
                + (
                    "-S",
                    str(paths.blobs_source),
                    "-B",
                    str(build),
                    "-G",
                    "Unix Makefiles",
                    "-DCMAKE_BUILD_TYPE=Release",
                ),
                environment=environment,
            )
            _run(base + ("--build", str(build), "--parallel", "4"), environment=environment)
            module = build / "qml" / "Caelestia" / "Blobs"
            if not module.joinpath("libcaelestia-blobsplugin.so").is_file():
                raise ThemeError("Caelestia Blobs build did not produce its QML plugin")
            shutil.copytree(module, destination)

    def validate_overlay(self, overlay_shell: Path) -> None:
        keyboard_panel = overlay_shell / "Ui" / "KeyboardPanel.qml"
        qmllint = Path("/usr/lib/qt6/bin/qmllint")
        if not qmllint.is_file():
            raise ThemeError("Qt qmllint is unavailable")
        # Qt 6.12.1 can reject QML that 6.12.0 and the live shell accept. Keep
        # linting, but let only the exact reviewed files proceed to VM runtime validation.
        try:
            _run((str(qmllint), "-I", str(overlay_shell), str(keyboard_panel)))
        except ThemeError:
            if _digest(keyboard_panel) != OMARCHY_46_ADAPTED_KEYBOARD_PANEL_SHA256:
                raise
        artwork = overlay_shell / "services" / "ArtworkInfo.qml"
        try:
            _run((str(qmllint), "-I", str(overlay_shell), str(artwork)))
        except ThemeError:
            if _digest(artwork) != ARTWORK_INFO_SHA256:
                raise
        plugin = overlay_shell / "Caelestia" / "Blobs" / "libcaelestia-blobsplugin.so"
        dependencies = _run(("ldd", str(plugin)))
        if "not found" in dependencies:
            raise ThemeError("Caelestia Blobs has unresolved shared-library dependencies")

    def validate_bar_plugin(self, source: Path) -> None:
        _run(("omarchy", "plugin", "validate", str(source)))

    def set_theme(self, name: str, *, preserve_background: bool = False) -> None:
        environment = os.environ.copy()
        if preserve_background:
            environment["OMARCHY_THEME_SKIP_BACKGROUND"] = "1"
        _run(("omarchy", "theme", "set", name), environment=environment)

    def validate_hyprland(self) -> None:
        _run(("hyprctl", "reload"))
        errors = _run(("hyprctl", "configerrors"))
        if errors:
            raise ThemeError(f"Hyprland configuration errors:\n{errors}")

    def install_post_update_hook(self, source: Path) -> None:
        _run(("omarchy", "hook", "install", "post-update", str(source)))

    @staticmethod
    def _set_environment(target_root: Path) -> None:
        shell = target_root / "shell"
        current_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin")
        target_bin = str(target_root / "bin")
        entries = [entry for entry in current_path.split(":") if entry and entry != target_bin]
        path = ":".join([target_bin, *entries])
        _run(
            (
                "systemctl",
                "--user",
                "set-environment",
                f"OMARCHY_PATH={target_root}",
                f"QML2_IMPORT_PATH={shell}",
                f"PATH={path}",
            )
        )
        # Current Omarchy uses Hyprland's Lua environment API.  `keyword env`
        # is rejected by the non-legacy parser and, more importantly, does not
        # update the environment inherited by keybind dispatchers.  Keep the
        # legacy command as a fallback for older Omarchy releases.
        env_code = "; ".join(
            f"hl.env({json.dumps(name)}, {json.dumps(value)})"
            for name, value in (("OMARCHY_PATH", str(target_root)), ("QML2_IMPORT_PATH", str(shell)), ("PATH", path))
        )
        try:
            _run(("hyprctl", "eval", env_code))
        except ThemeError:
            _run(("hyprctl", "keyword", "env", f"OMARCHY_PATH,{target_root}"))
            _run(("hyprctl", "keyword", "env", f"QML2_IMPORT_PATH,{shell}"))
            _run(("hyprctl", "keyword", "env", f"PATH,{path}"))

    @staticmethod
    def _kill_shell(root: Path) -> None:
        subprocess.run(
            ("quickshell", "kill", "-p", str(root / "shell"), "--any-display"),
            text=True,
            capture_output=True,
            check=False,
        )
        marker = f"Config path: {root / 'shell' / 'shell.qml'}"
        for _ in range(50):
            instances = subprocess.run(
                ("quickshell", "list", "--all"),
                text=True,
                capture_output=True,
                check=False,
            )
            if marker not in instances.stdout:
                return
            time.sleep(0.1)
        raise ThemeError(f"Omarchy shell did not stop: {root}")

    @staticmethod
    def _launch_shell(target_root: Path) -> None:
        shell = target_root / "shell"
        launcher = "/usr/share/omarchy/bin/omarchy-launch-shell"
        command = (
            f"env OMARCHY_PATH={shlex.quote(str(target_root))} "
            f"QML2_IMPORT_PATH={shlex.quote(str(shell))} {launcher}"
        )
        _run(("hyprctl", "dispatch", f"hl.dsp.exec_cmd({json.dumps(command)})"))

        environment = os.environ.copy()
        environment["OMARCHY_PATH"] = str(target_root)
        environment["QML2_IMPORT_PATH"] = str(shell)
        last_error: ThemeError | None = None
        for _ in range(50):
            try:
                _run(("omarchy-shell", "shell", "ping"), environment=environment)
                return
            except ThemeError as error:
                last_error = error
                time.sleep(0.1)
        raise last_error or ThemeError("Omarchy shell did not become ready")

    def switch_shell(self, target_root: Path, previous_root: Path) -> None:
        try:
            self._kill_shell(previous_root)
            self._kill_shell(target_root)
            self._set_environment(target_root)
            self._launch_shell(target_root)
        except ThemeError:
            self._set_environment(previous_root)
            self._kill_shell(target_root)
            self._kill_shell(previous_root)
            try:
                self._launch_shell(previous_root)
            except ThemeError:
                pass
            raise

    def restart_shell(self, target_root: Path) -> None:
        # Theme IPC updates do not reliably refresh colors already captured by
        # long-lived bar objects. Recreate the shell after an effective theme
        # change so the bar and newly opened panels use one configuration
        # generation.
        self.switch_shell(target_root, target_root)

    def active_omarchy_path(self) -> Path | None:
        try:
            output = _run(("quickshell", "list", "--all"))
            matches = re.findall(r"^\s*Config path:\s*(.+?)/shell/shell\.qml\s*$", output, re.MULTILINE)
            if matches:
                return Path(matches[-1])
        except ThemeError:
            pass
        try:
            output = _run(("systemctl", "--user", "show-environment"))
        except ThemeError:
            return None
        for line in output.splitlines():
            if line.startswith("OMARCHY_PATH="):
                return Path(line.partition("=")[2])
        return None


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    if not root.is_dir():
        return ""
    for path in sorted((path for path in root.rglob("*") if path.is_file()), key=lambda value: str(value)):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _render_theme_assets(paths: ThemePaths, style: str) -> None:
    paths.theme_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="theme-render-", dir=paths.theme_root) as temporary:
        staged = Path(temporary) / "theme"
        shutil.copytree(paths.theme_assets, staged)
        rendered_shell = _resolve_palette_references(
            (paths.theme_assets / "shell.toml").read_text(),
            (paths.theme_assets / "colors.toml").read_text(),
        )
        if style == "fixed":
            override = paths.theme_assets / "shell-fixed.toml"
            if not override.is_file():
                raise ThemeError(f"fixed shell theme override is missing: {override}")
            rendered_shell = _merge_toml_override(rendered_shell, override.read_text())
        (staged / "shell.toml").write_text(rendered_shell)

        rendered = paths.rendered_theme_assets
        previous = rendered.with_name(rendered.name + ".previous")
        if previous.exists():
            shutil.rmtree(previous)
        if rendered.exists():
            rendered.rename(previous)
        try:
            staged.rename(rendered)
        except Exception:
            if previous.exists():
                previous.rename(rendered)
            raise
        if previous.exists():
            shutil.rmtree(previous)


@dataclass(frozen=True)
class ManagedLinkChange:
    target: Path
    backup: Path | None


def _ensure_managed_link(source: Path, target: Path, backups_root: Path) -> ManagedLinkChange | None:
    if not source.exists():
        raise ThemeError(f"managed source is missing: {source}")
    if target.is_symlink() and target.resolve() == source.resolve():
        return None

    target.parent.mkdir(parents=True, exist_ok=True)
    backups_root.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if target.exists() or target.is_symlink():
        backup = backups_root / f"{target.name}.{time.time_ns()}"
        shutil.move(str(target), str(backup))
    try:
        target.symlink_to(source.resolve(), target_is_directory=source.is_dir())
    except OSError as error:
        if backup is not None and backup.exists():
            shutil.move(str(backup), str(target))
        raise ThemeError(f"could not link {target} to {source}: {error}") from error
    return ManagedLinkChange(target, backup)


def _rollback_managed_link(change: ManagedLinkChange) -> None:
    if change.target.is_symlink():
        change.target.unlink()
    if change.backup is not None and change.backup.exists():
        shutil.move(str(change.backup), str(change.target))


def _configure_bar(paths: ThemePaths, style: str) -> bytes | None:
    previous = paths.shell_config.read_bytes() if paths.shell_config.is_file() else None
    try:
        config = json.loads(previous.decode() if previous is not None else "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ThemeError(f"invalid Omarchy shell configuration: {paths.shell_config}") from error
    if not isinstance(config, dict):
        raise ThemeError(f"Omarchy shell configuration must be an object: {paths.shell_config}")
    bar = config.setdefault("bar", {})
    if not isinstance(bar, dict):
        raise ThemeError("Omarchy shell 'bar' configuration must be an object")
    bar["id"] = "omarchy.bar"
    bar["position"] = "top"
    bar["style"] = style
    bar["transparent"] = False
    bar["centerAnchor"] = "omarchy.clock"
    # Translate the old anchored group into current Omarchy native sections.
    layout = bar.get("layout", {})
    center = layout.get("center", [])
    for index, entry in enumerate(center):
        if (entry.get("id") if isinstance(entry, dict) else entry) == "omarchy.clock":
            layout["centerBegin"] = layout.get("centerBegin", []) + center[:index]
            layout["centerEnd"] = center[index + 1:] + layout.get("centerEnd", [])
            layout["center"] = [entry]
            break
    content = json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    if previous is not None and previous.decode() == content:
        return previous
    _write_atomic(paths.shell_config, content)
    return previous


def _configure_stock_bar(paths: ThemePaths) -> bytes | None:
    previous = paths.shell_config.read_bytes() if paths.shell_config.is_file() else None
    try:
        config = json.loads(previous.decode() if previous is not None else "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ThemeError(f"invalid Omarchy shell configuration: {paths.shell_config}") from error
    if not isinstance(config, dict):
        raise ThemeError(f"Omarchy shell configuration must be an object: {paths.shell_config}")
    bar = config.setdefault("bar", {})
    if not isinstance(bar, dict):
        raise ThemeError("Omarchy shell 'bar' configuration must be an object")
    bar["id"] = "omarchy.bar"
    bar.pop("style", None)
    content = json.dumps(config, indent=2, ensure_ascii=False) + "\n"
    if previous is None or previous.decode() != content:
        _write_atomic(paths.shell_config, content)
    return previous


def _restore_file(path: Path, previous: bytes | None) -> None:
    if previous is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".rollback")
    temporary.write_bytes(previous)
    os.replace(temporary, path)


def _overlay_input_digest(paths: ThemePaths) -> str:
    digest = hashlib.sha256()
    inputs = [Path(__file__), Path(host_integration.__file__), paths.launcher_template]
    inputs.extend(path for path in paths.keyboard_panel_template.parent.iterdir() if path.is_file())
    inputs.extend(path for path in paths.blobs_source.rglob("*") if path.is_file())
    for path in sorted(inputs, key=lambda value: str(value)):
        digest.update(str(path.relative_to(paths.repo_root) if path.is_relative_to(paths.repo_root) else path).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".next")
    temporary.write_text(content)
    os.replace(temporary, path)


def _adapt_45_keyboard_panel(source: str) -> str:
    replacements = {
        "import QtQuick\n": "import QtQuick\nimport Caelestia.Blobs\n",
        "  property int gap: Style.gapsOut  // distance between bar edge and panel\n": (
            "  property int gap: bar && bar.barMargins && bar.barMargins.floating === true\n"
            "    ? Math.max(0, Number(bar.barMargins.popupGap) || 0)\n"
            "    : Math.max(6, Style.gapsOut)  // distance between bar edge and panel\n"
        ),
        "  property bool focusPrimed: false\n": (
            "  property bool focusPrimed: false\n"
            "  readonly property var barMargins: bar && bar.barMargins !== undefined\n"
            "    ? bar.barMargins : ({ top: 0, right: 0, bottom: 0, left: 0 })\n"
            "  readonly property bool liquidEnabled: barPos === \"top\"\n"
            "    && barMargins.floating !== true\n"
            "    && barMargins.top === 0 && barMargins.right === 0\n"
            "    && barMargins.bottom === 0 && barMargins.left === 0\n"
        ),
        "  readonly property real barThickness: !bar ? 0\n"
        "    : (typeof bar.barSizeFor === \"function\" && screen ? bar.barSizeFor(screen.name) : bar.barSize)\n": (
            "  readonly property real barThickness: !bar ? 0\n"
            "    : (typeof bar.barSizeFor === \"function\" && screen ? bar.barSizeFor(screen.name) : bar.barSize)\n"
            "  readonly property real barEdgeMargin: Number(barMargins[barPos]) || 0\n"
        ),
        "  readonly property real _barStripSize: bar ? barThickness + gap : 0\n": (
            "  readonly property real _barStripSize: bar ? barEdgeMargin + barThickness + gap : 0\n"
        ),
        "? Math.max(120, screenW - ((barPos === \"left\" || barPos === \"right\") ? barThickness + gap + margin : margin * 2))": (
            "? Math.max(120, screenW - ((barPos === \"left\" || barPos === \"right\") ? barEdgeMargin + barThickness + gap + margin : margin * 2))"
        ),
        "? Math.max(120, screenH - ((barPos === \"top\" || barPos === \"bottom\") ? barThickness + gap + margin : margin * 2))": (
            "? Math.max(120, screenH - ((barPos === \"top\" || barPos === \"bottom\") ? barEdgeMargin + barThickness + gap + margin : margin * 2))"
        ),
        "screenH - barThickness - drawnHeight - gap": "screenH - barEdgeMargin - barThickness - drawnHeight - gap",
        "barPos === \"left\" ? barThickness + gap : screenW - barThickness - contentWidth - gap": (
            "barPos === \"left\" ? barEdgeMargin + barThickness + gap : screenW - barEdgeMargin - barThickness - contentWidth - gap"
        ),
        "      x = barThickness + gap\n": "      x = barEdgeMargin + barThickness + gap\n",
        "      x = screenW - barThickness - contentWidth - gap\n": (
            "      x = screenW - barEdgeMargin - barThickness - contentWidth - gap\n"
        ),
        "      y = barThickness + gap\n": "      y = barEdgeMargin + barThickness + gap\n",
        "    color: Commons.Color.popups.background\n": (
            "    color: root.liquidEnabled ? \"transparent\" : Commons.Color.popups.background\n"
        ),
        "  BorderSurface {\n    id: card\n": (
            "  Item {\n"
            "    id: liquidViewport\n"
            "    x: 0; y: root.barEdgeMargin + root.barThickness\n"
            "    width: root.screenW; height: Math.max(0, root.screenH - y)\n"
            "    clip: true\n\n"
            "    BlobGroup {\n"
            "      id: liquidGroup\n"
            "      color: Commons.Color.popups.background\n"
            "      smoothing: Math.max(28, Style.cornerRadius * 2)\n"
            "      cornerFill: true\n"
            "    }\n\n"
            "    BlobRect {\n"
            "      x: 0; y: -root.barThickness; width: root.screenW; height: root.barThickness\n"
            "      group: root.liquidEnabled ? liquidGroup : null\n"
            "      radius: 0\n"
            "      visible: root.liquidEnabled && card.opacity > 0\n"
            "    }\n\n"
            "    BlobRect {\n"
            "      x: card.x; y: card.y - liquidViewport.y; width: card.width; height: card.height\n"
            "      group: root.liquidEnabled ? liquidGroup : null\n"
            "      radius: Style.cornerRadius\n"
            "      visible: root.liquidEnabled && card.opacity > 0\n"
            "    }\n"
            "  }\n\n"
            "  BorderSurface {\n    id: card\n"
        ),
    }
    expected_counts = {"screenH - barThickness - drawnHeight - gap": 2}
    for marker, replacement in replacements.items():
        expected = expected_counts.get(marker, 1)
        if source.count(marker) != expected:
            raise ThemeError("installed Omarchy KeyboardPanel has no validated liquid marker")
        source = source.replace(marker, replacement, expected)
    return source


def _install_liquid_ui(paths: ThemePaths, source: Path, ui_directory: Path) -> None:
    digest = _digest(source)
    if digest not in SUPPORTED_KEYBOARD_PANEL_SHA256:
        raise ThemeError(
            "installed KeyboardPanel is not a validated Omarchy version; "
            "restore stock or update the omarchy-setup compatibility template"
        )
    target_panel = ui_directory / "KeyboardPanel.qml"
    if digest in {OMARCHY_45_KEYBOARD_PANEL_SHA256, OMARCHY_46_KEYBOARD_PANEL_SHA256}:
        target_panel.write_text(_adapt_45_keyboard_panel(source.read_text()))
        popup_card = ui_directory / "PopupCard.qml"
        if _digest(popup_card) not in SUPPORTED_POPUP_CARD_SHA256:
            raise ThemeError("installed PopupCard is not a validated Omarchy version")
        popup_text = popup_card.read_text()
        marker = '    : (typeof bar.barSizeFor === "function" && popupScreen ? bar.barSizeFor(popupScreen.name) : bar.barSize)\n'
        if marker in popup_text:
            popup_card.write_text(
                popup_text.replace(
                    marker,
                    '    : Number(typeof bar.barSizeFor === "function" && popupScreen ? bar.barSizeFor(popupScreen.name) : bar.barSize) || 0\n',
                    1,
                )
            )
    else:
        if not paths.keyboard_panel_template.is_file():
            raise ThemeError("liquid KeyboardPanel template is missing")
        shutil.copy2(paths.keyboard_panel_template, target_panel)

    plugin_api = ui_directory / "PluginBarApi.qml"
    plugin_api_text = plugin_api.read_text()
    if "property var barMargins:" not in plugin_api_text:
        if _digest(plugin_api) not in SUPPORTED_PLUGIN_BAR_API_SHA256:
            raise ThemeError("installed PluginBarApi is not a validated Omarchy version")
        marker = "  property int barSize: 0\n"
        if marker not in plugin_api_text:
            raise ThemeError("installed PluginBarApi has no barSize compatibility marker")
        plugin_api.write_text(
            plugin_api_text.replace(
                marker,
                marker + "  property var barMargins: ({ top: 0, right: 0, bottom: 0, left: 0 })\n",
                1,
            )
        )
        plugin_api_text = plugin_api.read_text()
    if "function reportPopoutGeometry(" not in plugin_api_text:
        markers = {
            "  property var _releasePopout: null\n": (
                "  property var _releasePopout: null\n"
                "  property var _reportPopoutGeometry: null\n"
                "  property var _popoutTransitionFor: null\n"
            ),
            "  function switchPanelFrom(owner, direction) {\n": (
                "  function reportPopoutGeometry(owner, geometry) {\n"
                "    if (_reportPopoutGeometry) _reportPopoutGeometry(owner, geometry)\n"
                "  }\n\n"
                "  function popoutTransitionFor(screenName) {\n"
                "    return _popoutTransitionFor ? _popoutTransitionFor(String(screenName || \"\")) : null\n"
                "  }\n\n"
                "  function switchPanelFrom(owner, direction) {\n"
            ),
        }
        for marker, replacement in markers.items():
            if plugin_api_text.count(marker) != 1:
                raise ThemeError("installed PluginBarApi has no popup transition compatibility marker")
            plugin_api_text = plugin_api_text.replace(marker, replacement, 1)
        plugin_api.write_text(plugin_api_text)


def _build_overlay(paths: ThemePaths, backend: ThemeBackend, staging: Path) -> str:
    system_shell = paths.system_omarchy / "shell"
    source_panel = system_shell / "Ui" / "KeyboardPanel.qml"
    if not source_panel.is_file():
        raise ThemeError(f"Omarchy KeyboardPanel not found: {source_panel}")
    staging.mkdir(parents=True)
    for child in paths.system_omarchy.iterdir():
        if child.name == "shell":
            continue
        if child.name == "bin":
            overlay_bin = staging / "bin"
            overlay_bin.mkdir()
            for command in child.iterdir():
                if command.name in {"omarchy-update", "omarchy-version"}:
                    # The shell overlay is not an Omarchy development checkout.
                    # System maintenance and version detection belong to the
                    # installed distribution, including their child helpers.
                    wrapper = overlay_bin / command.name
                    metadata = "\n".join(
                        line for line in command.read_text().splitlines()
                        if line.startswith("# omarchy:")
                    )
                    wrapper.write_text(
                        "#!/bin/bash\n" + metadata + "\n"
                        f"export OMARCHY_PATH={shlex.quote(str(paths.system_omarchy))}\n"
                        'export PATH="$OMARCHY_PATH/bin:$PATH"\n'
                        f'exec {shlex.quote(str(command))} "$@"\n'
                    )
                    wrapper.chmod(0o755)
                elif command.name != "omarchy-launch-shell":
                    (overlay_bin / command.name).symlink_to(command)
            if not paths.launcher_template.is_file():
                raise ThemeError(f"overlay launcher template not found: {paths.launcher_template}")
            launcher = overlay_bin / "omarchy-launch-shell"
            shutil.copy2(paths.launcher_template, launcher)
            launcher.chmod(0o755)
        else:
            (staging / child.name).symlink_to(child, target_is_directory=child.is_dir())
    shutil.copytree(system_shell, staging / "shell")
    stock_bar = staging / "shell" / "plugins" / "bar" / "Bar.qml"
    if _digest(stock_bar) not in SUPPORTED_STOCK_BAR_SHA256:
        raise ThemeError("installed Omarchy bar is not a validated release")
    stock_bar.write_text(_adapt_stock_bar(stock_bar.read_text()))
    _install_liquid_ui(paths, source_panel, staging / "shell" / "Ui")
    try:
        host_integration.install(staging / "shell", paths.keyboard_panel_template.parent)
    except ValueError as error:
        raise ThemeError(str(error)) from error
    module = staging / "shell" / "Caelestia" / "Blobs"
    module.parent.mkdir(parents=True, exist_ok=True)
    backend.build_blobs(paths, module)
    backend.validate_overlay(staging / "shell")
    return _digest(source_panel)


def _managed_override(paths: ThemePaths) -> str:
    return (
        f"{UWSM_MARKER}\n"
        f"export OMARCHY_PATH={json.dumps(str(paths.overlay_root))}\n"
        f"export QML2_IMPORT_PATH={json.dumps(str(paths.overlay_shell))}\n"
        'export PATH="$OMARCHY_PATH/bin:$PATH"\n'
    )


def _check_override(paths: ThemePaths) -> None:
    if not paths.uwsm_override.exists():
        return
    content = paths.uwsm_override.read_text()
    # UWSM may recreate a removed environment fragment as an empty no-op file.
    # The filename is private to this module, so an empty placeholder is safe
    # to reclaim; non-empty foreign content remains protected.
    if content and not content.startswith(UWSM_MARKER):
        raise ThemeError(f"refusing to replace unrelated UWSM file: {paths.uwsm_override}")


def apply_theme(paths: ThemePaths, backend: ThemeBackend) -> str:
    _check_override(paths)
    try:
        host_integration.validate_sources(paths.system_omarchy / "shell")
    except ValueError as error:
        raise ThemeError(str(error)) from error
    source_panel = paths.system_omarchy / "shell" / "Ui" / "KeyboardPanel.qml"
    source_digest = _digest(source_panel) if source_panel.is_file() else ""
    overlay_input_digest = _overlay_input_digest(paths)
    if paths.state_file.is_file() and paths.overlay_shell.is_dir():
        state = json.loads(paths.state_file.read_text())
        if (
            state.get("active") is True
            and state.get("source_keyboard_panel_sha256") == source_digest
            and state.get("overlay_input_sha256") == overlay_input_digest
            and paths.uwsm_override.is_file()
            and paths.uwsm_override.read_text() == _managed_override(paths)
            and backend.active_omarchy_path() == paths.overlay_root
        ):
            backend.validate_overlay(paths.overlay_shell)
            return "already applied"

    paths.theme_root.mkdir(parents=True, exist_ok=True)
    staging = paths.theme_root / "omarchy.next"
    previous = paths.theme_root / "omarchy.previous"
    shutil.rmtree(staging, ignore_errors=True)
    built_digest = _build_overlay(paths, backend, staging)

    if previous.exists():
        shutil.rmtree(previous)
    if paths.overlay_root.exists():
        os.replace(paths.overlay_root, previous)
    os.replace(staging, paths.overlay_root)
    _write_atomic(paths.uwsm_override, _managed_override(paths))

    try:
        backend.switch_shell(paths.overlay_root, paths.system_omarchy)
    except ThemeError:
        paths.uwsm_override.unlink(missing_ok=True)
        if paths.overlay_root.exists():
            shutil.rmtree(paths.overlay_root)
        if previous.exists():
            os.replace(previous, paths.overlay_root)
        raise

    state = json.loads(paths.state_file.read_text()) if paths.state_file.is_file() else {}
    state.update({
        "active": True,
        "theme": THEME_NAME,
        "source_keyboard_panel_sha256": built_digest,
        "overlay_input_sha256": overlay_input_digest,
        "overlay_root": str(paths.overlay_root),
    })
    _write_atomic(paths.state_file, json.dumps(state, indent=2, sort_keys=True) + "\n")
    shutil.rmtree(previous, ignore_errors=True)
    return "applied"


def restore_theme(paths: ThemePaths, backend: ThemeBackend) -> str:
    _check_override(paths)
    active = backend.active_omarchy_path()
    if active != paths.overlay_root and not paths.uwsm_override.exists():
        return "already restored"
    backend.switch_shell(paths.system_omarchy, paths.overlay_root)
    paths.uwsm_override.unlink(missing_ok=True)
    if paths.state_file.exists():
        state = json.loads(paths.state_file.read_text())
        state["active"] = False
        _write_atomic(paths.state_file, json.dumps(state, indent=2, sort_keys=True) + "\n")
    return "restored"


def theme_status(paths: ThemePaths, backend: ThemeBackend) -> str:
    active = backend.active_omarchy_path()
    if active != paths.overlay_root:
        if paths.state_file.is_file():
            state = json.loads(paths.state_file.read_text())
            if state.get("bar_style") == "floating":
                return "floating bar active on stock Omarchy shell"
        return "inactive (stock Omarchy shell)"
    source_panel = paths.system_omarchy / "shell" / "Ui" / "KeyboardPanel.qml"
    if not paths.state_file.is_file() or not source_panel.is_file():
        return "active, but state is incomplete"
    state = json.loads(paths.state_file.read_text())
    if state.get("source_keyboard_panel_sha256") != _digest(source_panel):
        return "active, but Omarchy changed; run 'omarchy-setup theme apply'"
    state = json.loads(paths.state_file.read_text())
    style = state.get("bar_style", "fixed")
    return f"{style} bar active and compatible"


def _validate_bar_config(path: Path) -> None:
    try:
        with path.open("rb") as config_file:
            data = tomllib.load(config_file)
    except FileNotFoundError as error:
        raise ThemeError(f"bar configuration is missing: {path}") from error
    except tomllib.TOMLDecodeError as error:
        raise ThemeError(f"invalid TOML in {path}: {error}") from error

    if data.get("schema_version") != 1:
        raise ThemeError("unsupported bar.toml schema_version; expected 1")
    expected = {
        ("bar", "height"): (16, 96),
        ("bar", "vertical_width"): (16, 96),
        ("floating", "edge_margin"): (0, 64),
        ("floating", "side_margin"): (0, 64),
        ("floating", "popup_gap"): (0, 64),
    }
    for (section, key), (minimum, maximum) in expected.items():
        table = data.get(section)
        value = table.get(key) if isinstance(table, dict) else None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ThemeError(f"bar.toml {section}.{key} must be an integer")
        if not minimum <= value <= maximum:
            raise ThemeError(
                f"bar.toml {section}.{key} must be between {minimum} and {maximum}"
            )


def _replace_bar_marker(source: str, marker: str, replacement: str) -> str:
    if source.count(marker) != 1:
        raise ThemeError("installed Omarchy bar has no validated Olio adaptation marker")
    return source.replace(marker, replacement, 1)


def _adapt_stock_bar(source: str) -> str:
    geometry = '''
  property string requestedStyle: "fixed"
  property int configuredHorizontalSize: 36
  property int configuredVerticalSize: 28
  property int configuredEdgeMargin: 9
  property int configuredSideMargin: 14
  property int configuredPopupGap: 6

  function loadOlioGeometry(raw) {
    var values = {}
    var section = ""
    var lines = String(raw || "").split("\\n")
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i].replace(/#.*/, "").trim()
      if (!line) continue
      var sectionMatch = line.match(/^\\[([A-Za-z0-9_-]+)\\]$/)
      if (sectionMatch) { section = sectionMatch[1]; continue }
      var valueMatch = line.match(/^([A-Za-z0-9_-]+)\\s*=\\s*(-?\\d+)$/)
      if (valueMatch) values[section + "." + valueMatch[1]] = Number(valueMatch[2])
    }
    function bounded(key, fallback, minimum, maximum) {
      var value = values[key]
      return Number.isFinite(value) && value >= minimum && value <= maximum ? value : fallback
    }
    configuredHorizontalSize = bounded("bar.height", 36, 16, 96)
    configuredVerticalSize = bounded("bar.vertical_width", 28, 16, 96)
    configuredEdgeMargin = bounded("floating.edge_margin", 9, 0, 64)
    configuredSideMargin = bounded("floating.side_margin", 14, 0, 64)
    configuredPopupGap = bounded("floating.popup_gap", 6, 0, 64)
  }

  FileView {
    path: root.omarchyConfigDir + "/olio-bar.toml"
    blockLoading: true
    watchChanges: true
    printErrors: false
    onLoaded: root.loadOlioGeometry(text())
    onFileChanged: reload()
  }
'''
    source = _replace_bar_marker(
        source,
        "  property string position: \"top\"\n",
        "  property string position: \"top\"\n" + geometry,
    )
    source = _replace_bar_marker(
        source,
        "    api.barSize = Qt.binding(function() { return root.barSize })\n",
        "    api.barSize = Qt.binding(function() { return root.barSize })\n"
        "    if (\"barMargins\" in api) api.barMargins = Qt.binding(function() { return root.barMargins })\n",
    )
    source = _replace_bar_marker(
        source,
        "  readonly property int barSize: vertical ? Style.bar.sizeVertical : Style.bar.sizeHorizontal\n",
        "  readonly property int barSize: vertical ? configuredVerticalSize : configuredHorizontalSize\n"
        "  readonly property bool liquidStyle: requestedStyle === \"fixed\"\n"
        "  readonly property bool floatingStyle: !liquidStyle\n"
        "  readonly property int islandEdgeMargin: floatingStyle ? configuredEdgeMargin : 0\n"
        "  readonly property int islandSideMargin: floatingStyle ? configuredSideMargin : 0\n"
        "  readonly property int islandRadius: floatingStyle ? Math.round(barSize / 2) : 0\n"
        "  readonly property var barMargins: ({\n"
        "    top: position === \"top\" ? islandEdgeMargin : 0,\n"
        "    right: position === \"right\" ? islandEdgeMargin : 0,\n"
        "    bottom: position === \"bottom\" ? islandEdgeMargin : 0,\n"
        "    left: position === \"left\" ? islandEdgeMargin : 0,\n"
        "    floating: floatingStyle, popupGap: configuredPopupGap\n"
        "  })\n"
        "  readonly property int popupClearance: barSize + islandEdgeMargin\n"
        "    + (floatingStyle ? configuredPopupGap : Math.max(6, Style.gapsOut))\n"
        "  readonly property var notificationPlacement: ({ margins: {\n"
        "    top: position === \"top\" ? popupClearance : Style.gapsOut,\n"
        "    right: position === \"right\" ? popupClearance : Style.gapsOut,\n"
        "    bottom: position === \"bottom\" ? popupClearance : Style.gapsOut,\n"
        "    left: position === \"left\" ? popupClearance : Style.gapsOut\n"
        "  } })\n",
    )
    source = _replace_bar_marker(
        source,
        "    position = normalizePosition(config.position)\n",
        "    position = normalizePosition(config.position)\n"
        "    requestedStyle = config.style === \"floating\" ? \"floating\" : \"fixed\"\n",
    )
    exclusion_marker = (
        "    exclusiveZone: surfaceThickness\n"
        if "    exclusiveZone: surfaceThickness\n" in source
        else "    exclusiveZone: thickness\n"
    )
    exclusion_value = "surfaceThickness" if "surfaceThickness" in exclusion_marker else "thickness"
    source = _replace_bar_marker(
        source,
        exclusion_marker,
        f"    exclusiveZone: {exclusion_value} + root.islandEdgeMargin\n",
    )
    source = _replace_bar_marker(
        source,
        "      x: root.position === \"right\" ? parent.width - barWindow.thickness : 0\n"
        "      y: root.position === \"bottom\" ? parent.height - barWindow.thickness : 0\n"
        "      width: root.vertical ? barWindow.thickness : parent.width\n"
        "      height: root.vertical ? parent.height : barWindow.thickness\n",
        "      x: root.vertical\n"
        "        ? (root.position === \"right\" ? parent.width - barWindow.thickness - root.islandEdgeMargin : root.islandEdgeMargin)\n"
        "        : root.islandSideMargin\n"
        "      y: root.vertical\n"
        "        ? root.islandSideMargin\n"
        "        : (root.position === \"bottom\" ? parent.height - barWindow.thickness - root.islandEdgeMargin : root.islandEdgeMargin)\n"
        "      width: root.vertical ? barWindow.thickness : Math.max(0, parent.width - root.islandSideMargin * 2)\n"
        "      height: root.vertical ? Math.max(0, parent.height - root.islandSideMargin * 2) : barWindow.thickness\n",
    )
    source = _replace_bar_marker(
        source,
        "        color: root.transparent ? \"transparent\" : (root.glassy ? root.glassBackground : root.background)\n",
        "        color: root.transparent ? \"transparent\" : (root.glassy ? root.glassBackground : root.background)\n"
        "        radius: root.islandRadius\n",
    )
    return source


def _render_stock_bar(paths: ThemePaths, style: str) -> None:
    source = paths.system_omarchy / "shell" / "plugins" / "bar"
    bar = source / "Bar.qml"
    if not bar.is_file() or _digest(bar) not in SUPPORTED_STOCK_BAR_SHA256:
        raise ThemeError("installed Omarchy bar is not a validated release")
    destination = paths.rendered_bar_plugin
    temporary = destination.with_name(destination.name + ".next")
    shutil.rmtree(temporary, ignore_errors=True)
    shutil.copytree(source, temporary)
    manifest = json.loads((temporary / "manifest.json").read_text())
    manifest.update({
        "id": "olio.bar",
        "name": "Olio Bar",
        "author": "Paolo",
        "description": "Stock Omarchy bar with Olio geometry and optional liquid panels",
    })
    manifest["omarchy"] = {"clonedFrom": "omarchy.bar"}
    _write_atomic(temporary / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    shutil.copy2(paths.bar_config, temporary / "bar.toml")
    _write_atomic(temporary / "Bar.qml", _adapt_stock_bar(bar.read_text()))
    if destination.exists():
        shutil.rmtree(destination)
    os.replace(temporary, destination)


def _current_background_survives_refresh(paths: ThemePaths) -> bool:
    if not paths.current_background.is_symlink():
        return False
    current = paths.current_background.resolve(strict=False)
    try:
        relative = current.relative_to(paths.current_theme)
    except ValueError:
        return current.is_file()
    return paths.theme_assets.joinpath(relative).is_file()


def _retire_legacy_bar_link(paths: ThemePaths) -> None:
    legacy = paths.legacy_user_bar_plugin
    target = legacy.resolve(strict=False)
    legacy_source = paths.bar_plugin_source.parent / "paolo.bar"
    if legacy.is_symlink() and target in {legacy_source.resolve(strict=False), paths.bar_plugin_source.resolve()}:
        legacy.unlink()

    managed = paths.user_bar_plugin
    if managed.is_symlink() and managed.resolve(strict=False) in {
        paths.rendered_bar_plugin.resolve(strict=False),
        paths.bar_plugin_source.resolve(strict=False),
    }:
        managed.unlink()


def configure_theme(
    paths: ThemePaths,
    backend: ThemeBackend,
    style: str,
    *,
    display: ProgressDisplay | None = None,
) -> str:
    def stage(step: int, text: str) -> None:
        if display is not None:
            display.stage(step, text)

    stage(1, "Validating theme and bar configuration")
    if style not in {"floating", "fixed"}:
        raise ThemeError(f"unknown bar style: {style}")
    colors_config = paths.theme_assets / "colors.toml"
    shell_theme_config = paths.theme_assets / "shell.toml"
    fixed_shell_theme_config = paths.theme_assets / "shell-fixed.toml"
    if not colors_config.is_file():
        raise ThemeError(f"Olio su Silicio theme assets are incomplete: {paths.theme_assets}")
    _validate_theme_toml(colors_config)
    if shell_theme_config.is_file():
        _validate_theme_toml(shell_theme_config)
    if fixed_shell_theme_config.is_file():
        _validate_theme_toml(fixed_shell_theme_config)
    _validate_background_metadata(paths.theme_assets / "backgrounds")
    if not paths.hypr_looknfeel_source.is_file():
        raise ThemeError(f"Hyprland look-and-feel source is missing: {paths.hypr_looknfeel_source}")
    _validate_bar_config(paths.bar_config)

    previous_active = backend.active_omarchy_path()
    previous_theme = (
        paths.current_theme_name.read_text().strip()
        if paths.current_theme_name.is_file()
        else ""
    )
    previous_shell_config = paths.shell_config.read_bytes() if paths.shell_config.is_file() else None
    changes: list[ManagedLinkChange] = []
    theme_changed = False

    try:
        _render_theme_assets(paths, style)
        stage(2, "Linking repository-managed theme files")
        for source, target in (
            (paths.rendered_theme_assets, paths.user_theme),
            (paths.bar_config, paths.user_bar_config),
            (paths.hypr_looknfeel_source, paths.user_hypr_looknfeel),
        ):
            change = _ensure_managed_link(source, target, paths.backups_root)
            if change is not None:
                changes.append(change)

        _configure_bar(paths, style)
        old_state = json.loads(paths.state_file.read_text()) if paths.state_file.is_file() else {}
        assets_digest = _tree_digest(paths.theme_assets)
        theme_link_changed = any(change.target == paths.user_theme for change in changes)
        stage(3, "Refreshing theme assets and preserving the wallpaper when possible")
        if (
            previous_theme != THEME_NAME
            or theme_link_changed
            or old_state.get("theme_assets_sha256") != assets_digest
            or old_state.get("bar_style") != style
        ):
            backend.set_theme(
                THEME_NAME,
                preserve_background=(
                    previous_theme == THEME_NAME
                    and _current_background_survives_refresh(paths)
                ),
            )
            theme_changed = True

        stage(4, f"Activating {style} bar mode")
        # Keep the validated user-owned shell overlay active for both styles.
        # Floating mode disables the liquid renderer in Olio.bar, but retaining
        # the shared host preserves Omarchy popup anchoring for third-party
        # widgets. A failed overlay still rolls back through the existing
        # exception path; `theme bar-stock` remains the explicit stock reset.
        overlay_result = apply_theme(paths, backend)
        if theme_changed and overlay_result == "already applied":
            backend.restart_shell(paths.overlay_root)
            overlay_result = "restarted"
        stage(5, "Reloading and validating Hyprland")
        backend.validate_hyprland()

        state = json.loads(paths.state_file.read_text()) if paths.state_file.is_file() else {}
        backups = list(state.get("preserved_paths", []))
        backups.extend(str(change.backup) for change in changes if change.backup is not None)
        state.update(
            {
                "bar_style": style,
                "theme_assets_sha256": assets_digest,
                "bar_plugin_sha256": _digest(paths.bar_config),
                "preserved_paths": sorted(set(backups)),
            }
        )
        _write_atomic(paths.state_file, json.dumps(state, indent=2, sort_keys=True) + "\n")
        backend.install_post_update_hook(paths.post_update_hook)
        _retire_legacy_bar_link(paths)
        stage(6, "Theme setup verified")
        return f"{style} bar configured; shell {overlay_result}"
    except Exception:
        try:
            if previous_active == paths.overlay_root:
                apply_theme(paths, backend)
            elif backend.active_omarchy_path() == paths.overlay_root:
                restore_theme(paths, backend)
        except ThemeError:
            pass
        _restore_file(paths.shell_config, previous_shell_config)
        for change in reversed(changes):
            _rollback_managed_link(change)
        if theme_changed and previous_theme and previous_theme != THEME_NAME:
            try:
                backend.set_theme(previous_theme)
            except ThemeError:
                pass
        raise


def run_theme(
    action: str,
    *,
    paths: ThemePaths,
    backend: ThemeBackend,
    assume_yes: bool,
    dry_run: bool,
    stdin: TextIO,
    stdout: TextIO,
    progress: bool = True,
) -> int:
    if action == "status":
        print(theme_status(paths, backend), file=stdout)
        return 0
    normalized = "bar-fixed" if action == "apply" else action
    if dry_run:
        if normalized in {"bar-fixed", "bar-floating"}:
            print(f"Would install {THEME_NAME} and configure the {normalized.removeprefix('bar-')} bar.", file=stdout)
        elif normalized == "bar-stock":
            print(f"Would keep {THEME_NAME} and configure the stock Omarchy bar and shell.", file=stdout)
        else:
            print(f"Would {normalized} the {THEME_NAME} liquid shell overlay.", file=stdout)
        return 0
    if not assume_yes:
        if normalized in {"bar-fixed", "bar-floating"}:
            prompt = f"Install {THEME_NAME} and configure the {normalized.removeprefix('bar-')} bar?"
        elif normalized == "bar-stock":
            prompt = f"Keep {THEME_NAME} and configure the stock Omarchy bar and shell?"
        else:
            prompt = f"{normalized.capitalize()} the {THEME_NAME} liquid shell overlay?"
        print(f"{prompt} [y/N] ", end="", file=stdout)
        stdout.flush()
        if stdin.readline().strip().lower() not in {"y", "yes"}:
            print("Cancelled.", file=stdout)
            return 1
    if normalized in {"bar-fixed", "bar-floating"}:
        display = ProgressDisplay(stdout, enabled=progress, quiet=False, total=6)
        result = configure_theme(
            paths,
            backend,
            normalized.removeprefix("bar-"),
            display=display,
        )
    else:
        display = ProgressDisplay(stdout, enabled=progress, quiet=False, total=2)
        display.stage(1, "Restoring stock Omarchy bar and shell")
        previous_shell_config = _configure_stock_bar(paths)
        try:
            result = restore_theme(paths, backend)
        except Exception:
            _restore_file(paths.shell_config, previous_shell_config)
            raise
        display.stage(2, "Stock bar and shell restore verified")
    print(f"Theme {result}.", file=stdout)
    return 0
