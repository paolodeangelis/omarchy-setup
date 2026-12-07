from __future__ import annotations

import configparser
import hashlib
import os
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence, TextIO

from omarchy_setup.progress import ProgressDisplay
from omarchy_setup.app_config import AppConfigError, load_app_config
from omarchy_setup.modules.programs.winapps import WinAppsInstaller, WinAppsPaths


class ProgramError(RuntimeError):
    """A user-facing program installation failure."""


MINIFORGE_VERSION = "26.7.2-0"
MINIFORGE_RELEASE = (
    f"https://github.com/conda-forge/miniforge/releases/download/{MINIFORGE_VERSION}"
)
MINIFORGE_ARTIFACTS = {
    "x86_64": (
        "Miniforge3-26.7.2-0-Linux-x86_64.sh",
        "281b0ac7d550802efc81af633225a5e6116d29ae72f3ab4eae7168c3931a4c05",
    ),
    "aarch64": (
        "Miniforge3-26.7.2-0-Linux-aarch64.sh",
        "89b786c8d2c8b0fda7553914c1314ae4ddaa094503802f279377b19ac4463cb2",
    ),
}

OVITO_VERSION = "3.17.2"
OVITO_ARTIFACTS = {
    "x86_64": (
        f"ovito-basic-{OVITO_VERSION}-x86_64.tar.xz",
        "b5cfe6aceee886888dc71037deb597f8f87d23a90fe91caf438b5afdadb53e1f",
    ),
}


@dataclass(frozen=True)
class ProgramPaths:
    data_home: Path
    shell_rc: Path
    config_home: Path | None = None
    state_home: Path | None = None
    bin_home: Path | None = None
    opt_root: Path = Path("/opt")
    modules_init: Path = Path("/usr/share/modules/init/bash")

    @classmethod
    def for_user(cls) -> "ProgramPaths":
        return cls(
            data_home=Path(
                os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
            ),
            shell_rc=Path.home() / ".bashrc",
            config_home=Path(
                os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
            ),
            state_home=Path(
                os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")
            ),
            bin_home=Path.home() / ".local" / "bin",
        )

    @property
    def mamba_root(self) -> Path:
        return self.data_home / "omarchy-setup" / "miniforge3"

    @property
    def ovito_root(self) -> Path:
        return self.data_home / "omarchy-setup" / f"ovito-basic-{OVITO_VERSION}"


@dataclass(frozen=True)
class Program:
    name: str
    label: str
    description: str
    packages: tuple[str, ...]
    install_command: tuple[str, ...]
    source: str
    upgrade_policy: str
    uninstall_command: tuple[str, ...] | None = None
    login_command: tuple[str, ...] | None = None
    default_command: tuple[str, ...] | None = None
    desktop_file: str | None = None
    flatpak_id: str | None = None
    aliases: tuple[str, ...] = ()
    kind: str = "command"
    include_in_all: bool = True
    onboarding_required: bool = False


