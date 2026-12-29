import os
from unittest.mock import MagicMock

import pytest
from ansible_collections.cloud.terraform.plugins.module_utils.terraform_commands import (
    TerraformCommands,
    resolve_binary_path,
)
from ansible_collections.cloud.terraform.plugins.module_utils.utils import get_outputs


@pytest.fixture
def start_dir(tmp_path, monkeypatch):
    """Ansible is started in tmp_path/repo, the Terraform project is a subdirectory."""
    repo = tmp_path / "repo"
    (repo / "terraform" / "bin").mkdir(parents=True)
    monkeypatch.chdir(repo)
    return repo


@pytest.mark.parametrize(
    "binary_path",
    ["terraform", "tofu", "/usr/local/bin/terraform", ""],
)
def test_bare_names_and_absolute_paths_are_unchanged(start_dir, binary_path):
    assert resolve_binary_path(binary_path) == binary_path


@pytest.mark.parametrize(
    "binary_path",
    ["./tf.sh", "terraform/bin/tf.sh", "../repo/terraform/bin/tf.sh"],
)
def test_relative_paths_become_absolute(start_dir, binary_path):
    resolved = resolve_binary_path(binary_path)
    assert os.path.isabs(resolved)
    assert resolved == os.path.abspath(binary_path)


def test_commands_use_absolute_binary_when_cwd_is_project_path(start_dir):
    run_command = MagicMock(return_value=(0, "{}", ""))
    project_path = str(start_dir / "terraform")
    tf = TerraformCommands(run_command, project_path, "terraform/bin/tf.sh", False)

    tf._run("show", "-json", check_rc=False)

    called_command = run_command.call_args[0][0]
    assert called_command == [str(start_dir / "terraform" / "bin" / "tf.sh"), "show", "-json"]
    assert run_command.call_args[1]["cwd"] == project_path


def test_commands_keep_bare_binary_name(start_dir):
    run_command = MagicMock(return_value=(0, "{}", ""))
    tf = TerraformCommands(run_command, str(start_dir / "terraform"), "terraform", False)

    tf._run("show", "-json", check_rc=False)

    assert run_command.call_args[0][0] == ["terraform", "show", "-json"]


def test_get_outputs_uses_absolute_binary(start_dir):
    run_command = MagicMock(return_value=(0, "{}", ""))
    project_path = str(start_dir / "terraform")

    get_outputs(run_command, "terraform/bin/tf.sh", project_path, None, "json")

    assert run_command.call_args[0][0][0] == str(start_dir / "terraform" / "bin" / "tf.sh")
    assert run_command.call_args[1]["cwd"] == project_path
