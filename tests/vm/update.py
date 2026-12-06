"""Adapt only terminal lifecycle for the disposable guest's official updater."""
import os
from pathlib import Path
import subprocess
import tempfile


def adapt_update(source):
    reboot = '    "$OMARCHY_PATH/bin/omarchy-update-restart" --reboot-only\n'
    if source.count(reboot) != 1:
        raise RuntimeError("updater reboot lifecycle changed; review CI adapter")
    return source.replace(
        reboot,
        "    echo 'CI: reboot deferred to the VM harness; post-reboot checks are required'\n",
        1,
    )


def main():
    if subprocess.check_output(["hostname"], text=True).strip() not in {"omarchy-test", "omarchy-vm"}:
        raise RuntimeError("requires disposable acceptance guest")
    subprocess.run(["systemd-detect-virt", "--vm"], check=True)
    root = Path("/usr/share/omarchy")
    source = adapt_update((root / "bin/omarchy-update").read_text())
    # guest.sh tees output into /tmp/omarchy-update.log before this starts.
    # Keep the existing authorized TTY instead of creating another with script.
    environment = dict(os.environ, OMARCHY_UPDATE_LOGGED="1", OMARCHY_PATH=str(root))
    environment["PATH"] = str(root / "bin") + ":" + os.environ["PATH"]
    with tempfile.TemporaryDirectory(prefix="omarchy-ci-update-") as directory:
        updater = Path(directory) / "update"
        updater.write_text(source)
        updater.chmod(0o700)
        result = subprocess.run([str(updater), "-y"], env=environment)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
