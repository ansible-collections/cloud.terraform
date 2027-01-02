# -*- coding: utf-8 -*-

# Copyright: Ansible Project
# GNU General Public License v3.0+ (see COPYING or https://www.gnu.org/licenses/gpl-3.0.txt)


import json
import os
import random
import string
import time
from typing import Any, Dict, Optional
from unittest.mock import ANY, MagicMock, call

import pytest
from ansible.inventory.data import InventoryData
from ansible.module_utils._text import to_text
from ansible.plugins.cache import CachePluginAdjudicator
from ansible.template import Templar
from ansible_collections.cloud.terraform.plugins.inventory.terraform_state import (
    PROVIDERS_CONFIG,
    TERRAFORM_STATE_FILE_SUPPORT_VERSION,
    InventoryModule,
    TerraformError,
    filter_instances,
    get_preferred_hostname,
    get_tag_hostname,
    parse_provider_from_state_file_resource,
    purge_backend_config,
    resources_to_cache,
    write_terraform_config,
)
from ansible_collections.cloud.terraform.plugins.module_utils.models import (
    TerraformState,
    TerraformStateResource,
    TerraformStateResourceInstance,
)

# from plugins.module_utils.errors import TerraformError


@pytest.fixture
def inventory_plugin():
    plugin = InventoryModule()
    plugin.inventory = InventoryData()
    plugin.templar = Templar(loader=None)
    plugin.warn = MagicMock()
    return plugin


@pytest.fixture
def terraform_state_resource_instance():
    return TerraformStateResourceInstance(
        dependencies=[],
        private="",
        sensitive_attributes=[],
        schema_version=1,
        attributes={
            "ami": "ami-01d00f1bdb42735ac",
            "arn": "arn:aws:ec2:us-east-1:012345678901:instance/i-01abcdef012345678",
            "associate_public_ip_address": False,
            "availability_zone": "us-east-1a",
            "cpu_core_count": 1,
            "disable_api_stop": False,
            "id": "i-08adbeb438548f001",
            "instance_state": "running",
            "instance_type": "t2.micro",
            "private_dns": "ip-168-10-1-147.us-east-1.compute.internal",
            "private_ip": "168.10.1.147",
            "public_dns": "",
            "public_ip": "",
            "subnet_id": "subnet-059a78661bffed8ca",
            "tags": {
                "Name": "ansible_host",
                "Phase": "dev",
            },
            "tags_all": {
                "Name": "ansible_host",
                "Phase": "dev",
            },
        },
    )


@pytest.fixture
def terraform_backend_config():
    return (
        "backend 'http' {"
        "address = 'https://localhost:8043/api/v2/state/3/'"
        "skip_cert_verification = true"
        "username = 'ansible'"
        "password = 'test123!'"
        "}"
    )


class TestParseProviderFromStateFileResource:
    @pytest.mark.parametrize(
        "provider",
        [
            'module.aws-ec2-instance.provider["registry.terraform.io/hashicorp/aws"]',
            'provider["registry.terraform.io/hashicorp/aws"]',
        ],
    )
    def test_parser_with_matching_values(self, provider):
        assert parse_provider_from_state_file_resource(provider) == "registry.terraform.io/hashicorp/aws"

    def test_parser_with_unmatching_values(self):
        assert not parse_provider_from_state_file_resource('["registry.terraform.io/hashicorp/aws"]')


class TestFilterInstances:
    def create_state_resource(
        self, type: str, provider_name: str, module: Optional[str] = None
    ) -> TerraformStateResource:
        return TerraformStateResource(
            name="".join(random.choices(string.ascii_letters + string.digits, k=12)),
            mode="managed",
            module=module,
            type=type,
            provider=provider_name,
            instances=[],
        )

    def test_filter_instances(self, mocker):
        m_resources = [
            self.create_state_resource(type=type, provider_name=instance.provider_name)
            for instance in PROVIDERS_CONFIG
            for type in instance.types
        ]
        fake_providers_config = [
            (f"dummy_{x}_vm", f"registry.dummy.io/dummy/provider_{x}")
            for x in random.choices(string.ascii_letters, k=6)
        ]
        fake_resources = [
            self.create_state_resource(type=type, provider_name=name) for type, name in fake_providers_config
        ]
        m_parse_provider_from_state_file_resource = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.parse_provider_from_state_file_resource"
        )
        m_parse_provider_from_state_file_resource.side_effect = lambda x: x
        assert filter_instances(m_resources + fake_resources, False, []) == m_resources

    @pytest.mark.parametrize("search_child_modules", [True, False])
    def test_filter_instances_with_search_child_modules(self, mocker, search_child_modules):
        root_module_resources = [
            self.create_state_resource(type=type, provider_name=instance.provider_name)
            for instance in PROVIDERS_CONFIG
            for type in instance.types
        ]
        child_modules_resources = [
            self.create_state_resource(
                type=type,
                provider_name=instance.provider_name,
                module="module." + "".join(random.choices(string.ascii_letters + string.digits, k=8)),
            )
            for instance in PROVIDERS_CONFIG
            for type in instance.types
        ]

        m_parse_provider_from_state_file_resource = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.parse_provider_from_state_file_resource"
        )
        m_parse_provider_from_state_file_resource.side_effect = lambda x: x
        results = root_module_resources + child_modules_resources if search_child_modules else root_module_resources
        assert filter_instances(root_module_resources + child_modules_resources, search_child_modules, []) == results


