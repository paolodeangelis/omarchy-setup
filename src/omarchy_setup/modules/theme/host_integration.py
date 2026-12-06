"""Version-pinned host adapters; applied to staging, never /usr/share/omarchy."""
from pathlib import Path
import hashlib
import shutil


SUPPORTED = {
    "shell.qml": {
        "4a4b7694e5b9e0bd952ce0efa2d6dc2cea44cdfa98cc2f442e40fe41cbc1beab",
        "1c390bb1703a8372a7d3a614bc44513b6cc91eee21f4bd507198e8601310e617",
        "d6d99af10ca020ca2c578bc7f67bf674d954efc206012a71af6769c662c37c37",
        "a4b943244aa023c10f1af4dc933d86903e7b2adc2540326b9031f6b64a8608f2",
    },
    "services/PluginShellApi.qml": {
        "ff0cb5ec5fcdda0b21af447b11f07a24e065a3557796639364109aaa2ce5c763",
        "640f250d49a20e69548e93a589e6f11840e1551e5a1af1d968fe11d6ade22558",
        "cca951b30c6e6d206b60e8f418b4124ab692be4365a96f20261437ae53f69453",
    },
    "Commons/Util.qml": {
        "6894c63190973b5dbe50b13b3f7a99dd5770e143699f3aae1650fb65ca3ebe9b",
        "f252d02a43c9ae10d394e1a2e9349a74a81e1c83021314299b182d58c21f3cf6",
        "7af23c9e3b0aa5cae7cd01f9b4faf11457448b8c050440150510ee48b87d057f",
    },
    "plugins/notifications/Service.qml": {
        "11665542e70df80ccd3c785a6143dee2daefd2082e4f75c740adc2c9947cf7c2",
        "35a5dfcad2687af5201bf9ec52faadad9b4a5000fb74e43756ed02299385c6b6",
        "d299624a7747741f424ad209b343373a9a5f33cf5b28cd453a4338e26cb271ac",
    },
}


def validate_sources(shell: Path) -> None:
    for name, expected in SUPPORTED.items():
        source = shell / name
        if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() not in expected:
            raise ValueError(f"unvalidated Omarchy host interface: {name}; keep the working shell")


def _replace(path: Path, old: str, new: str) -> None:
    source = path.read_text()
    if source.count(old) != 1:
        raise ValueError(f"ambiguous Omarchy compatibility marker: {path.name}")
    path.write_text(source.replace(old, new, 1))


def install(shell: Path, templates: Path) -> None:
    validate_sources(shell)
    for name in ("ArtworkInfo.qml", "ArtworkInfoIcon.svg"):
        shutil.copy2(templates / name, shell / "services" / name)
    legacy_source_dir_filter = "    delete copy.__sourceDir\n"
    if legacy_source_dir_filter in (shell / "shell.qml").read_text():
        _replace(shell / "shell.qml", legacy_source_dir_filter,
                 "    // Preserve bundled script discovery for third-party plugins.\n")
    _replace(shell / "shell.qml", "ShellRoot {\n  id: shell\n",
             "ShellRoot {\n  id: shell\n\n  ArtworkInfo { }\n")
    _replace(shell / "shell.qml",
             "  property bool userConfigUnreadable: false\n",
             "  property bool userConfigUnreadable: false\n"
             "  property int userConfigLoadError: FileViewError.Success\n")
    _replace(shell / "shell.qml",
             "    userConfigUnreadable = !!userText.trim() && !user\n",
             "    var readFailed = userConfigLoadError !== FileViewError.Success "
             "&& userConfigLoadError !== FileViewError.FileNotFound\n"
             "    userConfigUnreadable = readFailed || (!!userText.trim() && !user)\n")
    _replace(shell / "shell.qml",
             "    id: defaultsFile\n"
             "    path: shell.defaultsPath\n",
             "    id: defaultsFile\n"
             "    path: shell.defaultsPath\n"
             "    blockLoading: true\n")
    _replace(shell / "shell.qml",
             "    id: userConfigFile\n"
             "    path: shell.userConfigPath\n",
             "    id: userConfigFile\n"
             "    path: shell.userConfigPath\n"
             "    blockLoading: true\n")
    _replace(shell / "shell.qml",
             "    atomicWrites: true\n"
             "    printErrors: false\n"
             "    onLoaded: shell.applyShellConfig()\n"
             "    onLoadFailed: function(error) { shell.applyShellConfig() }\n",
             "    atomicWrites: true\n"
             "    printErrors: false\n"
             "    onLoaded: {\n"
             "      shell.userConfigLoadError = FileViewError.Success\n"
             "      shell.applyShellConfig()\n"
             "    }\n"
             "    onLoadFailed: function(error) {\n"
             "      shell.userConfigLoadError = error\n"
             "      shell.applyShellConfig()\n"
             "    }\n")
    _replace(shell / "shell.qml",
             "  Component.onCompleted: {\n"
             "    console.log(\"omarchy-shell paths\",\n",
             "  Component.onCompleted: {\n"
             "    // Resolve configuration before plugin discovery can mutate it.\n"
             "    shell.loadDefaults(defaultsFile.text())\n"
             "    console.log(\"omarchy-shell paths\",\n")
    util = shell / "Commons" / "Util.qml"
    util_text = util.read_text()
    replacements = 0
    for old, new in (
        ('["bash", "-lc", command]', '["bash", "-c", command]'),
        ('["bash", "-lc", \'exec "$@"\', "bash"]',
         '["bash", "-c", \'exec "$@"\', "bash"]'),
        ('["env", "-u", "MALLOC_CONF", "bash", "-lc", command]',
         '["env", "-u", "MALLOC_CONF", "bash", "-c", command]'),
        ('["env", "-u", "MALLOC_CONF", "bash", "-lc", \'exec "$@"\', "bash"]',
         '["env", "-u", "MALLOC_CONF", "bash", "-c", \'exec "$@"\', "bash"]'),
    ):
        if old in util_text:
            util_text = util_text.replace(old, new, 1)
            replacements += 1
    if replacements != 2:
        raise ValueError("ambiguous Omarchy compatibility marker: Util.qml")
    util.write_text(util_text)
    notification_service = shell / "plugins/notifications/Service.qml"
    modern_notification_marker = (
        "  function marginsFor(screenName) {\n"
        "    return Delivery.deckMargins(barPosition, Delivery.barThickness(barRef, screenName, defaultBarSize), Style.gapsOut)\n"
        "  }"
    )
    legacy_notification_marker = (
        "      readonly property var popupPlacement: NotificationLogic.popupPlacement(\n"
        "        service.barPosition, service.barClearance, Style.gapsOut)"
    )
    if modern_notification_marker in notification_service.read_text():
        _replace(notification_service,
             modern_notification_marker,
             "  function marginsFor(screenName) {\n"
             "    if (barRef && barRef.notificationPlacement !== undefined)\n"
             "      return barRef.notificationPlacement.margins\n"
             "    return Delivery.deckMargins(barPosition, Delivery.barThickness(barRef, screenName, defaultBarSize), Style.gapsOut)\n"
             "  }")
    elif legacy_notification_marker in notification_service.read_text():
        _replace(notification_service,
             legacy_notification_marker,
             "      readonly property var popupPlacement: service.shell && service.shell.bar\n"
             "        && service.shell.bar.notificationPlacement !== undefined\n"
             "        ? service.shell.bar.notificationPlacement\n"
             "        : NotificationLogic.popupPlacement(\n"
             "            service.barPosition, service.barClearance, Style.gapsOut)")
