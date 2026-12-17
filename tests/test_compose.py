"""docker-compose.yaml passes the secrets to the containers that need them, instead of setup.sh writing them into
config files (#7)."""

from pathlib import Path
import subprocess

import yaml

ROOT = Path(__file__).resolve().parents[1]


def service(name):
    return yaml.safe_load((ROOT / "docker-compose.yaml").read_text())["services"][name]


def test_restart_handlers_skip_a_compose_project_check_mode_has_not_written():
    """In --check, a first Ansible run doesn't create the compose dir, and Compose fails on a missing project_src.
    The handlers need the same guard as the "Ensure the stack is up" task (the container part can't run in Molecule)."""
    role = ROOT / "ansible" / "roles" / "smart_home"
    guard = "not (ansible_check_mode and smart_home_compose_file is changed)"
    tasks = yaml.safe_load((role / "tasks" / "main.yaml").read_text())
    compose_up = next(
        task for block in tasks for task in block.get("block", []) if task.get("name") == "Ensure the stack is up"
    )
    assert guard in compose_up["when"]
    for handler in yaml.safe_load((role / "handlers" / "main.yaml").read_text()):
        assert guard in handler["when"], handler["name"]


def test_mosquitto_keeps_its_data_in_a_named_volume():
    """Only the config comes from the host. The data lives in a volume, which restic backs up (/opt it doesn't), and
    the log goes to stderr (no log_dest in mosquitto.conf), so there's no host user or directory to manage."""
    mounts = service("mosquitto")["volumes"]
    assert mounts == ["/etc/docker/smart-home/mosquitto:/mosquitto/config:ro", "mosquitto-storage:/mosquitto/data"]
    compose = yaml.safe_load((ROOT / "docker-compose.yaml").read_text())
    assert "mosquitto-storage" in compose["volumes"]
    assert "log_dest" not in (ROOT / "setup" / "mosquitto" / "mosquitto.conf").read_text()


def test_compose_up_fails_on_containers_that_dont_come_up():
    """Without wait, `compose up` reports changed while a container crash-loops (once Grafana on testbench)."""
    tasks = yaml.safe_load((ROOT / "ansible" / "roles" / "smart_home" / "tasks" / "main.yaml").read_text())
    compose_up = next(
        task for block in tasks for task in block.get("block", []) if task.get("name") == "Ensure the stack is up"
    )
    assert compose_up["community.docker.docker_compose_v2"]["wait"] is True


def test_no_container_mounts_the_docker_socket():
    """A container that ever needs the Docker API reads it through infrastructure's socket proxy."""
    services = yaml.safe_load((ROOT / "docker-compose.yaml").read_text())["services"]
    mounting = [name for name, spec in services.items()
                if any(str(volume).startswith("/var/run/docker.sock") for volume in spec.get("volumes", []))]
    assert mounting == []


def test_iobroker_and_its_redis_are_gone():
    """Home Assistant took over every automation (#2); ioBroker, Node-RED (an ioBroker adapter) and the two Redis
    left the stack, and with them their env keys and the first start script."""
    stack = yaml.safe_load((ROOT / "docker-compose.yaml").read_text())
    assert not [s for s in stack["services"] if "iobroker" in s]
    assert not [v for v in stack["volumes"] if "iobroker" in v]
    env_keys = (ROOT / "setup" / ".env.example").read_text()
    for key in ("IOBROKER_STATES_REDIS_PORT", "IOBROKER_OBJECTS_REDIS_PORT", "GITHUB_USER", "GITHUB_EMAIL"):
        assert key not in env_keys, key
    assert not (ROOT / "setup" / "iobroker").exists()