class TestGetTagHostName:
    @pytest.mark.parametrize(
        "preference,result",
        [
            ("tag:Name", "ansible_host"),
            ("tag:Name=ansible_host", "Name_ansible_host"),
            ("tag:Name=ansible", None),
            ("tag:Name=runner,Phase", "dev"),
            ("tag:Name,Phase=dev", "Phase_dev"),
        ],
    )
    def test_get_tag_hostname(self, terraform_state_resource_instance, preference, result):
        assert get_tag_hostname(terraform_state_resource_instance, preference) == result


class TestGetPreferredHostName:
    @property
    def resource_name(self):
        return "".join(random.choices(string.ascii_letters + string.digits, k=8))

    @property
    def resource_type(self):
        return "".join(random.choices(string.ascii_letters + string.digits + string.punctuation, k=8))

    def test_hostnames_not_provided(self, terraform_state_resource_instance):
        resource_type = self.resource_type
        resource_name = self.resource_name
        result = get_preferred_hostname(resource_name, resource_type, terraform_state_resource_instance)
        assert result == resource_type + "_" + resource_name

    @pytest.mark.parametrize(
        "tag_hostnames,get_tag_hostname",
        [
            ("tag:Name", "ansible_host"),
            ("tag:Name=ansible_host", "Name_ansible_host"),
            ("tag:Name=ansible", None),
            ("tag:Name=runner,Phase", "dev"),
            ("tag:Name,Phase=dev", "Phase_dev"),
        ],
    )
    def test_with_tag_prefix(self, terraform_state_resource_instance, mocker, tag_hostnames, get_tag_hostname):
        get_tag_hostname_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.get_tag_hostname"
        )
        get_tag_hostname_patch.return_value = get_tag_hostname
        result = get_preferred_hostname(
            self.resource_name, self.resource_type, terraform_state_resource_instance, [tag_hostnames]
        )
        assert result == get_tag_hostname

    def test_with_literal_value(self, terraform_state_resource_instance, mocker):
        get_tag_hostname_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.get_tag_hostname"
        )
        hostname = "some_dummy_value"
        result = get_preferred_hostname(
            self.resource_name, self.resource_type, terraform_state_resource_instance, [hostname]
        )
        assert result == hostname
        get_tag_hostname_patch.assert_not_called()

    def test_with_prefix_containig_tag(self, terraform_state_resource_instance, mocker):
        get_tag_hostname_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.get_tag_hostname"
        )
        get_tag_hostname_patch.return_value = "ansible_host"
        hostname = {"name": "tag:Name"}
        result = get_preferred_hostname(
            self.resource_name, self.resource_type, terraform_state_resource_instance, [hostname]
        )
        assert result == "ansible_host"

    def test_with_prefix_and_separator(self, terraform_state_resource_instance):
        hostname = {"name": "instance_type", "prefix": "instance_state", "separator": "."}
        assert get_preferred_hostname(
            self.resource_name, self.resource_type, terraform_state_resource_instance, [hostname]
        ) == terraform_state_resource_instance.attributes.get(
            "instance_state"
        ) + "." + terraform_state_resource_instance.attributes.get(
            "instance_type"
        )

    def test_with_prefix_missing_name_key(self, terraform_state_resource_instance):
        hostname = {"key": "private_ip"}
        with pytest.raises(Exception):
            try:
                get_preferred_hostname(
                    self.resource_name, self.resource_type, terraform_state_resource_instance, [hostname]
                )
            except TerraformError as e:
                assert "A 'name' key must be defined in a hostnames dictionary." in str(e.value)
                raise


