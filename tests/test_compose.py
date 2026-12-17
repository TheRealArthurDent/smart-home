"""docker-compose.yaml passes the secrets to the containers that need them, instead of setup.sh writing them into
config files (#7)."""

from pathlib import Path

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
    """Home Assistant verifies the services behind infrastructure's nginx (Ollama on deepthought) against the host's
    trust store, which holds the root CA (infrastructure's certificate_check role). REQUESTS_CA_BUNDLE replaces the
    bundle Home Assistant ships, so it names the whole system bundle, not the root CA alone. The directory is mounted,
    not the file, because update-ca-certificates replaces the file, which a file bind mount would not follow."""
    homeassistant = service("homeassistant")
    assert "/etc/ssl/certs:/etc/ssl/host-certs:ro" in homeassistant["volumes"]
    assert "REQUESTS_CA_BUNDLE=/etc/ssl/host-certs/ca-certificates.crt" in homeassistant["environment"]
    # Home Assistant builds its SSL contexts at start; certificate_check restarts it when the root CA changes
    assert homeassistant["labels"]["root-ca.restart-on-change"] == "true"