PROGRAMS = (
    Program(
        name="mamba",
        label="Mamba (Miniforge)",
        description="Install a pinned Miniforge distribution with conda and mamba.",
        packages=(),
        install_command=(),
        source="Pinned Miniforge",
        upgrade_policy="manual",
        aliases=("miniforge",),
        kind="mamba",
    ),
    Program(
        name="winapps",
        label="WinApps",
        description=(
            "Prepare pinned rootless-Podman WinApps integration; Windows and "
            "application onboarding remain interactive."
        ),
        packages=(
            "podman",
            "podman-compose",
            "crun",
            "freerdp",
            "curl",
            "dialog",
            "git",
            "iproute2",
            "libnotify",
            "openbsd-netcat",
        ),
        install_command=(
            "omarchy",
            "pkg",
            "add",
            "podman",
            "podman-compose",
            "crun",
            "freerdp",
            "curl",
            "dialog",
            "git",
            "iproute2",
            "libnotify",
            "openbsd-netcat",
        ),
        source="Pinned Git/image",
        upgrade_policy="manual",
        kind="winapps",
        include_in_all=False,
        onboarding_required=True,
    ),
    Program(
        name="zen",
        label="Zen Browser",
        description="Install Zen Browser through Omarchy's supported browser installer.",
        packages=("zen-browser-bin",),
        install_command=("omarchy", "install", "browser", "zen"),
        source="Omarchy system packages",
        upgrade_policy="system",
        login_command=("uwsm-app", "--", "zen-browser"),
        default_command=("omarchy", "default", "browser", "zen"),
        aliases=("zen-browser",),
        kind="zen",
    ),
    Program(
        name="vscode",
        label="Visual Studio Code",
        description="Install VS Code through Omarchy and configure its integrated terminal.",
        packages=("visual-studio-code-bin",),
        install_command=("omarchy", "install", "editor", "vscode"),
        source="Omarchy system packages",
        upgrade_policy="system",
        default_command=("omarchy", "default", "editor", "code"),
        aliases=("code", "visual-studio-code"),
        kind="vscode",
    ),
    Program(
        name="1password",
        label="1Password",
        description="Install the 1Password desktop app and CLI through Omarchy.",
        packages=("1password", "1password-cli"),
        install_command=("omarchy", "install", "service", "1password"),
        source="Omarchy system packages",
        upgrade_policy="system",
        login_command=("omarchy", "launch", "1password"),
        aliases=("onepassword",),
    ),
    Program(
        name="dropbox",
        label="Dropbox",
        description="Install Dropbox and its desktop integration through Omarchy.",
        # Omarchy owns dependencies; 4.6 replaced the indicator and removed Nautilus.
        packages=("dropbox", "dropbox-cli"),
        install_command=("omarchy", "install", "service", "dropbox"),
        source="Omarchy system packages",
        upgrade_policy="system",
        login_command=("uwsm-app", "--", "dropbox-cli", "start"),
    ),
    Program(
        name="spotify",
        label="Spotify",
        description="Install Spotify through Omarchy's supported service installer.",
        packages=("spotify",),
        install_command=("omarchy", "install", "service", "spotify"),
        source="Omarchy system packages",
        upgrade_policy="system",
        login_command=("omarchy", "launch", "spotify"),
    ),
    Program(
        name="proton-vpn",
        label="Proton VPN",
        description="Install Proton VPN's CLI for the managed Omarchy bar plugin.",
        packages=("proton-vpn-cli",),
        install_command=("omarchy", "pkg", "add", "proton-vpn-cli"),
        source="Pacman",
        upgrade_policy="system",
        login_command=(
            "omarchy-launch-floating-terminal-with-presentation",
            "read -rp 'Proton username: ' u && protonvpn signin \"$u\" || "
            "{ status=$?; printf '\\nProton sign-in failed; review the error above. Press any key to close...'; "
            "read -rsn 1; exit \"$status\"; }",
        ),
        aliases=("protonvpn",),
        kind="proton-vpn",
    ),
    Program(
        name="libreoffice",
        label="LibreOffice",
        description=(
            "Install LibreOffice with US English and Italian language tools."
        ),
        packages=("libreoffice-fresh", "hunspell-en_us", "hunspell-it", "hyphen-en"),
        install_command=(
            "omarchy", "pkg", "add",
            "libreoffice-fresh", "hunspell-en_us", "hunspell-it", "hyphen-en",
        ),
        source="Pacman",
        upgrade_policy="system",
        aliases=("libre-office",),
    ),
    Program(
        name="onlyoffice",
        label="ONLYOFFICE Desktop Editors",
        description="Install the free desktop editors for local office documents.",
        packages=("onlyoffice-bin",),
        install_command=("omarchy", "pkg", "aur", "add", "onlyoffice-bin"),
        source="AUR",
        upgrade_policy="system",
        aliases=("onlyoffice-desktop", "onlyoffice-desktopeditors"),
    ),
    Program(
        name="ovito",
        label="OVITO",
        description="Install OVITO Basic for atomistic visualization and analysis.",
        packages=(),
        install_command=(),
        source="Pinned upstream binary",
        upgrade_policy="manual",
        desktop_file="org.ovito.Ovito.desktop",
        kind="ovito",
    ),
    Program(
        name="latex",
        label="LaTeX tools",
        description="Install TeX Live extra utilities.",
        packages=("texlive-binextra",),
        install_command=("omarchy", "pkg", "add", "texlive-binextra"),
        source="Pacman",
        upgrade_policy="system",
        aliases=("texlive",),
    ),
    Program(
        name="zathura",
        label="Zathura PDF viewer",
        description="Install Zathura with the MuPDF PDF backend.",
        packages=("zathura", "zathura-pdf-mupdf"),
        install_command=("omarchy", "pkg", "add", "zathura", "zathura-pdf-mupdf"),
        source="Pacman",
        upgrade_policy="system",
    ),
    Program(
        name="pandoc",
        label="Pandoc",
        description="Install the Pandoc command-line document converter.",
        packages=("pandoc-cli",),
        install_command=("omarchy", "pkg", "add", "pandoc-cli"),
        source="Pacman",
        upgrade_policy="system",
        aliases=("pandoc-cli",),
    ),
    Program(
        name="modules",
        label="Environment Modules",
        description=(
            "Install HPC-style environment modules with software under "
            "/opt/programs and modulefiles under /opt/modules."
        ),
        packages=("environment-modules",),
        install_command=("omarchy", "pkg", "add", "environment-modules"),
        source="Pacman",
        upgrade_policy="system",
        aliases=("environment-modules", "module"),
        kind="environment-modules",
    ),
    Program(
        name="bluebubbles",
        label="BlueBubbles",
        description="Install the BlueBubbles Linux client from Flathub.",
        packages=(),
        install_command=(
            "flatpak", "install", "--noninteractive", "flathub",
            "app.bluebubbles.BlueBubbles",
        ),
        source="Flatpak/Flathub",
        upgrade_policy="flatpak",
        uninstall_command=(
            "flatpak", "uninstall", "--noninteractive",
            "app.bluebubbles.BlueBubbles",
        ),
        login_command=("flatpak", "run", "app.bluebubbles.BlueBubbles"),
        desktop_file="app.bluebubbles.BlueBubbles.desktop",
        flatpak_id="app.bluebubbles.BlueBubbles",
        aliases=("blue-bubbles",),
    ),
    Program(
        name="zotero",
        label="Zotero",
        description="Install Zotero and open it for account and sync setup.",
        packages=("zotero-bin",),
        install_command=("omarchy", "pkg", "aur", "add", "zotero-bin"),
        source="AUR",
        upgrade_policy="system",
        login_command=("uwsm-app", "--", "zotero"),
    ),
    Program(
        name="thunderbird",
        label="Thunderbird",
        description="Install Thunderbird with US English and Italian language packs.",
        packages=("thunderbird", "thunderbird-i18n-en-us", "thunderbird-i18n-it"),
        install_command=(
            "omarchy", "pkg", "add",
            "thunderbird", "thunderbird-i18n-en-us", "thunderbird-i18n-it",
        ),
        source="Pacman",
        upgrade_policy="system",
        login_command=("uwsm-app", "--", "thunderbird"),
        default_command=(
            "xdg-mime", "default", "org.mozilla.Thunderbird.desktop", "x-scheme-handler/mailto",
        ),
        kind="thunderbird",
    ),
    Program(
        name="outlook",
        label="Outlook",
        description="Install Outlook on the web as an Omarchy application.",
        packages=(),
        install_command=(
            "omarchy",
            "webapp",
            "install",
            "Outlook",
            "https://outlook.office.com/mail/",
            "application-msoutlook",
        ),
        source="Omarchy web app",
        upgrade_policy="none",
        login_command=(
            "omarchy",
            "launch",
            "webapp",
            "https://outlook.office.com/mail/",
        ),
        desktop_file="Outlook.desktop",
        uninstall_command=("omarchy", "webapp", "remove", "Outlook"),
        aliases=("outlook-web",),
    ),
    Program(
        name="zoom",
        label="Zoom",
        description="Install the native Zoom client and handle Zoom meeting links.",
        packages=("zoom",),
        install_command=("omarchy", "pkg", "aur", "add", "zoom"),
        source="AUR",
        upgrade_policy="system",
        login_command=("uwsm-app", "--", "zoom"),
        desktop_file="Zoom.desktop",
        kind="zoom-native",
    ),
    Program(
        name="zoom-web",
        label="Zoom Web",
        description="Install Zoom's web client as an optional Omarchy application.",
        packages=(),
        install_command=(
            "omarchy",
            "webapp",
            "install",
            "Zoom Web",
            "https://app.zoom.us/wc/home",
            "zoom",
            "omarchy-webapp-handler-zoom %u",
            "x-scheme-handler/zoommtg;x-scheme-handler/zoomus",
        ),
        source="Omarchy web app",
        upgrade_policy="none",
        login_command=(
            "omarchy",
            "launch",
            "webapp",
            "https://app.zoom.us/wc/home",
        ),
        desktop_file="Zoom Web.desktop",
        uninstall_command=("omarchy", "webapp", "remove", "Zoom Web"),
        include_in_all=False,
    ),
    Program(
        name="clickup",
        label="ClickUp",
        description="Install ClickUp's official Linux desktop application.",
        packages=("clickup",),
        install_command=("omarchy", "pkg", "aur", "add", "clickup"),
        source="AUR",
        upgrade_policy="system",
        login_command=("uwsm-app", "--", "clickup"),
    ),
    Program(
        name="whatsapp",
        label="WhatsApp",
        description="Install WhatsApp as an Omarchy web application.",
        packages=(),
        install_command=(
            "omarchy",
            "webapp",
            "install",
            "WhatsApp",
            "https://web.whatsapp.com/",
            "whatsapp",
        ),
        source="Omarchy web app",
        upgrade_policy="none",
        login_command=("omarchy", "launch", "webapp", "https://web.whatsapp.com/"),
        desktop_file="WhatsApp.desktop",
        uninstall_command=("omarchy", "webapp", "remove", "WhatsApp"),
        aliases=("whapp",),
    ),
    Program(
        name="telegram",
        label="Telegram",
        description="Install Telegram Desktop through Omarchy's package helper.",
        packages=("telegram-desktop",),
        install_command=("omarchy", "pkg", "add", "telegram-desktop"),
        source="Pacman",
        upgrade_policy="system",
        login_command=("uwsm-app", "--", "Telegram"),
    ),
)