class TestInventoryModuleVerifyFile:
    @pytest.mark.parametrize(
        "name,valid",
        [("terraform_state.yaml", True), ("terraform_state.yml", True), ("invalid.yaml", False)],
    )
    def test_file_name(self, inventory_plugin, tmp_path, name, valid):
        config = tmp_path / name
        config.write_text("plugin: cloud.terraform.terraform_provider")
        # using to_text to avoid getting error "PosixPath object has no attribute endswith"
        assert inventory_plugin.verify_file(to_text(config)) is valid


class TestInventoryModuleSanitizeHostname:
    @pytest.mark.parametrize(
        "value",
        ["simple_hostname", "hostname:2"],
    )
    def test_sanitize_hostname(self, inventory_plugin, mocker, value):
        if ":" not in value:
            assert inventory_plugin._sanitize_hostname(value) == value
        else:
            expected = value.split(":", 1)[0]
            mocker.patch(
                "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._sanitize_group_name"
            ).return_value = expected
            assert inventory_plugin._sanitize_hostname(value) == expected


class TestInventoryModuleCreateInventory:
    class ansibleInventory:
        def __init__(self):
            self.inventory = {}

        def add_host(self, name):
            self.inventory[name] = {}

        def set_variable(self, name, k, v):
            if name not in self.inventory:
                raise TerraformError(f"name '{name}' is missing from inventory dictionnary")
            self.inventory[name][k] = v

        def assert_value(self, name, value):
            assert name in self.inventory
            assert value == self.inventory[name]

    def create_state_resource(self, name: str, attributes: Dict[str, Any]) -> TerraformStateResource:
        return TerraformStateResource(
            name=name,
            mode="managed",
            type="aws_instance",
            module=None,
            provider="registry.terraform.io/hashicorp/azurerm",
            instances=[
                TerraformStateResourceInstance(
                    schema_version=4, sensitive_attributes=[], private=None, dependencies=[], attributes=attributes
                )
            ],
        )

    def test_create_inventory(self, inventory_plugin, mocker):
        hostnames = MagicMock()
        keyed_groups = MagicMock()
        groups = MagicMock()
        strict = MagicMock()
        compose = MagicMock()

        config = {f"id{id}": {"hostvar": f"fromInstanceId{id}"} for id in range(5)}
        resources = [self.create_state_resource(name=n, attributes=attr) for n, attr in config.items()]
        get_preferred_hostname_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.get_preferred_hostname"
        )
        get_preferred_hostname_patch.side_effect = lambda resource_name, resource_type, instance, _: resource_name

        inventory_plugin._set_composite_vars = MagicMock()
        inventory_plugin._add_host_to_keyed_groups = MagicMock()
        inventory_plugin._add_host_to_composed_groups = MagicMock()
        inventory_plugin.inventory = self.ansibleInventory()

        inventory_plugin.create_inventory(resources, hostnames, compose, keyed_groups, groups, strict)

        for name, value in config.items():
            inventory_plugin.inventory.assert_value(name, value)

        get_preferred_hostname_patch.assert_has_calls(
            [call(r.name, r.type, i, hostnames) for r in resources for i in r.instances],
            any_order=True,
        )
        inventory_plugin._set_composite_vars.assert_has_calls(
            [call(compose, vars, name, strict=strict) for name, vars in config.items()],
            any_order=True,
        )
        inventory_plugin._add_host_to_keyed_groups.assert_has_calls(
            [call(keyed_groups, vars, name, strict=strict) for name, vars in config.items()],
            any_order=True,
        )
        inventory_plugin._add_host_to_composed_groups.assert_has_calls(
            [call(groups, vars, name, strict=strict) for name, vars in config.items()],
            any_order=True,
        )


class TestWriteTerraformConfig:
    @pytest.mark.parametrize(
        "backend_type",
        ["s3", "remote", "azurerm", "local", "consul", "cos", "gcs", "http"],
    )
    def test_write_terraform_config(self, backend_type, tmp_path):
        main_tf = tmp_path / "main.tf"
        backend_config = MagicMock()
        write_terraform_config(backend_type, backend_config, str(main_tf))

        assert main_tf.read_text() == "terraform {\n" + 'backend "%s" {}' % backend_type + "\n}"

    def test_write_terraform_config_with_cloud_nested_block(self, mocker, tmp_path):
        main_tf = tmp_path / "main.tf"
        backend_config = MagicMock()
        ansible_dict_to_hcl_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.ansible_dict_to_hcl"
        )
        backend = "cloud"
        ansible_dict_to_hcl_patch.return_value = "".join(random.choices(string.ascii_letters + string.digits, k=12))
        write_terraform_config("cloud", backend_config, str(main_tf))
        ansible_dict_to_hcl_patch.assert_called_once_with(backend_config, backend)

        assert main_tf.read_text() == "terraform {\n" + ansible_dict_to_hcl_patch.return_value + "\n}"