def test_influxdb_telegraf_and_grafana_are_gone():
    """Home Assistant's dashboards and alerts replaced the old Grafana (#2); the history in InfluxDB isn't migrated.
    InfluxDB, Telegraf and Grafana left the stack, with their volumes, env keys, config and dashboards."""
    stack = yaml.safe_load((ROOT / "docker-compose.yaml").read_text())
    for name in ("influxdb", "telegraf", "grafana"):
        assert name not in stack["services"], name
    assert not [v for v in stack["volumes"] if v.startswith(("influxdb", "grafana"))]
    env_keys = (ROOT / "setup" / ".env.example").read_text()
    for key in ("INFLUXDB_ADMIN_PASSWORD", "INFLUXDB_READ_PASSWORD", "INFLUXDB_WRITE_PASSWORD", "GRAFANA_PASSWORD",
                "MOSQUITTO_PASSWD"):
        assert key not in env_keys, key
    for path in ("setup/telegraf", "grafana-provisioning", ".github/workflows/grafana-dashboard-lint.yaml"):
        assert not (ROOT / path).exists(), path


def test_home_assistant_gets_time_to_shut_down_cleanly():
    """With Docker's default 10 s, Home Assistant is killed before the recorder closes its SQLite database, and every
    restart logs an unclean shutdown."""
    assert service("homeassistant")["stop_grace_period"] == "2m"


def test_home_assistant_trusts_the_private_root_ca():
    """Home Assistant verifies the services behind infrastructure's nginx (Ollama on deepthought) against certifi's
    bundle. At start, the entrypoint appends the host's local CAs (infrastructure's certificate_check role) to it.
    REQUESTS_CA_BUNDLE would do the same, but requests lets it override verify=False, which broke fritzconnection
    against the FRITZ!Box's self-signed certificate. The directory is mounted, not the file, because a file bind
    mount wouldn't follow a replaced file."""
    homeassistant = service("homeassistant")
    assert "/usr/local/share/ca-certificates:/usr/local/share/host-ca:ro" in homeassistant["volumes"]
    assert not any(e.startswith("REQUESTS_CA_BUNDLE") for e in homeassistant["environment"])
    assert homeassistant["entrypoint"][-1].rstrip().endswith("exec /init")
    # Home Assistant builds its SSL contexts at start; certificate_check restarts it when the root CA changes
    assert homeassistant["labels"]["root-ca.restart-on-change"] == "true"


def run_entrypoint(tmp_path, bundle):
    """Runs the entrypoint's script with python3 stubbed to name the given bundle, up to the exec."""
    script = service("homeassistant")["entrypoint"][-1]
    script = script.replace("$$", "$").replace("/usr/local/share/host-ca", str(tmp_path / "ca"))
    script = script.replace("exec /init", "exit 0")
    stub = tmp_path / "bin" / "python3"
    stub.parent.mkdir(exist_ok=True)
    stub.write_text(f"#!/bin/sh\necho {bundle}\n")
    stub.chmod(0o755)
    env = {"PATH": f"{stub.parent}:/usr/bin:/bin"}
    return subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True, text=True, check=True)


ROOT_CA = "-----BEGIN CERTIFICATE-----\nTESTROOTCA\n-----END CERTIFICATE-----\n"
PUBLIC_CA = "-----BEGIN CERTIFICATE-----\nPUBLICCA\n-----END CERTIFICATE-----\n"


def test_the_entrypoint_appends_the_host_cas_to_certifis_bundle_once(tmp_path):
    """A restart keeps the container's files, so a second start must not append the CA again."""
    (tmp_path / "ca").mkdir()
    (tmp_path / "ca" / "home-root-ca.crt").write_text(ROOT_CA)
    bundle = tmp_path / "cacert.pem"
    bundle.write_text(PUBLIC_CA)

    run_entrypoint(tmp_path, bundle)
    run_entrypoint(tmp_path, bundle)

    assert bundle.read_text() == PUBLIC_CA + ROOT_CA


def test_the_entrypoint_starts_without_host_cas(tmp_path):
    (tmp_path / "ca").mkdir()
    bundle = tmp_path / "cacert.pem"
    bundle.write_text(PUBLIC_CA)

    run_entrypoint(tmp_path, bundle)

    assert bundle.read_text() == PUBLIC_CA