class Backend(Protocol):
    def check_environment(self) -> str: ...

    def is_installed(self, program: Program, paths: ProgramPaths) -> bool: ...

    def prepare_system_packages(self) -> None: ...

    def install(self, program: Program, paths: ProgramPaths, *, quiet: bool) -> None: ...

    def configure(self, program: Program, paths: ProgramPaths) -> None: ...

    def uninstall(self, program: Program, paths: ProgramPaths, *, quiet: bool) -> None: ...

    def set_default(self, program: Program) -> None: ...

    def launch_login(self, program: Program) -> None: ...


class OmarchyProgramBackend:
    def __init__(self, system_applications: Path = Path("/usr/share/applications")):
        self.system_applications = system_applications

    def _run(
        self,
        command: Sequence[str],
        *,
        environment: dict[str, str] | None = None,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                command,
                check=True,
                text=True,
                capture_output=capture,
                env=environment,
            )
        except subprocess.CalledProcessError as error:
            details = (error.stderr or error.stdout or "command failed").strip().splitlines()
            message = details[-1] if details else "command failed"
            raise ProgramError(f"{' '.join(command)}: {message}") from error

    def check_environment(self) -> str:
        missing = [command for command in ("omarchy", "pacman") if shutil.which(command) is None]
        if missing:
            raise ProgramError(f"required commands not found: {', '.join(missing)}")
        if os.geteuid() == 0:
            raise ProgramError("do not run omarchy-setup as root; run it as your normal user")
        version = self._run(("omarchy", "version")).stdout.strip()
        if not version:
            raise ProgramError("could not determine Omarchy version")
        return version

    def is_installed(self, program: Program, paths: ProgramPaths) -> bool:
        if program.kind == "mamba":
            return (paths.mamba_root / "bin" / "mamba").is_file()
        if program.kind == "winapps":
            return WinAppsInstaller(WinAppsPaths.from_program_paths(paths)).is_prepared()
        if program.kind == "ovito":
            return (paths.ovito_root / "bin" / "ovito").is_file()
        if program.kind == "zoom-native":
            return self._zoom_native_is_configured(paths)
        if program.flatpak_id is not None:
            if shutil.which("flatpak") is None:
                raise ProgramError(
                    f"{program.label} requires Flatpak to be installed first"
                )
            return subprocess.run(
                ("flatpak", "info", program.flatpak_id),
                text=True,
                capture_output=True,
            ).returncode == 0
        if program.packages:
            result = subprocess.run(
                ("pacman", "-Q", "--", *program.packages),
                text=True,
                capture_output=True,
            )
            return result.returncode == 0
        if program.desktop_file:
            return any(
                (directory / program.desktop_file).is_file()
                for directory in (paths.data_home / "applications", Path("/usr/share/applications"))
            )
        raise ProgramError(f"{program.name} has no installation detector")

    def prepare_system_packages(self) -> None:
        # A newly installed Omarchy VM can have a valid local package database
        # but no repository sync databases yet. Omarchy's supported installers
        # use pacman/yay without refreshing them, so establish that prerequisite
        # only when it is missing. Avoid a routine refresh on configured systems.
        probe = subprocess.run(
            ("pacman", "-Sl", "core"),
            text=True,
            capture_output=True,
        )
        # pacman returns zero even when the repository database is absent;
        # require an actual package listing rather than trusting status alone.
        if probe.returncode == 0 and probe.stdout.strip():
            return
        # Refresh through Omarchy's complete updater; `pacman -Sy` followed by
        # selected installs would create an unsupported partial Arch upgrade.
        self._run(("omarchy", "update", "-y"), capture=False)
        verify = subprocess.run(
            ("pacman", "-Sl", "core"),
            text=True,
            capture_output=True,
        )
        if verify.returncode != 0 or not verify.stdout.strip():
            raise ProgramError("Pacman repository databases are unavailable after refresh")

    def install(self, program: Program, paths: ProgramPaths, *, quiet: bool) -> None:
        if program.kind == "mamba":
            self._install_mamba(paths, quiet=quiet)
            return
        if program.kind == "ovito":
            self._install_ovito(paths, quiet=quiet)
            return
        if program.kind == "winapps":
            self._run(program.install_command, capture=quiet)
            WinAppsInstaller(WinAppsPaths.from_program_paths(paths)).prepare()
            return
        if program.flatpak_id is not None:
            # The same remote may exist in both installations; never prompt for scope.
            for scope in ("--user", "--system"):
                remotes = self._run(("flatpak", "remotes", scope, "--columns=name"))
                if "flathub" in remotes.stdout.splitlines():
                    self._run((*program.install_command[:2], scope, *program.install_command[2:]), capture=quiet)
                    return
            raise ProgramError("Flathub is not configured in the user or system Flatpak installation")
        # Several supported Omarchy installers launch their application after
        # installing it. Suppress only that launch so onboarding remains owned
        # by the explicit --login flag.
        with tempfile.TemporaryDirectory(prefix="omarchy-setup-install-") as directory:
            launcher = Path(directory) / "uwsm-app"
            launcher.write_text("#!/bin/sh\nexit 0\n")
            launcher.chmod(0o700)
            environment = os.environ.copy()
            environment["PATH"] = f"{directory}:{environment.get('PATH', os.defpath)}"
            command = program.install_command
            if program.name == "spotify" and shutil.which("omarchy-install-service-spotify") is None:
                command = ("omarchy", "pkg", "add", "spotify")
            self._run(command, environment=environment, capture=quiet)
        if program.kind == "zoom-native":
            self._configure_zoom_native(paths)

    def configure(self, program: Program, paths: ProgramPaths) -> None:
        if program.kind == "zen":
            _install_zen_binding(paths)
            _install_zen_profile_config(paths)
        elif program.kind == "vscode":
            _install_vscode_clipboard_bindings(paths)
        elif program.kind == "thunderbird":
            _install_thunderbird_binding(paths)
        elif program.kind == "proton-vpn":
            self._configure_proton_vpn_launcher(paths)
        elif program.kind == "environment-modules":
            _install_environment_modules_config(paths, self._run)
        elif program.kind == "ovito":
            self._configure_ovito_launcher(paths)

    def uninstall(self, program: Program, paths: ProgramPaths, *, quiet: bool) -> None:
        if program.kind in {"mamba", "winapps"}:
            raise ProgramError(
                f"{program.label} removal is not automated because it may contain user data"
            )
        if program.kind == "zen":
            selected = self._run(("omarchy", "default", "browser")).stdout.strip()
            if selected == "zen":
                raise ProgramError(
                    "Zen is the default browser; select another default before uninstalling it"
                )
        if program.kind == "thunderbird":
            selected = self._run(
                ("xdg-mime", "query", "default", "x-scheme-handler/mailto")
            ).stdout.strip()
            if selected == "org.mozilla.Thunderbird.desktop":
                raise ProgramError(
                    "Thunderbird is the default mail client; select another default before uninstalling it"
                )

        if program.kind == "ovito":
            self._remove_ovito(paths)
        elif program.uninstall_command is not None:
            self._run(program.uninstall_command, capture=quiet)
        elif program.packages:
            installed = tuple(
                package
                for package in program.packages
                if subprocess.run(
                    ("pacman", "-Q", "--", package),
                    text=True,
                    capture_output=True,
                ).returncode
                == 0
            )
            if installed:
                self._run(
                    ("sudo", "pacman", "-Rns", "--noconfirm", "--", *installed),
                    capture=quiet,
                )
        else:
            raise ProgramError(f"{program.label} does not define a safe uninstall method")

        if program.kind == "zen":
            _remove_zen_binding(paths)
            _remove_zen_profile_config(paths)
        elif program.kind == "vscode":
            _remove_vscode_clipboard_bindings(paths)
        elif program.kind == "thunderbird":
            _remove_thunderbird_binding(paths)
        elif program.kind == "zoom-native":
            self._remove_zoom_native(paths)
        elif program.kind == "proton-vpn":
            self._remove_proton_vpn_launcher(paths)
        elif program.kind == "environment-modules":
            _remove_environment_modules_config(paths)

    def _configure_proton_vpn_launcher(self, paths: ProgramPaths) -> None:
        source = self.system_applications / "proton.vpn.app.gtk.desktop"
        if not source.is_file():
            return
        contents = source.read_text()
        if "Exec=protonvpn-app" not in contents:
            raise ProgramError(f"unexpected Proton VPN launcher format: {source}")

        bin_home = paths.bin_home or paths.data_home.parent / "bin"
        wrapper = bin_home / "omarchy-protonvpn-app"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text(
            "#!/bin/sh\n"
            "# Managed by omarchy-setup: avoid Proton VPN duplicate-instance crash.\n"
            "if busctl --user status proton.vpn.app.gtk >/dev/null 2>&1; then\n"
            "  exec gapplication launch proton.vpn.app.gtk\n"
            "fi\n"
            "exec /usr/bin/protonvpn-app \"$@\"\n"
        )
        wrapper.chmod(0o755)

        applications = paths.data_home / "applications"
        applications.mkdir(parents=True, exist_ok=True)
        target = applications / source.name
        target.write_text(contents.replace("Exec=protonvpn-app", f"Exec={wrapper}", 1))
        self._run(("update-desktop-database", str(applications)))

    def _remove_proton_vpn_launcher(self, paths: ProgramPaths) -> None:
        bin_home = paths.bin_home or paths.data_home.parent / "bin"
        wrapper = bin_home / "omarchy-protonvpn-app"
        target = paths.data_home / "applications" / "proton.vpn.app.gtk.desktop"
        if target.is_file() and f"Exec={wrapper}" in target.read_text():
            target.unlink()
        if wrapper.is_file() and "Managed by omarchy-setup" in wrapper.read_text():
            wrapper.unlink()
        self._run(("update-desktop-database", str(target.parent)))

    def _native_zoom_desktop(self) -> Path | None:
        preferred = self.system_applications / "Zoom.desktop"
        candidates = [preferred]
        candidates.extend(
            path
            for path in sorted(self.system_applications.glob("*.desktop"))
            if "zoom" in path.name.casefold() and path != preferred
        )
        for candidate in candidates:
            try:
                contents = candidate.read_text()
            except (FileNotFoundError, OSError):
                continue
            exec_lines = (
                line for line in contents.splitlines() if line.startswith("Exec=")
            )
            if any(
                "zoom" in line.casefold()
                and "omarchy-webapp-handler-zoom" not in line
                for line in exec_lines
            ):
                return candidate
        return None

    @staticmethod
    def _is_native_zoom_desktop(path: Path) -> bool:
        try:
            contents = path.read_text()
        except (FileNotFoundError, OSError):
            return False
        return any(
            "zoom" in line.casefold()
            and "omarchy-webapp-handler-zoom" not in line
            for line in contents.splitlines()
            if line.startswith("Exec=")
        )

    def _zoom_native_is_configured(self, paths: ProgramPaths) -> bool:
        package = subprocess.run(
            ("pacman", "-Q", "--", "zoom"),
            text=True,
            capture_output=True,
        )
        local_desktop = paths.data_home / "applications" / "Zoom.desktop"
        if package.returncode != 0 or not self._is_native_zoom_desktop(local_desktop):
            return False
        for scheme in ("zoommtg", "zoomus"):
            selected = subprocess.run(
                ("xdg-mime", "query", "default", f"x-scheme-handler/{scheme}"),
                text=True,
                capture_output=True,
            )
            if selected.returncode != 0 or selected.stdout.strip() != "Zoom.desktop":
                return False
        return True

    def _configure_zoom_native(self, paths: ProgramPaths) -> None:
        native_desktop = self._native_zoom_desktop()
        if native_desktop is None:
            raise ProgramError("native Zoom installed without a desktop launcher")

        applications = paths.data_home / "applications"
        applications.mkdir(parents=True, exist_ok=True)
        local_desktop = applications / "Zoom.desktop"
        web_desktop = applications / "Zoom Web.desktop"
        if local_desktop.exists() and not self._is_native_zoom_desktop(local_desktop):
            contents = local_desktop.read_text()
            if "omarchy-webapp-handler-zoom" not in contents:
                raise ProgramError(
                    f"refusing to overwrite an unrecognized launcher: {local_desktop}"
                )
            if not web_desktop.exists():
                web_desktop.write_text(
                    contents.replace("Name=Zoom\n", "Name=Zoom Web\n", 1)
                )
                shutil.copymode(local_desktop, web_desktop)

        shutil.copy2(native_desktop, local_desktop)
        self._run(("update-desktop-database", str(applications)))
        for scheme in ("zoommtg", "zoomus"):
            mime = f"x-scheme-handler/{scheme}"
            self._run(("xdg-mime", "default", "Zoom.desktop", mime))
            selected = self._run(("xdg-mime", "query", "default", mime)).stdout.strip()
            if selected != "Zoom.desktop":
                raise ProgramError(
                    f"native Zoom could not be registered for {scheme} links"
                )

    def _remove_zoom_native(self, paths: ProgramPaths) -> None:
        applications = paths.data_home / "applications"
        native = applications / "Zoom.desktop"
        web = applications / "Zoom Web.desktop"
        if native.exists() and self._is_native_zoom_desktop(native):
            native.unlink()
        if web.is_file():
            for scheme in ("zoommtg", "zoomus"):
                self._run(
                    (
                        "xdg-mime",
                        "default",
                        "Zoom Web.desktop",
                        f"x-scheme-handler/{scheme}",
                    )
                )
        self._run(("update-desktop-database", str(applications)))

    def _install_mamba(self, paths: ProgramPaths, *, quiet: bool) -> None:
        if (paths.mamba_root / "bin" / "mamba").is_file():
            return
        if paths.mamba_root.exists():
            raise ProgramError(
                f"refusing to overwrite incomplete Miniforge installation: {paths.mamba_root}"
            )
        artifact = MINIFORGE_ARTIFACTS.get(platform.machine().lower())
        if artifact is None:
            raise ProgramError(
                f"unsupported CPU architecture for Miniforge: {platform.machine()}"
            )
        archive_name, expected_digest = artifact
        paths.mamba_root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=paths.mamba_root.parent) as directory:
            installer = Path(directory) / archive_name
            try:
                with urllib.request.urlopen(
                    f"{MINIFORGE_RELEASE}/{archive_name}", timeout=180
                ) as response, installer.open("wb") as output:
                    shutil.copyfileobj(response, output)
            except OSError as error:
                raise ProgramError(f"failed to download Miniforge: {error}") from error
            digest = hashlib.sha256(installer.read_bytes()).hexdigest()
            if digest != expected_digest:
                raise ProgramError(
                    f"Miniforge checksum mismatch: expected {expected_digest}, received {digest}"
                )
            self._run(
                ("bash", str(installer), "-b", "-p", str(paths.mamba_root)),
                capture=quiet,
            )

        mamba = paths.mamba_root / "bin" / "mamba"
        if not mamba.is_file():
            raise ProgramError("Miniforge installed without a mamba executable")
        _install_mamba_shell_block(paths)

    def _install_ovito(self, paths: ProgramPaths, *, quiet: bool) -> None:
        artifact = OVITO_ARTIFACTS.get(platform.machine().lower())
        if artifact is None:
            raise ProgramError(
                f"unsupported CPU architecture for OVITO: {platform.machine()}"
            )
        archive_name, expected_digest = artifact
        root = paths.ovito_root
        if root.exists():
            raise ProgramError(f"refusing to overwrite incomplete OVITO installation: {root}")
        root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root.parent) as directory:
            temporary = Path(directory)
            archive = temporary / archive_name
            url = f"https://www.ovito.org/download/master/{archive_name}"
            try:
                with urllib.request.urlopen(url, timeout=300) as response, archive.open("wb") as output:
                    shutil.copyfileobj(response, output)
            except OSError as error:
                raise ProgramError(f"failed to download OVITO: {error}") from error
            with archive.open("rb") as input_file:
                digest = hashlib.file_digest(input_file, "sha256").hexdigest()
            if digest != expected_digest:
                raise ProgramError(
                    f"OVITO checksum mismatch: expected {expected_digest}, received {digest}"
                )
            with tarfile.open(archive, "r:xz") as bundle:
                bundle.extractall(temporary, filter="data")
            extracted = temporary / archive_name.removesuffix(".tar.xz")
            if not (extracted / "bin" / "ovito").is_file():
                raise ProgramError("OVITO archive does not contain bin/ovito")
            extracted.rename(root)

        self._configure_ovito_launcher(paths, quiet=quiet)

    def _configure_ovito_launcher(self, paths: ProgramPaths, *, quiet: bool = False) -> None:
        root = paths.ovito_root
        executable = root / "bin" / "ovito"
        if not executable.is_file():
            raise ProgramError(f"OVITO executable is missing: {executable}")
        bin_home = paths.bin_home or paths.data_home.parent / "bin"
        bin_home.mkdir(parents=True, exist_ok=True)
        launcher = bin_home / "ovito"
        if launcher.is_symlink() or launcher.is_file():
            launcher.unlink()
        launcher.write_text(
            "#!/bin/sh\n"
            "# Managed by omarchy-setup: preserve OVITO's real path for qt.conf lookup.\n"
            f"exec {_shell_quote(executable)} \"$@\"\n"
        )
        launcher.chmod(0o755)
        applications = paths.data_home / "applications"
        applications.mkdir(parents=True, exist_ok=True)
        desktop = applications / "org.ovito.Ovito.desktop"
        desktop.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=OVITO\n"
            "Comment=Visualize and analyze atomistic simulation data\n"
            f"Exec={launcher} %F\n"
            f"Icon={root}/share/ovito/doc/manual/html/_images/ovito_logo_128.png\n"
            "Terminal=false\n"
            "Categories=Education;Science;\n"
            "StartupNotify=true\n"
        )
        self._run(("update-desktop-database", str(applications)), capture=quiet)

    def _remove_ovito(self, paths: ProgramPaths) -> None:
        bin_home = paths.bin_home or paths.data_home.parent / "bin"
        launcher = bin_home / "ovito"
        if launcher.is_file() and "Managed by omarchy-setup" in launcher.read_text():
            launcher.unlink()
        desktop = paths.data_home / "applications" / "org.ovito.Ovito.desktop"
        if desktop.is_file() and f"Exec={launcher} %F" in desktop.read_text():
            desktop.unlink()
        if paths.ovito_root.is_dir():
            shutil.rmtree(paths.ovito_root)
        self._run(("update-desktop-database", str(desktop.parent)))

    def set_default(self, program: Program) -> None:
        if program.default_command is not None:
            self._run(program.default_command)
            if program.kind == "thunderbird":
                selected = self._run(
                    ("xdg-mime", "query", "default", "x-scheme-handler/mailto")
                ).stdout.strip()
                if selected != "org.mozilla.Thunderbird.desktop":
                    raise ProgramError(
                        f"Thunderbird default could not be verified; xdg-mime reports {selected!r}"
                    )
                return
            if program.kind == "vscode":
                selected = self._run(("omarchy", "default", "editor")).stdout.strip()
                if selected != "code":
                    raise ProgramError(
                        f"VS Code default could not be verified; Omarchy reports {selected!r}"
                    )
                return
            selected = self._run(("omarchy", "default", "browser")).stdout.strip()
            if selected != program.name:
                raise ProgramError(
                    f"{program.label} default could not be verified; Omarchy reports '{selected}'"
                )

    def launch_login(self, program: Program) -> None:
        if program.login_command is None:
            return
        try:
            subprocess.Popen(
                program.login_command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            raise ProgramError(f"could not open {program.label} login: {error}") from error


def resolve_programs(selection: str) -> tuple[Program, ...]:
    if selection == "all":
        return tuple(program for program in PROGRAMS if program.include_in_all)
    for program in PROGRAMS:
        if selection == program.name or selection in program.aliases:
            return (program,)
    names = ", ".join(program.name for program in PROGRAMS)
    raise ProgramError(f"unknown program '{selection}'; choose one of: all, {names}")


def format_program_list() -> str:
    """Return the user-facing catalog for ``install ls``."""
    lines = ["Available installation protocols:"]
    for program in PROGRAMS:
        suffix = " (run separately)" if not program.include_in_all else ""
        lines.append(f"  {program.name:<12} {program.description}{suffix}")
    lines.append("  all          Install every unattended-safe protocol above.")
    return "\n".join(lines)


MAMBA_BLOCK_START = "# >>> omarchy-setup mamba >>>"
MAMBA_BLOCK_END = "# <<< omarchy-setup mamba <<<"
ZEN_BINDING_START = "-- >>> omarchy-setup zen >>>"
ZEN_BINDING_END = "-- <<< omarchy-setup zen <<<"
ZEN_PREF_START = "// >>> omarchy-setup zen >>>"
ZEN_PREF_END = "// <<< omarchy-setup zen <<<"
VSCODE_START = "// >>> omarchy-setup universal clipboard >>>"
VSCODE_END = "// <<< omarchy-setup universal clipboard <<<"
MAIL_BINDING_START = "-- >>> omarchy-setup mail"
MAIL_BINDING_END = "-- <<< omarchy-setup mail"
MODULES_BLOCK_START = "# >>> omarchy-setup environment-modules >>>"
MODULES_BLOCK_END = "# <<< omarchy-setup environment-modules <<<"


def _shell_quote(value: Path) -> str:
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def _install_mamba_shell_block(paths: ProgramPaths) -> None:
    try:
        current = paths.shell_rc.read_text()
    except FileNotFoundError:
        current = ""
    except OSError as error:
        raise ProgramError(
            f"could not read shell startup file {paths.shell_rc}: {error}"
        ) from error

    if MAMBA_BLOCK_START in current:
        if MAMBA_BLOCK_END not in current:
            raise ProgramError(f"incomplete managed mamba block in {paths.shell_rc}")
        return

    root = _shell_quote(paths.mamba_root)
    block = (
        f"\n{MAMBA_BLOCK_START}\n"
        f"export OMARCHY_SETUP_MAMBA_ROOT={root}\n"
        'if [[ -r "$OMARCHY_SETUP_MAMBA_ROOT/etc/profile.d/conda.sh" ]]; then\n'
        "  export CONDA_CHANGEPS1=false\n"
        "  case \":$PATH:\" in\n"
        '    *":$OMARCHY_SETUP_MAMBA_ROOT/condabin:"*) ;;\n'
        '    *) PATH="$PATH:$OMARCHY_SETUP_MAMBA_ROOT/condabin" ; export PATH ;;\n'
        "  esac\n"
        '  source "$OMARCHY_SETUP_MAMBA_ROOT/etc/profile.d/conda.sh"\n'
        '  [[ -r "$OMARCHY_SETUP_MAMBA_ROOT/etc/profile.d/mamba.sh" ]] && source "$OMARCHY_SETUP_MAMBA_ROOT/etc/profile.d/mamba.sh"\n'
        "fi\n"
        f"{MAMBA_BLOCK_END}\n"
    )
    try:
        paths.shell_rc.parent.mkdir(parents=True, exist_ok=True)
        with paths.shell_rc.open("a") as shell_rc:
            shell_rc.write(block)
    except OSError as error:
        raise ProgramError(
            f"could not update shell startup file {paths.shell_rc}: {error}"
        ) from error


def _zen_bindings_path(paths: ProgramPaths) -> Path:
    config_home = paths.config_home or paths.shell_rc.parent / ".config"
    return config_home / "hypr" / "bindings.lua"


def _zen_profile_path(paths: ProgramPaths) -> Path | None:
    config_home = paths.config_home or paths.shell_rc.parent / ".config"
    root = config_home / "zen"
    profiles = configparser.ConfigParser()
    try:
        profiles.read(root / "profiles.ini")
    except configparser.Error as error:
        raise ProgramError(f"could not parse Zen profiles: {error}") from error
    for section in profiles.sections():
        if section.startswith("Install") and profiles.has_option(section, "Default"):
            return root / profiles.get(section, "Default")
    for section in profiles.sections():
        if section.startswith("Profile") and profiles.getboolean(
            section, "Default", fallback=False
        ):
            return root / profiles.get(section, "Path")
    return None


def _without_marked_block(contents: str, start: str, end: str) -> str:
    start_at = contents.find(start)
    if start_at < 0:
        return contents
    end_at = contents.find(end, start_at)
    if end_at < 0:
        raise ProgramError(f"managed configuration block starts with {start!r} but has no end")
    end_at += len(end)
    if end_at < len(contents) and contents[end_at] == "\n":
        end_at += 1
    return (contents[:start_at].rstrip() + "\n\n" + contents[end_at:].lstrip()).rstrip() + "\n"


def _install_environment_modules_config(paths: ProgramPaths, run) -> None:
    if not paths.modules_init.is_file():
        raise ProgramError(
            f"Environment Modules initialization script is missing: {paths.modules_init}"
        )

    uid, gid = os.getuid(), os.getgid()
    targets = (paths.opt_root / "modules", paths.opt_root / "programs")
    missing = []
    for target in targets:
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise ProgramError(f"refusing to replace non-directory path: {target}")
        if target.exists() and target.stat().st_uid != uid:
            raise ProgramError(f"refusing to take ownership of existing directory: {target}")
        if not target.exists():
            missing.append(target)
    if missing:
        run(
            (
                "sudo", "install", "-d", "-m", "0755",
                "-o", str(uid), "-g", str(gid), "--",
                *(str(target) for target in missing),
            ),
            capture=False,
        )
    for target in targets:
        if not target.is_dir() or target.stat().st_uid != uid:
            raise ProgramError(f"managed directory could not be verified: {target}")

    try:
        contents = paths.shell_rc.read_text() if paths.shell_rc.exists() else ""
        if (
            contents.count(MODULES_BLOCK_START) > 1
            or contents.count(MODULES_BLOCK_START) != contents.count(MODULES_BLOCK_END)
        ):
            raise ProgramError(f"malformed managed Modules block in {paths.shell_rc}")
        contents = _without_marked_block(
            contents, MODULES_BLOCK_START, MODULES_BLOCK_END
        )
        block = (
            f"{MODULES_BLOCK_START}\n"
            "# Initialize after Omarchy/mise; loaded modules intentionally take session priority.\n"
            "if ! type module >/dev/null 2>&1; then\n"
            f"  source {_shell_quote(paths.modules_init)}\n"
            "fi\n"
            f"module use {_shell_quote(targets[0])}\n"
            f"{MODULES_BLOCK_END}\n"
        )
        paths.shell_rc.write_text(
            contents.rstrip() + "\n\n" + block if contents.strip() else block
        )
        updated = paths.shell_rc.read_text()
    except OSError as error:
        raise ProgramError(
            f"could not configure Environment Modules in {paths.shell_rc}: {error}"
        ) from error
    if updated.count(MODULES_BLOCK_START) != 1 or updated.count(MODULES_BLOCK_END) != 1:
        raise ProgramError("Environment Modules shell configuration could not be verified")


def _remove_environment_modules_config(paths: ProgramPaths) -> None:
    if not paths.shell_rc.exists():
        return
    try:
        contents = paths.shell_rc.read_text()
        updated = _without_marked_block(
            contents, MODULES_BLOCK_START, MODULES_BLOCK_END
        )
        if updated != contents:
            paths.shell_rc.write_text(updated)
    except OSError as error:
        raise ProgramError(
            f"could not remove Environment Modules from {paths.shell_rc}: {error}"
        ) from error


def _install_zen_binding(paths: ProgramPaths) -> None:
    target = _zen_bindings_path(paths)
    try:
        binding = load_app_config().browser_new_window
        contents = target.read_text() if target.exists() else ""
        contents = _without_marked_block(contents, ZEN_BINDING_START, ZEN_BINDING_END)
        block = (
            f"{ZEN_BINDING_START}\n"
            '-- Window Sync is disabled in the managed Zen profile, so new windows stay independent.\n'
            f'hl.unbind("{binding}")\n'
            f'o.bind("{binding}", "Zen (new window)", '
            '"uwsm-app -- zen-browser --new-window about:newtab")\n'
            f"{ZEN_BINDING_END}\n"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents.rstrip() + "\n\n" + block if contents.strip() else block)
    except (OSError, AppConfigError) as error:
        raise ProgramError(f"could not configure Zen keybinding in {target}: {error}") from error


def _install_zen_profile_config(paths: ProgramPaths) -> None:
    profile = _zen_profile_path(paths)
    if profile is None:
        return
    target = profile / "user.js"
    try:
        contents = target.read_text() if target.exists() else ""
        contents = _without_marked_block(contents, ZEN_PREF_START, ZEN_PREF_END)
        block = (
            f"{ZEN_PREF_START}\n"
            'user_pref("zen.window-sync.enabled", false);\n'
            f"{ZEN_PREF_END}\n"
        )
        target.write_text(contents.rstrip() + "\n\n" + block if contents.strip() else block)
    except OSError as error:
        raise ProgramError(f"could not configure Zen profile in {target}: {error}") from error


def _remove_zen_binding(paths: ProgramPaths) -> None:
    target = _zen_bindings_path(paths)
    if not target.exists():
        return
    try:
        contents = target.read_text()
        updated = _without_marked_block(contents, ZEN_BINDING_START, ZEN_BINDING_END)
        if updated != contents:
            target.write_text(updated)
    except OSError as error:
        raise ProgramError(f"could not remove Zen keybinding from {target}: {error}") from error


def _remove_zen_profile_config(paths: ProgramPaths) -> None:
    profile = _zen_profile_path(paths)
    if profile is None:
        return
    target = profile / "user.js"
    if not target.exists():
        return
    try:
        contents = target.read_text()
        updated = _without_marked_block(contents, ZEN_PREF_START, ZEN_PREF_END)
        if updated != contents:
            target.write_text(updated)
    except OSError as error:
        raise ProgramError(f"could not remove Zen profile configuration from {target}: {error}") from error


def _vscode_keybindings_path(paths: ProgramPaths) -> Path:
    config_home = paths.config_home or paths.shell_rc.parent / ".config"
    return config_home / "Code" / "User" / "keybindings.json"


def _install_vscode_clipboard_bindings(paths: ProgramPaths) -> None:
    target = _vscode_keybindings_path(paths)
    block = f'''  {VSCODE_START}
  {{
    "key": "ctrl+c",
    "command": "workbench.action.terminal.copySelection",
    "when": "terminalFocus && terminalTextSelected"
  }},
  {{
    "key": "ctrl+v",
    "command": "workbench.action.terminal.paste",
    "when": "terminalFocus"
  }},
  {VSCODE_END}'''
    try:
        contents = target.read_text() if target.exists() else "[\n]\n"
        if contents.count(VSCODE_START) != contents.count(VSCODE_END):
            raise ProgramError("incomplete managed VS Code clipboard block")
        if VSCODE_START in contents:
            begin = contents.index(VSCODE_START)
            finish = contents.index(VSCODE_END, begin) + len(VSCODE_END)
            updated = contents[:begin] + block.lstrip() + contents[finish:]
        else:
            opening, closing = contents.find("["), contents.rfind("]")
            if opening < 0 or closing < opening:
                raise ProgramError("VS Code keybindings must contain a JSON array")
            updated = contents[: opening + 1] + "\n" + block + contents[opening + 1 :]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(updated)
    except OSError as error:
        raise ProgramError(f"could not configure VS Code keybindings in {target}: {error}") from error


def _remove_vscode_clipboard_bindings(paths: ProgramPaths) -> None:
    target = _vscode_keybindings_path(paths)
    if not target.exists():
        return
    try:
        contents = target.read_text()
        updated = _without_marked_block(contents, VSCODE_START, VSCODE_END)
        if updated != contents:
            target.write_text(updated)
    except OSError as error:
        raise ProgramError(f"could not remove VS Code keybindings from {target}: {error}") from error


def _install_thunderbird_binding(paths: ProgramPaths) -> None:
    target = _zen_bindings_path(paths)
    try:
        apps = load_app_config()
        contents = target.read_text() if target.exists() else ""
        contents = _without_marked_block(contents, MAIL_BINDING_START, MAIL_BINDING_END)
        block = (
            f'{MAIL_BINDING_START}\n'
            f'hl.unbind("{apps.mail_open}")\n'
            f'hl.unbind("{apps.mail_compose}")\n'
            f'o.bind("{apps.mail_open}", "Email", "uwsm-app -- thunderbird")\n'
            f'o.bind("{apps.mail_compose}", "New email", "uwsm-app -- thunderbird -compose")\n'
            f'{MAIL_BINDING_END}\n'
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents.rstrip() + "\n\n" + block if contents.strip() else block)
    except (OSError, AppConfigError) as error:
        raise ProgramError(f"could not configure Thunderbird keybindings in {target}: {error}") from error


def _remove_thunderbird_binding(paths: ProgramPaths) -> None:
    target = _zen_bindings_path(paths)
    if not target.exists():
        return
    try:
        target.write_text(
            _without_marked_block(
                target.read_text(), MAIL_BINDING_START, MAIL_BINDING_END
            )
        )
    except OSError as error:
        raise ProgramError(f"could not remove Thunderbird keybindings from {target}: {error}") from error


def _confirm(stdin: TextIO, stdout: TextIO) -> bool:
    print("Continue with this installation plan? [y/N] ", end="", flush=True, file=stdout)
    return stdin.readline().strip().lower() in {"y", "yes"}


def _configure_latex_editor(paths: ProgramPaths) -> None:
    target = (paths.config_home or paths.shell_rc.parent / ".config") / "nvim/lua/config/options.lua"
    contents = target.read_text() if target.exists() else ""
    desired = 'vim.g.vimtex_view_method = "zathura"'
    lines = contents.splitlines()
    assignments = [i for i, line in enumerate(lines) if re.match(r"^\s*vim\.g\.vimtex_view_method\s*=", line)]
    if len(assignments) > 1:
        raise ProgramError(f"multiple VimTeX viewer assignments in {target}; resolve them first")
    if assignments:
        lines[assignments[0]] = desired
        updated = "\n".join(lines) + "\n"
    else:
        updated = contents + ("\n" if contents and not contents.endswith("\n") else "") + desired + "\n"
    if updated == contents:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = target.with_name(target.name + ".omarchy-setup.bak")
    if target.exists() and not backup.exists():
        shutil.copy2(target, backup)
    target.write_text(updated)
    if desired not in target.read_text().splitlines():
        raise ProgramError(f"VimTeX viewer configuration could not be verified: {target}")


def run_install(
    selection: str,
    *,
    paths: ProgramPaths,
    backend: Backend,
    assume_yes: bool,
    login: bool,
    set_defaults: bool,
    dry_run: bool,
    quiet: bool,
    stdin: TextIO,
    stdout: TextIO,
    progress: bool = True,
    install_only: bool = False,
    extra_conf: bool = False,
) -> int:
    if extra_conf and install_only:
        raise ProgramError("--extra-conf cannot be combined with --install-only")
    programs = resolve_programs(selection)
    display = ProgressDisplay(
        stdout, enabled=progress, quiet=quiet, total=len(programs) + 3
    )
    display.stage(1, "Checking Omarchy compatibility")
    version = backend.check_environment()
    display.stage(2, "Inspecting installed programs")
    installed = {program.name: backend.is_installed(program, paths) for program in programs}
    missing = [program for program in programs if not installed[program.name]]

    if not quiet:
        display.message(f"Omarchy {version}")
        for program in programs:
            state = "already installed" if installed[program.name] else "install"
            actions = [state]
            if extra_conf and program.name == "latex":
                actions.append("set Neovim VimTeX viewer to Zathura (back up existing options)")
            if set_defaults and not install_only and program.default_command is not None:
                actions.append("set default")
            if login and not install_only and program.login_command is not None:
                actions.append("open login")
            if program.onboarding_required and not installed[program.name]:
                actions.append("manual onboarding required")
            if not install_only and program.kind == "zen":
                actions.append("configure blank-window shortcut")
            display.message(f"  {program.label}: {', '.join(actions)}")

    if dry_run:
        display.stage(len(programs) + 3, "Dry run complete; no programs changed")
        if not quiet:
            print("Dry run complete; no programs changed or opened.", file=stdout)
        return 0

    has_configuration = not install_only and any(
        program.kind in {"zen", "vscode", "thunderbird", "proton-vpn", "environment-modules", "ovito"}
        for program in programs
    )
    has_actions = bool(missing) or has_configuration or (extra_conf and any(p.name == "latex" for p in programs)) or (
        not install_only and (login or set_defaults)
    )
    if has_actions and not assume_yes and not _confirm(stdin, stdout):
        if not quiet:
            print("Cancelled. No programs changed or opened.", file=stdout)
        return 0

    if any(program.packages for program in missing):
        display.message("Preparing Pacman repository databases.")
        backend.prepare_system_packages()

    total = len(programs)
    for index, program in enumerate(programs, start=1):
        if not installed[program.name]:
            display.stage(index + 2, f"Installing {program.label}")
            backend.install(program, paths, quiet=quiet)
        else:
            display.stage(index + 2, f"{program.label} already installed; skipping")

        if not install_only:
            backend.configure(program, paths)
        if not backend.is_installed(program, paths):
            raise ProgramError(f"{program.label} installation could not be verified")
        if extra_conf and program.name == "latex":
            _configure_latex_editor(paths)

        if set_defaults and not install_only and program.default_command is not None:
            backend.set_default(program)
            if not quiet:
                display.message(f"      Set {program.label} as an Omarchy default.")
        if login and not install_only and program.login_command is not None:
            backend.launch_login(program)
            if not quiet:
                display.message(f"      Opened {program.label} login/onboarding.")

    display.stage(total + 3, "Program setup verified")
    if not quiet:
        print("Program setup complete.", file=stdout)
        if any(program.onboarding_required for program in missing):
            print(
                "WinApps integration is prepared. On a fresh setup, Windows "
                "credentials, first boot, and licensed applications still require "
                "local onboarding.",
                file=stdout,
            )
    return 0


def run_uninstall(
    selection: str,
    *,
    paths: ProgramPaths,
    backend: Backend,
    assume_yes: bool,
    dry_run: bool,
    quiet: bool,
    stdin: TextIO,
    stdout: TextIO,
    progress: bool = True,
) -> int:
    if selection == "all":
        raise ProgramError("uninstall requires one explicit program; 'all' is not supported")
    programs = resolve_programs(selection)
    program = programs[0]
    display = ProgressDisplay(stdout, enabled=progress, quiet=quiet, total=4)
    display.stage(1, "Checking Omarchy compatibility")
    version = backend.check_environment()
    display.stage(2, f"Inspecting {program.label}")
    installed = backend.is_installed(program, paths)

    if not quiet:
        display.message(f"Omarchy {version}")
        display.message(
            f"  {program.label}: {'uninstall integration' if installed else 'already absent'}"
        )
        display.message("  Application profiles and account data will be preserved.")

    if not installed:
        display.stage(4, f"{program.label} already absent; no changes")
        return 0
    if dry_run:
        display.stage(4, "Dry run complete; no programs changed")
        return 0
    if not assume_yes:
        print("Continue with this uninstall plan? [y/N] ", end="", flush=True, file=stdout)
        if stdin.readline().strip().lower() not in {"y", "yes"}:
            if not quiet:
                print("Cancelled. No programs changed.", file=stdout)
            return 0

    display.stage(3, f"Uninstalling {program.label}")
    backend.uninstall(program, paths, quiet=quiet)
    if backend.is_installed(program, paths):
        raise ProgramError(f"{program.label} uninstall could not be verified")
    display.stage(4, "Uninstall verified")
    if not quiet:
        print(f"{program.label} integration removed; user data was preserved.", file=stdout)
    return 0