class TestPurgeBackendConfig:
    @pytest.mark.parametrize(
        "backend_config, e_config, remaining_config",
        [
            (
                {
                    "assume_role": {
                        "role_arn": "arn:aws:iam::0123456789:role/Terraform",
                    }
                },
                'assume_role {\nrole_arn = "arn:aws:iam::0123456789:role/Terraform"\n}',
                {},
            ),
            (
                {
                    "workspace": {
                        "name": "ansible",
                        "prefix": "ansible-",
                        "tags": ["tag1", "tag2", "tag3"],
                    },
                    "organization": "redhat",
                    "token": "9zkxXORw8Uw9cQ.atlasv1",
                },
                'workspace {\nname = "ansible"\nprefix = "ansible-"\ntags = ["tag1", "tag2", "tag3"]\n}',
                {"organization": "redhat", "token": "9zkxXORw8Uw9cQ.atlasv1"},
            ),
        ],
    )
    def test_purge_backend_config_match(self, backend_config, e_config, remaining_config, tmp_path):
        config_tf = tmp_path / "config.tfbackend"
        result = purge_backend_config(backend_config, str(config_tf))

        assert result is True
        assert backend_config == remaining_config
        assert config_tf.exists()
        assert config_tf.read_text() == e_config


class TestInventoryModuleQuery:
    def setup_mockers(self, mocker, state_file_version=TERRAFORM_STATE_FILE_SUPPORT_VERSION):
        self.write_terraform_config_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.write_terraform_config"
        )
        self.instances = MagicMock()
        self.filter_instances_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.filter_instances"
        )
        self.filter_instances_patch.return_value = self.instances
        self.purge_backend_config_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.purge_backend_config"
        )

        self.terraform_commands = MagicMock()
        self.terraform_command_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformCommands"
        )
        self.terraform_command_patch.return_value = self.terraform_commands
        self.terraform_state = TerraformState(
            version=state_file_version,
            terraform_version="1.6.3",
            lineage="970415ab-6c6b-82c4-112b-0415b3655014",
            serial=4,
            outputs={},
            resources=[],
        )
        self.terraform_commands.state_pull.return_value = self.terraform_state
        self.terraform_binary = MagicMock()
        self.search_child_modules = MagicMock()

    @pytest.mark.parametrize(
        "state_file_version", [TERRAFORM_STATE_FILE_SUPPORT_VERSION, TERRAFORM_STATE_FILE_SUPPORT_VERSION + 1]
    )
    @pytest.mark.parametrize(
        "backend_type",
        ["s3", "remote", "azurerm", "local", "consul", "cos", "gcs", "http"],
    )
    def test__query_no_backend_config(self, inventory_plugin, mocker, state_file_version, backend_type):
        self.setup_mockers(mocker, state_file_version)

        tf_backend_config_files = MagicMock()

        assert self.instances == inventory_plugin._query(
            self.terraform_binary,
            backend_type,
            None,
            tf_backend_config_files,
            self.search_child_modules,
            [],
        )
        self.write_terraform_config_patch.assert_called_once_with(backend_type, None, ANY)
        self.terraform_commands.init.assert_called_once_with(
            backend_config=None, backend_config_files=tf_backend_config_files
        )
        self.terraform_commands.state_pull.assert_called_once()
        self.filter_instances_patch.assert_called_once_with(
            self.terraform_state.resources, self.search_child_modules, []
        )
        self.purge_backend_config_patch.assert_not_called()
        if state_file_version != TERRAFORM_STATE_FILE_SUPPORT_VERSION:
            inventory_plugin.warn.assert_called_once()

    @pytest.mark.parametrize("purgeable_backend_config", [True, False])
    @pytest.mark.parametrize("backend_config_files", [None, [], [MagicMock()]])
    @pytest.mark.parametrize(
        "backend_type",
        ["s3", "remote", "azurerm", "local", "consul", "cos", "gcs", "http"],
    )
    def test__query_with_backend_config(
        self, inventory_plugin, mocker, purgeable_backend_config, backend_config_files, backend_type
    ):
        self.setup_mockers(mocker)
        self.purge_backend_config_patch.return_value = purgeable_backend_config

        backend_config = MagicMock()
        assert self.instances == inventory_plugin._query(
            self.terraform_binary,
            backend_type,
            backend_config,
            backend_config_files,
            self.search_child_modules,
            [],
        )
        self.write_terraform_config_patch.assert_called_once_with(backend_type, backend_config, ANY)
        backend_config_files_args = (
            backend_config_files if not purgeable_backend_config else backend_config_files or [] + [ANY]
        )
        self.terraform_commands.init.assert_called_once_with(
            backend_config=backend_config, backend_config_files=backend_config_files_args
        )
        self.terraform_commands.state_pull.assert_called_once()
        self.filter_instances_patch.assert_called_once_with(
            self.terraform_state.resources, self.search_child_modules, []
        )
        self.purge_backend_config_patch.assert_called_once_with(backend_config, ANY)

    @pytest.mark.parametrize(
        "backend_config",
        [None, {}, Any],
    )
    @pytest.mark.parametrize(
        "backend_config_files",
        [None, [], [MagicMock()], MagicMock()],
    )
    def test__query_cloud_nested_block(self, inventory_plugin, mocker, backend_config, backend_config_files):
        self.setup_mockers(mocker)

        backend_type = "cloud"
        assert self.instances == inventory_plugin._query(
            self.terraform_binary,
            backend_type,
            backend_config,
            backend_config_files,
            self.search_child_modules,
            [],
        )
        self.write_terraform_config_patch.assert_called_once_with(backend_type, backend_config, ANY)
        self.terraform_commands.init.assert_called_once_with(backend_config={}, backend_config_files=[])
        self.terraform_commands.state_pull.assert_called_once()
        self.filter_instances_patch.assert_called_once_with(
            self.terraform_state.resources, self.search_child_modules, []
        )
        self.purge_backend_config_patch.assert_not_called()

    def test__query_with_plugin_paths_and_lockfile(self, inventory_plugin, mocker, tmp_path):
        self.setup_mockers(mocker)
        lockfile = tmp_path / ".terraform.lock.hcl"
        lockfile_content = 'provider "registry.opentofu.org/bpg/proxmox" {\n  version = "0.70.0"\n}\n'
        lockfile.write_text(lockfile_content, encoding="utf-8")

        copied_lockfile = {}

        def check_lockfile_before_init(**kwargs):
            temp_dir = self.terraform_commands_cls.call_args[0][1]
            dest = os.path.join(temp_dir, ".terraform.lock.hcl")
            assert os.path.isfile(dest)
            with open(dest, "r", encoding="utf-8") as fh:
                copied_lockfile["text"] = fh.read()

        self.terraform_commands_cls = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformCommands",
            return_value=self.terraform_commands,
        )
        self.terraform_commands.init.side_effect = check_lockfile_before_init

        plugin_paths = ["/opt/terraform/providers"]
        assert self.instances == inventory_plugin._query(
            self.terraform_binary,
            "s3",
            None,
            None,
            self.search_child_modules,
            [],
            plugin_paths=plugin_paths,
            lockfile=str(lockfile),
        )
        assert copied_lockfile["text"] == lockfile_content
        self.terraform_commands.init.assert_called_once_with(
            backend_config=None,
            backend_config_files=None,
            plugin_paths=plugin_paths,
        )

    def test__query_missing_lockfile_raises(self, inventory_plugin, mocker, tmp_path):
        self.setup_mockers(mocker)
        missing = str(tmp_path / "does-not-exist.lock.hcl")
        with pytest.raises(TerraformError, match="does not exist"):
            inventory_plugin._query(
                self.terraform_binary,
                "s3",
                None,
                None,
                self.search_child_modules,
                [],
                lockfile=missing,
            )


