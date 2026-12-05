"""Cheap packaging guards; real container acceptance runs separately in CI."""
import importlib.util
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_startup_code_and_parent_directories_are_read_only_image_assets():
    image = (ROOT / "Dockerfile").read_text()
    assert "COPY --chown=root:root app/ ./app/" in image
    assert "COPY --chown=root:root scripts/ ./scripts/" in image
    assert "RUN chown root:root /app" in image
    assert "chmod -R go-w /app" in image
    assert "COPY --chown=root:root entrypoint.sh /entrypoint.sh" in image
    assert "RUN chmod 755 /entrypoint.sh" in image
    assert "--chown=appuser:appuser /src/frontend/build/ /app/app/static/" not in image
    entrypoint = (ROOT / "entrypoint.sh").read_text()
    assert not re.search(r"chown[^\n]*appuser[^\n]*/app(?:[ /]|$)", entrypoint)
    assert "SHUFFLE_CONTAINER_PATH=$PATH" in entrypoint
    assert 'export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"' in entrypoint
    assert 'exec /usr/local/bin/python3 -I -B -u /app/docker/container_runtime.py' in entrypoint
    assert "npm install" not in entrypoint
    assert entrypoint.index('export PATH=') < entrypoint.index('require_bundled_tools "$@"')
    assert not re.search(r"(?m)^\s*chown ", entrypoint)
    assert 'usermod -o -u "$PUID" -d / appuser' in entrypoint
    assert entrypoint.index("container_runtime.py remap-home") < entrypoint.index('# Only modify user')
    home_repair = '[ "$(getent passwd appuser | cut -d: -f6)" = /home/appuser ] || usermod -d /home/appuser appuser'
    assert home_repair in entrypoint
    assert entrypoint.index(home_repair) > entrypoint.index('UID/GID already correct')
    assert "/home/appuser/.local/bin /home/appuser/chrome-profile" in image
    assert "cp /root/.config/gh" not in entrypoint
    assert "/usr/bin/tar --no-same-owner -C /home/appuser/.config/gh -xf -" in entrypoint


def test_docker_supervisor_owns_signals_and_persistent_storage():
    image = (ROOT / "Dockerfile").read_text()
    assert 'ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]' in image
    assert "COPY docker/container_runtime.py docker/application_updates.py docker/update_contract.py ./docker/" in image
    assert "COPY desktop/build/application-update-key.pem ./docker/application-update-key.pem" in image
    assert "ARG APPLICATION_SEQUENCE=0" in image
    assert 'VOLUME ["/data"]' in image
    assert "ENV DATA_DIR=/data" in image
    assert "EXPOSE 5432" not in image
    assert "/health/ready" in image


def test_image_startup_does_not_require_network_package_installation():
    entrypoint = (ROOT / "entrypoint.sh").read_text()
    compose = (ROOT / "docker-compose.yml").read_text()
    # Updates arrive by pulling a new image: no AUTO_UPDATE switch anywhere and
    # no package-manager upgrades at boot.
    assert "AUTO_UPDATE" not in compose
    assert "AUTO_UPDATE" not in entrypoint
    assert "apt-get" not in entrypoint
    # Container start installs no provider CLI: the owner does, in Settings.
    assert "install-claude-cli" not in entrypoint
    assert "claude.ai/install" not in entrypoint
    assert not (ROOT / "docker" / "install-claude-cli.sh").exists()
    # The install the owner asked for still survives a new image.
    assert "local-home:/home/appuser/.local" in compose
    assert "DATABASE_URL=${DATABASE_URL:-}" not in compose
    assert "DATABASE_MODE=${DATABASE_MODE:-auto}" not in compose


# --- The image/source contract (docker/update_contract.py, #1821) ------------

_spec = importlib.util.spec_from_file_location("shuffle_update_contract", ROOT / "docker" / "update_contract.py")
contract = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(contract)


def test_base_1_releases_publish_the_string_installed_images_compare():
    # The fingerprint today's images carry (#1821); never change it.
    assert contract.LEGACY_RUNTIME == "dd0de098e53ad234da2d74984419505c0eee7be6a2effde68e06cdc199f95d0c"
    assert contract.runtime(("base-1",)) == contract.LEGACY_RUNTIME
    assert contract.runtime(()) == contract.LEGACY_RUNTIME
    assert contract.manifest_fields()["runtime"] == contract.LEGACY_RUNTIME


def test_a_new_requirement_publishes_a_string_no_older_image_matches():
    more = contract.runtime(("base-1", "python-3.13"))
    assert more != contract.LEGACY_RUNTIME
    assert more == contract.runtime(("python-3.13", "base-1", "base-1"))
    assert more != contract.runtime(("base-1", "node-24"))


def test_declarations_are_consistent_and_the_pin_is_current(capsys):
    assert contract.validate() == []
    assert contract.main(["--check"]) == 0, capsys.readouterr().err
    assert contract.image_inputs_digest(contract._reader(ROOT)) == contract.IMAGE_INPUTS_PIN


def test_the_image_records_what_it_provides():
    record = contract.image_record("a" * 40, "7")
    assert record == {"format": 2, "revision": "a" * 40, "sequence": 7, "runtime": contract.LEGACY_RUNTIME,
                      "provides": sorted(contract.PROVIDES)}
    assert set(contract.REQUIRES) <= set(record["provides"])
    assert json.loads(json.dumps(contract.manifest_fields())) == {
        "runtime": contract.LEGACY_RUNTIME, "requires": sorted(contract.REQUIRES),
        "recommends": sorted(contract.RECOMMENDS)}


def test_overlay_publication_requires_both_architectures_and_bootstrap(monkeypatch):
    monkeypatch.setitem(contract.CAPABILITIES, "node-24", "Node 24")
    monkeypatch.setattr(contract, "REQUIRES", ("base-1", "node-24"))
    overlays = [{"capability": "node-24", "platform": "linux-x86_64"}]
    monkeypatch.setattr(contract, "OVERLAYS", overlays)
    assert any("both architectures" in error for error in contract.validate())
    overlays.append({"capability": "node-24", "platform": "linux-aarch64"})
    assert contract.validate() == []
    fields = contract.manifest_fields()
    assert fields["overlays"] == overlays
    record = contract.image_record("a" * 40, 1)
    assert record["overlays"] == overlays
    assert "node-24" not in record["provides"], "delivery metadata must not pretend the image baked the runtime"
    assert fields["requires"] == ["base-1", "node-24", "runtime-overlays-v1"]
    assert fields["runtime"] != contract.LEGACY_RUNTIME


@pytest.mark.parametrize(("names", "message"), [
    ({"REQUIRES": ("base-1", "python-3.13")}, "CAPABILITIES does not describe"),
    ({"RECOMMENDS": ("Python 3.13",)}, "CAPABILITIES does not describe"),
])
def test_undeclared_capabilities_are_errors(monkeypatch, names, message):
    for name, value in names.items():
        monkeypatch.setattr(contract, name, value)
    assert any(message in error for error in contract.validate())


def test_requiring_what_new_images_would_not_provide_is_an_error(monkeypatch):
    monkeypatch.setitem(contract.CAPABILITIES, "python-3.13", "Python 3.13")
    monkeypatch.setattr(contract, "REQUIRES", ("base-1", "python-3.13"))
    assert any("would not provide" in error for error in contract.validate())
    monkeypatch.setattr(contract, "PROVIDES", (*contract.PROVIDES, "python-3.13"))
    assert contract.validate() == []


def test_updates_carry_the_supervisor_files_they_hand_over_to():
    from scripts import source_archive
    assert "docker" in source_archive.RUNTIME_PATHS
