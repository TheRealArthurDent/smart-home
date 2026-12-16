"""The stack's passwords reach the containers and the role as files, not through the env file (homelab-security#1).

infrastructure's secrets role writes them from KeePass to /etc/docker/smart-home/secrets/, root-owned, 0600: deCONZ
reads its VNC password through DECONZ_VNC_PASSWORD_FILE, Home Assistant its !secret values from the secrets.yaml
mounted into /config, and the role hashes the Mosquitto passwords from their files. A file is taken as it is: no
interpolation, no quoting.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "ansible" / "roles" / "smart_home"
SECRETS_DIR = "/etc/docker/smart-home/secrets"


def compose():
    return yaml.safe_load((ROOT / "docker-compose.yaml").read_text())


def defaults():
    return yaml.safe_load((ROLE / "defaults" / "main.yaml").read_text())


def tasks():
    return yaml.safe_load((ROLE / "tasks" / "main.yaml").read_text())


def env_example_keys():
    lines = (ROOT / "setup" / ".env.example").read_text().splitlines()
    return {line.split("=", 1)[0] for line in lines if "=" in line and not line.lstrip().startswith("#")}


def test_deconz_reads_its_vnc_password_from_a_secret():
    deconz = compose()["services"]["deconz"]
    assert deconz["secrets"] == ["deconz_vnc_password"]
    assert "DECONZ_VNC_PASSWORD_FILE=/run/secrets/deconz_vnc_password" in deconz["environment"]
    assert not [v for v in deconz["environment"] if v.startswith("DECONZ_VNC_PASSWORD=")]
    assert compose()["secrets"]["deconz_vnc_password"] == {"file": f"{SECRETS_DIR}/deconz_vnc_password"}
    assert "DECONZ_VNC_PASSWORD" not in env_example_keys()


def test_home_assistant_reads_its_secrets_yaml_from_infrastructure():
    service = compose()["services"]["homeassistant"]
    assert f"{SECRETS_DIR}/homeassistant_secrets.yaml:/config/secrets.yaml:ro" in service["volumes"]
    assert not [v for v in service["environment"] if "DISCORD" in v]
    assert "HOMEASSISTANT_DISCORD_WEBHOOK_URL" not in env_example_keys()


def test_mosquitto_passwords_come_from_their_secret_files():
    users = defaults()["smart_home_mosquitto_users"]
    assert users == [
        {"name": "mosquitto", "secret": "mosquitto_password"},
        {"name": "homeassistant", "secret": "mosquitto_homeassistant_password"},
        {"name": "shelly", "secret": "mosquitto_shelly_password"},
        {"name": "deepthought", "secret": "mosquitto_deepthought_password"},
    ]
    read = next(t for t in tasks() if t["name"] == "Read the Mosquitto passwords")
    assert read["ansible.builtin.slurp"]["src"] == "{{ smart_home_secrets_dir }}/{{ item.secret }}"
    assert read["no_log"] is True
    remember = next(t for t in tasks() if t["name"] == "Remember the Mosquitto passwords")
    # The file as it is, no parsing
    assert "item.content | b64decode" in remember["ansible.builtin.set_fact"]["smart_home_mosquitto_passwords"]
    assert "dotenv" not in (ROLE / "tasks" / "main.yaml").read_text()
    assert not (ROLE / "filter_plugins" / "dotenv.py").exists()
    # Telegraf, the last one to read a Mosquitto password from the env file, left the stack (#2)
    assert not [key for key in env_example_keys() if key.startswith("MOSQUITTO")]


def test_the_role_checks_every_secret_file_before_it_deploys():
    assert defaults()["smart_home_secrets_dir"] == "{{ smart_home_dir }}/secrets"
    assert sorted(defaults()["smart_home_secret_files"]) == sorted([
        "deconz_vnc_password", "mosquitto_password", "mosquitto_homeassistant_password", "mosquitto_shelly_password",
        "mosquitto_deepthought_password", "homeassistant_secrets.yaml"])
    names = [t["name"] for t in tasks()]
    check = names.index("Ensure every secret file is there")
    assert names.index("Stat the secret files") < check < names.index("Read the Mosquitto passwords")
    assert_task = tasks()[check]["ansible.builtin.assert"]
    for condition in ("item.stat.exists", "item.stat.isreg", "item.stat.size > 0", "item.stat.uid == 0"):
        assert condition in assert_task["that"], condition
    assert "secrets.yaml" in assert_task["fail_msg"]


def test_alerts_use_the_webhook_from_the_secrets_file():
    """The CI check gives Home Assistant a secrets.yaml with a dummy webhook, like the one infrastructure writes."""
    workflow = (ROOT / ".github" / "workflows" / "homeassistant.yaml").read_text()
    assert "discord_webhook_url: https://discord.invalid/" in workflow
    # The FRITZ!Box user that wakes deepthought (packages/deepthought.yaml)
    assert "fritzbox_username: test" in workflow and "fritzbox_password: test" in workflow
    assert "HOMEASSISTANT_DISCORD_WEBHOOK_URL" not in workflow


def run_role_until_the_secrets(tmp_path, secrets_dir):
    """Runs the role on localhost with an env file in place; it stops at the secret files or after them."""
    import subprocess

    env_file = tmp_path / "stack.env"
    env_file.write_text("X=1\n")
    playbook = tmp_path / "play.yaml"
    playbook.write_text(yaml.safe_dump([{"name": "Role", "hosts": "localhost", "connection": "local",
                                         "gather_facts": False, "roles": ["smart_home"]}]))
    ansible_dir = ROOT / "ansible"
    return subprocess.run(
        ["ansible-playbook", "-i", "localhost,", str(playbook), "-e",
         yaml.safe_dump({"smart_home_env_file": str(env_file), "smart_home_secrets_dir": str(secrets_dir)},
                        default_flow_style=True)],
        cwd=ansible_dir, env={"ANSIBLE_ROLES_PATH": str(ansible_dir / "roles"), "PATH": subprocess.os.environ["PATH"]},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, check=False)


def test_the_role_names_a_missing_secret_file_and_never_any_content(tmp_path):
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    for name in ("deconz_vnc_password", "mosquitto_password", "mosquitto_homeassistant_password"):
        (secrets_dir / name).write_text(f"LEAKCANARY-{name}")
    result = run_role_until_the_secrets(tmp_path, secrets_dir)
    assert result.returncode != 0
    assert f"{secrets_dir}/homeassistant_secrets.yaml is missing, empty or not owned by root" in result.stdout
    assert "LEAKCANARY" not in result.stdout + result.stderr


def test_the_role_refuses_an_empty_secret_file(tmp_path):
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    for name in defaults()["smart_home_secret_files"]:
        (secrets_dir / name).write_text("" if name == "mosquitto_password" else "x")
    result = run_role_until_the_secrets(tmp_path, secrets_dir)
    assert result.returncode != 0
    assert f"{secrets_dir}/mosquitto_password is missing, empty or not owned by root" in result.stdout