class TestInventoryModuleParse:
    mockers = {}

    @pytest.fixture(autouse=True)
    def cache_disabled(self, mocker):
        # _read_config_data is mocked, so the cache option from the inventory_cache doc fragment is never set
        mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule.get_option"
        ).side_effect = {"cache": False}.__getitem__

    def get_mock(self, name):
        if name not in self.mockers:
            self.mockers[name] = MagicMock(name=name)
        return self.mockers.get(name)

    def test_parse_missing_backend_type(self, inventory_plugin, mocker):
        config = {
            "backend_config": {"some": "configuration"},
            "backend_config_files": ["config1", "config2"],
            "binary_path": "path_to_my_binary",
        }

        read_config_data_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._read_config_data"
        )
        read_config_data_patch.side_effect = lambda _: config

        super_parse_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformInventoryPluginBase.parse"
        )
        super_parse_patch.return_value = True
        with pytest.raises(TerraformError) as exc:
            inventory_plugin.parse(
                self.get_mock("inventory"), self.get_mock("loader"), self.get_mock("path"), cache=True
            )

        assert "The parameter 'backend_type' is required to use this inventory plugin." == str(exc.value)

    def test_parse_missing_backend_configure(self, inventory_plugin, mocker):
        config = {
            "backend_type": "s3",
            "binary_path": "path_to_my_binary",
        }

        read_config_data_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._read_config_data"
        )
        read_config_data_patch.side_effect = lambda _: config

        super_parse_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformInventoryPluginBase.parse"
        )
        super_parse_patch.return_value = True
        with pytest.raises(TerraformError) as exc:
            inventory_plugin.parse(
                self.get_mock("inventory"), self.get_mock("loader"), self.get_mock("path"), cache=True
            )
        err = "At least one of 'backend_config' or 'backend_config_files' option is required to configure the Terraform backend."
        assert err == str(exc.value)

    def assert_calls(self, config, super_parse_patch, read_config_data_patch):
        self.get_mock("inventory_query").assert_called_once_with(
            self.get_mock("terraform"),
            config.get("backend_type"),
            config.get("backend_config"),
            config.get("backend_config_files"),
            config.get("search_child_modules", False),
            [],
        )
        self.get_mock("create_inventory").assert_called_once_with(
            self.get_mock("_query_instances"),
            config.get("hostnames"),
            config.get("compose"),
            config.get("keyed_groups"),
            config.get("groups"),
            config.get("strict"),
        )

        super_parse_patch.assert_called_once_with(
            self.get_mock("inventory"), self.get_mock("loader"), self.get_mock("path"), cache=True
        )
        read_config_data_patch.assert_called_once_with(self.get_mock("path"))

    def test_parse_missing_terraform_binary(self, inventory_plugin, mocker):
        config = {
            "backend_type": "http",
            "backend_config": {"some": "key"},
        }

        read_config_data_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._read_config_data"
        )
        read_config_data_patch.side_effect = lambda _: config

        super_parse_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformInventoryPluginBase.parse"
        )
        super_parse_patch.return_value = True
        process_patch = mocker.patch("ansible_collections.cloud.terraform.plugins.inventory.terraform_state.process")
        process_patch.get_bin_path = self.get_mock("get_bin_path")
        process_patch.get_bin_path.return_value = self.get_mock("terraform")

        validate_bin_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.validate_bin_path"
        )
        validate_bin_patch.return_value = True

        inventory_plugin._query = self.get_mock("inventory_query")
        inventory_plugin._query.return_value = self.get_mock("_query_instances")
        inventory_plugin.create_inventory = self.get_mock("create_inventory")
        inventory_plugin.parse(self.get_mock("inventory"), self.get_mock("loader"), self.get_mock("path"), cache=True)

        process_patch.get_bin_path.assert_called_once_with("terraform")
        validate_bin_patch.assert_not_called()

        self.assert_calls(config, super_parse_patch, read_config_data_patch)

    def test_parse_with_backend_config_files_as_string(self, inventory_plugin, mocker):
        config = {
            "backend_type": "remote",
            "backend_config": {"some": "key"},
            "backend_config_files": "backend.hcl",
        }

        read_config_data_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._read_config_data"
        )
        read_config_data_patch.side_effect = lambda _: config

        super_parse_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformInventoryPluginBase.parse"
        )
        super_parse_patch.return_value = True
        process_patch = mocker.patch("ansible_collections.cloud.terraform.plugins.inventory.terraform_state.process")
        process_patch.get_bin_path = self.get_mock("get_bin_path")
        process_patch.get_bin_path.return_value = self.get_mock("terraform")

        validate_bin_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.validate_bin_path"
        )
        validate_bin_patch.return_value = True

        inventory_plugin._query = self.get_mock("inventory_query")
        inventory_plugin._query.return_value = self.get_mock("_query_instances")
        inventory_plugin.create_inventory = self.get_mock("create_inventory")
        inventory_plugin.parse(self.get_mock("inventory"), self.get_mock("loader"), self.get_mock("path"), cache=True)

        process_patch.get_bin_path.assert_called_once_with("terraform")
        validate_bin_patch.assert_not_called()

        config.update({"backend_config_files": ["backend.hcl"]})
        self.assert_calls(config, super_parse_patch, read_config_data_patch)

    def test_parse_with_backend_config_files_as_list(self, inventory_plugin, mocker):
        config = {
            "backend_type": "gcs",
            "backend_config": {"some": "key"},
            "backend_config_files": ["backend.hcl"],
        }

        read_config_data_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._read_config_data"
        )
        read_config_data_patch.side_effect = lambda _: config

        super_parse_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformInventoryPluginBase.parse"
        )
        super_parse_patch.return_value = True
        process_patch = mocker.patch("ansible_collections.cloud.terraform.plugins.inventory.terraform_state.process")
        process_patch.get_bin_path = self.get_mock("get_bin_path")
        process_patch.get_bin_path.return_value = self.get_mock("terraform")

        validate_bin_patch = mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.validate_bin_path"
        )
        validate_bin_patch.return_value = True

        inventory_plugin._query = self.get_mock("inventory_query")
        inventory_plugin._query.return_value = self.get_mock("_query_instances")
        inventory_plugin.create_inventory = self.get_mock("create_inventory")
        inventory_plugin.parse(self.get_mock("inventory"), self.get_mock("loader"), self.get_mock("path"), cache=True)

        process_patch.get_bin_path.assert_called_once_with("terraform")
        validate_bin_patch.assert_not_called()

        self.assert_calls(config, super_parse_patch, read_config_data_patch)

    def test_parse_forwards_lockfile_and_plugin_paths(self, inventory_plugin, mocker):
        config = {
            "backend_type": "s3",
            "backend_config": {"bucket": "b"},
            "binary_path": "tofu",
            "lockfile": "/repo/.terraform.lock.hcl",
            "plugin_paths": "/opt/terraform/providers",
        }
        mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._read_config_data"
        ).side_effect = lambda _: config
        mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformInventoryPluginBase.parse"
        )
        mocker.patch("ansible_collections.cloud.terraform.plugins.inventory.terraform_state.validate_bin_path")
        inventory_plugin._query = MagicMock(return_value=[])
        inventory_plugin.create_inventory = MagicMock()

        inventory_plugin.parse(MagicMock(), MagicMock(), "inv.terraform_state.yml", cache=False)

        inventory_plugin._query.assert_called_once_with(
            "tofu",
            "s3",
            {"bucket": "b"},
            None,
            False,
            [],
            plugin_paths=["/opt/terraform/providers"],
            lockfile="/repo/.terraform.lock.hcl",
        )

    def test_parse_expands_relative_and_tilde_lockfile_and_plugin_paths(
        self, inventory_plugin, mocker, tmp_path, monkeypatch
    ):
        work_dir = tmp_path / "work"
        home_dir = tmp_path / "home"
        work_dir.mkdir()
        home_dir.mkdir()
        monkeypatch.chdir(work_dir)
        monkeypatch.setenv("HOME", str(home_dir))

        config = {
            "backend_type": "s3",
            "backend_config": {"bucket": "b"},
            "binary_path": "tofu",
            "lockfile": "~/lock.hcl",
            "plugin_paths": ["providers", "~/extra-providers", "/opt/terraform/providers"],
        }
        mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._read_config_data"
        ).side_effect = lambda _: config
        mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformInventoryPluginBase.parse"
        )
        mocker.patch("ansible_collections.cloud.terraform.plugins.inventory.terraform_state.validate_bin_path")
        inventory_plugin._query = MagicMock(return_value=[])
        inventory_plugin.create_inventory = MagicMock()

        inventory_plugin.parse(MagicMock(), MagicMock(), "inv.terraform_state.yml", cache=False)

        inventory_plugin._query.assert_called_once_with(
            "tofu",
            "s3",
            {"bucket": "b"},
            None,
            False,
            [],
            plugin_paths=[
                str(work_dir / "providers"),
                str(home_dir / "extra-providers"),
                "/opt/terraform/providers",
            ],
            lockfile=str(home_dir / "lock.hcl"),
        )


