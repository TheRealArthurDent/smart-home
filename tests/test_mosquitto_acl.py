"""Who may read and write which topics on Mosquitto (setup/mosquitto/acl).

The devices' user mosquitto and Home Assistant's keep full access. The Shellies with MQTT on (infrastructure's
shelly role, mqtt: true) publish as shelly below their own topic only; deepthought, which reads the test plug's
power, may only read that plug's status. A user without a section in the ACL file gets no topic at all.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACL = ROOT / "setup" / "mosquitto" / "acl"
CONF = ROOT / "setup" / "mosquitto" / "mosquitto.conf"
DEFAULTS = ROOT / "ansible" / "roles" / "smart_home" / "defaults" / "main.yaml"
TASKS = ROOT / "ansible" / "roles" / "smart_home" / "tasks" / "main.yaml"


def rules():
    """user -> [(access, topic)], from the user sections of the ACL file (no anonymous or pattern rules)."""
    result = {}
    user = None
    for line in ACL.read_text().splitlines():
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        if words[0] == "user":
            user = words[1]
            result[user] = []
        else:
            assert words[0] == "topic" and user, f"unexpected line outside a user section: {line}"
            assert len(words) == 3, f"topic lines name their access: {line}"
            result[user].append((words[1], words[2]))
    return result


def test_mosquitto_reads_the_acl_file():
    lines = [line.strip() for line in CONF.read_text().splitlines()]
    assert "acl_file /mosquitto/config/acl" in lines


def test_every_user_of_the_password_file_has_a_section():
    users = [user["name"] for user in yaml.safe_load(DEFAULTS.read_text())["smart_home_mosquitto_users"]]
    assert sorted(rules()) == sorted(users)


def test_devices_and_home_assistant_keep_full_access():
    assert rules()["mosquitto"] == [("readwrite", "#")]
    assert rules()["homeassistant"] == [("readwrite", "#")]


def test_the_shellies_write_only_below_their_own_topic():
    assert rules()["shelly"] == [("readwrite", "shelly-plug-testbench/#")]


def test_deepthought_only_reads_the_test_plug():
    assert rules()["deepthought"]
    for access, topic in rules()["deepthought"]:
        assert access == "read"
        assert topic.startswith("shelly-plug-testbench/")


def test_the_role_deploys_the_acl_file_for_mosquitto_only():
    tasks = yaml.safe_load(TASKS.read_text())
    copy = next(task for task in tasks if task["name"] == "Ensure the Mosquitto ACL file is present")
    args = copy["ansible.builtin.copy"]
    assert args["src"] == "{{ smart_home_repo_dir }}/setup/mosquitto/acl"
    assert args["dest"] == "{{ smart_home_dir }}/mosquitto/acl"
    # Mosquitto reads it after dropping privileges, like the password file
    assert args["owner"] == "{{ smart_home_mosquitto_uid }}"
    assert args["mode"] == "0600"
    assert copy["notify"] == "Restart mosquitto"