def create_cacheable_resource(name: str) -> TerraformStateResource:
    return TerraformStateResource(
        name=name,
        mode="managed",
        module="module.servers",
        type="aws_instance",
        provider='module.servers.provider["registry.terraform.io/hashicorp/aws"]',
        instances=[
            TerraformStateResourceInstance(
                schema_version=1,
                attributes={"id": f"i-{name}", "tags": {"Name": name}, "private_ip": "10.0.0.1"},
                sensitive_attributes=[[{"type": "get_attr", "value": "password"}]],
                private="eyJzY2hlbWFfdmVyc2lvbiI6IjEifQ==",
                dependencies=["module.servers.aws_subnet.main"],
            )
        ],
    )


class TestResourcesToCache:
    def test_round_trip(self):
        resources = [create_cacheable_resource("web"), create_cacheable_resource("db")]
        rebuilt = [TerraformStateResource.from_json(r) for r in json.loads(json.dumps(resources_to_cache(resources)))]

        assert [(r.name, r.type, [i.attributes for i in r.instances]) for r in rebuilt] == [
            (r.name, r.type, [i.attributes for i in r.instances]) for r in resources
        ]

    def test_keeps_only_what_create_inventory_reads(self):
        cached = resources_to_cache([create_cacheable_resource("web")])

        assert set(cached[0]) == {"name", "type", "instances"}
        assert set(cached[0]["instances"][0]) == {"attributes"}


class TestInventoryModuleParseCache:
    path = "inventory.terraform_state.yml"

    @pytest.fixture
    def plugin(self, inventory_plugin, mocker):
        mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule._read_config_data"
        ).side_effect = lambda _: {"backend_type": "s3", "backend_config": {"bucket": "b"}, "binary_path": "terraform"}
        mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.TerraformInventoryPluginBase.parse"
        )
        mocker.patch("ansible_collections.cloud.terraform.plugins.inventory.terraform_state.validate_bin_path")
        inventory_plugin._query = MagicMock()
        inventory_plugin.create_inventory = MagicMock()
        inventory_plugin._cache = {}
        return inventory_plugin

    def set_cache_option(self, mocker, enabled):
        mocker.patch(
            "ansible_collections.cloud.terraform.plugins.inventory.terraform_state.InventoryModule.get_option"
        ).side_effect = {"cache": enabled}.__getitem__

    def parse(self, plugin, cache, path=None):
        plugin.parse(MagicMock(), MagicMock(), path or self.path, cache=cache)
        return plugin.create_inventory.call_args[0][0]

    @pytest.mark.parametrize("cache", [True, False])
    def test_cache_disabled(self, plugin, mocker, cache):
        self.set_cache_option(mocker, False)
        plugin._query.return_value = [create_cacheable_resource("web")]

        assert self.parse(plugin, cache) == plugin._query.return_value
        plugin._query.assert_called_once()
        assert plugin._cache == {}

    def test_cache_miss(self, plugin, mocker):
        self.set_cache_option(mocker, True)
        plugin._query.return_value = [create_cacheable_resource("web")]

        assert self.parse(plugin, cache=True) == plugin._query.return_value
        plugin._query.assert_called_once()
        assert plugin._cache == {plugin.get_cache_key(self.path): resources_to_cache(plugin._query.return_value)}

    def test_cache_hit(self, plugin, mocker):
        self.set_cache_option(mocker, True)
        resource = create_cacheable_resource("web")
        plugin._cache[plugin.get_cache_key(self.path)] = resources_to_cache([resource])

        (cached,) = self.parse(plugin, cache=True)
        plugin._query.assert_not_called()
        assert (cached.name, cached.type, cached.instances[0].attributes) == (
            resource.name,
            resource.type,
            resource.instances[0].attributes,
        )

    def test_flush_cache(self, plugin, mocker):
        # --flush-cache passes cache=False: read the state even though the cache holds the source
        self.set_cache_option(mocker, True)
        key = plugin.get_cache_key(self.path)
        plugin._cache[key] = resources_to_cache([create_cacheable_resource("stale")])
        plugin._query.return_value = [create_cacheable_resource("fresh")]

        assert self.parse(plugin, cache=False) == plugin._query.return_value
        plugin._query.assert_called_once()
        assert plugin._cache[key] == resources_to_cache(plugin._query.return_value)

    def test_sources_use_separate_keys(self, plugin, mocker):
        self.set_cache_option(mocker, True)
        paths = ["one.terraform_state.yml", "two.terraform_state.yml"]
        plugin._query.side_effect = [[create_cacheable_resource("first")], [create_cacheable_resource("second")]]
        for path in paths:
            self.parse(plugin, cache=True, path=path)
        assert len(plugin._cache) == 2

        plugin._query.reset_mock()
        assert [[r.name for r in self.parse(plugin, cache=True, path=path)] for path in paths] == [
            ["first"],
            ["second"],
        ]
        plugin._query.assert_not_called()

    def test_jsonfile_cache_expires(self, plugin, mocker, tmp_path):
        self.set_cache_option(mocker, True)
        plugin._query.return_value = [create_cacheable_resource("web")]

        def new_cache():
            return CachePluginAdjudicator(plugin_name="jsonfile", _uri=str(tmp_path), _timeout=3600)

        def load_inventory():
            # As for every inventory load: a fresh cache, saved after parsing
            plugin._cache = new_cache()
            self.parse(plugin, cache=True)
            plugin.update_cache_if_changed()

        load_inventory()
        load_inventory()
        assert plugin._query.call_count == 1
        assert new_cache()[plugin.get_cache_key(self.path)] == resources_to_cache(plugin._query.return_value)

        (cache_file,) = tmp_path.iterdir()
        expired = time.time() - 7200
        os.utime(cache_file, (expired, expired))
        load_inventory()
        assert plugin._query.call_count == 2
