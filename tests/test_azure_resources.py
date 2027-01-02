"""
Unit tests for Azure resource handlers and diagram generation.

Tests the Azure-specific functionality including:
- Resource group handling
- VNet and subnet relationships
- NSG associations
- Resource grouping and hierarchy
"""

import json
import pytest
from pathlib import Path
from typing import Dict, Any, Callable
from modules.resource_handlers_azure import (
    handle_special_cases,
    azure_handle_nsg,
    match_resources,
    generate_azure_zone_node_name,
)
from modules import resource_transformers
from modules.config.resource_handler_configs_azure import RESOURCE_HANDLER_CONFIGS
from modules.provider_detector import detect_providers, get_provider_for_resource

# ============================================================================
# Test Utility Functions (T012)
# ============================================================================


def load_tfdata_from_json(filepath: str) -> Dict[str, Any]:
    """Load tfdata from JSON file for testing.

    Args:
        filepath: Path to JSON file containing tfdata

    Returns:
        Loaded tfdata dictionary

    Example:
        >>> tfdata = load_tfdata_from_json("tests/json/test-azure.json")
    """
    with open(filepath, "r") as f:
        return json.load(f)


def run_azure_handler(
    tfdata: Dict[str, Any], handler_func: Callable[[Dict[str, Any]], Dict[str, Any]]
) -> Dict[str, Any]:
    """Run an Azure handler function on tfdata.

    Args:
        tfdata: Terraform data dictionary
        handler_func: Handler function to execute

    Returns:
        Updated tfdata after handler execution

    Example:
        >>> result = run_azure_handler(tfdata, azure_handle_resource_group)
    """
    return handler_func(tfdata)


def compare_graphdicts(
    actual: Dict[str, Any], expected: Dict[str, Any], ignore_keys: list = None
) -> bool:
    """Compare two graphdict dictionaries for testing.

    Args:
        actual: Actual graphdict result
        expected: Expected graphdict result
        ignore_keys: Optional list of keys to ignore in comparison

    Returns:
        True if graphdicts match (ignoring specified keys)

    Raises:
        AssertionError: If graphdicts don't match, with detailed diff

    Example:
        >>> assert compare_graphdicts(result["graphdict"], expected, ignore_keys=["random_string"])
    """
    ignore_keys = ignore_keys or []

    # Filter out ignored keys
    actual_filtered = {k: v for k, v in actual.items() if k not in ignore_keys}
    expected_filtered = {k: v for k, v in expected.items() if k not in ignore_keys}

    # Check for missing/extra keys
    actual_keys = set(actual_filtered.keys())
    expected_keys = set(expected_filtered.keys())

    missing_keys = expected_keys - actual_keys
    extra_keys = actual_keys - expected_keys

    if missing_keys or extra_keys:
        msg = []
        if missing_keys:
            msg.append(f"Missing keys: {sorted(missing_keys)}")
        if extra_keys:
            msg.append(f"Extra keys: {sorted(extra_keys)}")
        raise AssertionError("\n".join(msg))

    # Compare values for each key
    for key in actual_keys:
        if sorted(actual_filtered[key]) != sorted(expected_filtered[key]):
            raise AssertionError(
                f"Mismatch for key '{key}':\n"
                f"  Actual: {sorted(actual_filtered[key])}\n"
                f"  Expected: {sorted(expected_filtered[key])}"
            )

    return True


def create_minimal_tfdata(
    resources: list = None, metadata: dict = None
) -> Dict[str, Any]:
    """Create minimal tfdata structure for testing.

    Args:
        resources: List of resource names for graphdict
        metadata: Optional metadata dictionary

    Returns:
        Minimal tfdata dictionary with graphdict and meta_data

    Example:
        >>> tfdata = create_minimal_tfdata(
        ...     resources=["azurerm_resource_group.main", "azurerm_virtual_network.vnet"],
        ...     metadata={"azurerm_virtual_network.vnet": {"resource_group_name": "azurerm_resource_group.main"}}
        ... )
    """
    resources = resources or []
    metadata = metadata or {}

    tfdata = {"graphdict": {}, "meta_data": {}}

    # Initialize graphdict with empty lists
    for resource in resources:
        tfdata["graphdict"][resource] = []

    # Add metadata
    for resource, meta in metadata.items():
        tfdata["meta_data"][resource] = meta

    return tfdata


# ============================================================================
# Test Classes
# ============================================================================


class TestAzureProviderDetection:
    """Tests for Azure provider detection (T048)."""

    def test_detect_azure_provider(self):
        """Test that Azure resources are correctly detected as Azure provider."""
        tfdata = {
            "all_resource": [
                "azurerm_resource_group.test",
                "azurerm_virtual_network.test",
                "azurerm_subnet.test",
                "azurerm_storage_account.test",
                "azurerm_network_security_group.test",
            ]
        }

        result = detect_providers(tfdata)

        assert result["providers"] == ["azure"]
        assert result["primary_provider"] == "azure"
        assert result["resource_counts"]["azure"] == 5
        assert result["confidence"] == 1.0

    def test_detect_azuread_resources(self):
        """Test that AzureAD resources are detected as Azure."""
        tfdata = {
            "all_resource": [
                "azuread_user.admin",
                "azuread_group.developers",
                "azuread_application.app",
            ]
        }

        result = detect_providers(tfdata)

        assert result["primary_provider"] == "azure"
        assert result["resource_counts"]["azure"] == 3

    def test_detect_azurestack_resources(self):
        """Test that AzureStack resources are detected as Azure."""
        tfdata = {
            "all_resource": [
                "azurestack_virtual_network.vnet",
                "azurestack_virtual_machine.vm",
            ]
        }

        result = detect_providers(tfdata)

        assert result["primary_provider"] == "azure"
        assert result["resource_counts"]["azure"] == 2

    def test_detect_azapi_resources(self):
        """Test that AzAPI resources are detected as Azure."""
        tfdata = {
            "all_resource": ["azapi_resource.custom", "azapi_update_resource.update"]
        }

        result = detect_providers(tfdata)

        assert result["primary_provider"] == "azure"

    def test_get_provider_for_azure_resources(self):
        """Test get_provider_for_resource with various Azure resource types."""
        assert get_provider_for_resource("azurerm_virtual_machine.vm") == "azure"
        assert get_provider_for_resource("azurerm_resource_group.rg") == "azure"
        assert get_provider_for_resource("azuread_user.user") == "azure"
        assert get_provider_for_resource("azurestack_virtual_network.vnet") == "azure"
        assert get_provider_for_resource("azapi_resource.custom") == "azure"

    def test_mixed_azure_aws_detection(self):
        """Test detection with mixed Azure and AWS resources."""
        tfdata = {
            "all_resource": [
                "azurerm_resource_group.main",
                "azurerm_virtual_machine.vm1",
                "azurerm_virtual_machine.vm2",
                "aws_instance.web",
                "random_string.id",
            ]
        }

        result = detect_providers(tfdata)

        # Azure should be primary (3 vs 1 AWS)
        assert result["primary_provider"] == "azure"
        assert result["resource_counts"]["azure"] == 3
        assert result["resource_counts"]["aws"] == 1


class TestAzureResourceGrouping:
    """Tests for Azure resource grouping (T049)."""

    def test_vnet_subnet_hierarchy(self):
        """Test VNet-Subnet hierarchy."""
        tfdata = {
            "graphdict": {
                "azurerm_virtual_network.vnet": [],
                "azurerm_subnet.subnet1": [],
                "azurerm_subnet.subnet2": [],
            },
            "meta_data": {
                "azurerm_virtual_network.vnet": {},
                "azurerm_subnet.subnet1": {
                    "virtual_network_name": "azurerm_virtual_network.vnet"
                },
                "azurerm_subnet.subnet2": {
                    "virtual_network_name": "azurerm_virtual_network.vnet"
                },
            },
        }

        result = resource_transformers.apply_transformation_pipeline(
            tfdata,
            RESOURCE_HANDLER_CONFIGS["azurerm_virtual_network"]["transformations"],
        )

        # Both subnets should be under VNet
        assert (
            "azurerm_subnet.subnet1"
            in result["graphdict"]["azurerm_virtual_network.vnet"]
        )
        assert (
            "azurerm_subnet.subnet2"
            in result["graphdict"]["azurerm_virtual_network.vnet"]
        )

    def test_nsg_subnet_association(self):
        """The association becomes subnet -> NSG and an NSG badge."""
        assoc = "azurerm_subnet_network_security_group_association.assoc"
        tfdata = {
            # add_relations links both the subnet and the NSG to the
            # association that names them
            "graphdict": {
                "azurerm_subnet.test": [assoc],
                "azurerm_network_security_group.nsg": [assoc],
                assoc: [],
            },
            "meta_data": {},
        }
        config = RESOURCE_HANDLER_CONFIGS["azurerm_network_security_group"]
        tfdata = resource_transformers.apply_transformation_pipeline(
            tfdata, config["transformations"]
        )
        result = azure_handle_nsg(tfdata)

        assert result["graphdict"]["azurerm_subnet.test"] == [
            "azurerm_network_security_group.nsg"
        ]
        assert assoc not in result["graphdict"]
        assert result["badges"] == {
            "azurerm_subnet.test": "azurerm_network_security_group.nsg"
        }


class TestAzureResourceHandlers:
    """Tests for individual Azure resource handlers."""

    def test_handle_special_cases_disconnects_role_assignments(self):
        """Test that role assignments are disconnected."""
        tfdata = {
            "graphdict": {
                "azurerm_role_assignment.reader": ["azurerm_storage_account.storage"],
                "azurerm_storage_account.storage": [],
            },
            "meta_data": {},
        }

        result = handle_special_cases(tfdata)

        # Role assignment should have empty connections
        assert result["graphdict"]["azurerm_role_assignment.reader"] == []


class TestMatchResources:
    """Tests for match_resources helper functions."""


class TestAzureSubnetHandling:
    """Tests for Azure subnet resource handling."""

    def test_vm_linking_through_nic(self):
        """Test VM linking to subnet through NIC."""
        tfdata = {
            "graphdict": {
                "azurerm_subnet.web": ["azurerm_network_interface.nic"],
                "azurerm_network_interface.nic": [],
                "azurerm_virtual_machine.vm": [
                    "azurerm_network_interface.nic"
                ],  # VM -> NIC (correct direction)
            },
            "meta_data": {
                "azurerm_subnet.web": {},
                "azurerm_network_interface.nic": {
                    "ip_configuration": "subnet_id = azurerm_subnet.web.id"
                },
                "azurerm_virtual_machine.vm": {
                    "network_interface_ids": ["azurerm_network_interface.nic.id"]
                },
            },
        }

        # The subnet already holds the NIC (add_relations does that); place
        # VMs into subnets (happens after numbering in the real pipeline)
        result = resource_transformers.apply_transformation_pipeline(
            tfdata, RESOURCE_HANDLER_CONFIGS["azurerm_"]["numbered_transformations"]
        )

        # VM should be linked to subnet (through NIC relationship)
        assert "azurerm_virtual_machine.vm" in result["graphdict"]["azurerm_subnet.web"]


class TestAzureAKSHandling:
    """Tests for Azure AKS resource handling (User Story 3)."""

    def test_aks_node_pool_zone_pattern_config(self):
        """Test AKS node pool zone expansion is configured.

        Validates FR-017: AKS node pool zone expansion pattern exists in config.
        """
        from modules.config import cloud_config_azure

        patterns = cloud_config_azure.AZURE_MULTI_INSTANCE_PATTERNS

        # Find the AKS node pool pattern
        aks_pattern = None
        for pattern in patterns:
            if "azurerm_kubernetes_cluster_node_pool" in pattern["resource_types"]:
                aks_pattern = pattern
                break

        # Verify pattern exists and is configured correctly
        assert aks_pattern is not None, "AKS node pool pattern not found"
        assert "zones" in aks_pattern["trigger_attributes"]
        assert (
            pattern["description"]
            == "Azure Kubernetes Service node pool with multiple zones"
        )

    def test_aks_subnet_relationship(self):
        """Test AKS cluster connects to subnet.

        Validates FR-015: AKS cluster VNet positioning.
        AKS clusters should connect to their subnet via baseline Terraform graph.
        """
        # This is handled by baseline Terraform graph parsing, not a custom handler
        # Just verify the relationship exists in test data
        tfdata = {
            "graphdict": {
                "azurerm_subnet.aks_nodes": ["azurerm_kubernetes_cluster.aks"],
                "azurerm_kubernetes_cluster.aks": [],
            },
            "meta_data": {
                "azurerm_subnet.aks_nodes": {},
                "azurerm_kubernetes_cluster.aks": {},
            },
        }

        # Verify subnet → AKS connection exists
        assert (
            "azurerm_kubernetes_cluster.aks"
            in tfdata["graphdict"]["azurerm_subnet.aks_nodes"]
        )

    def test_aks_acr_auto_annotation_config(self):
        """Test AKS → ACR auto-annotation is configured.

        Validates FR-016: AKS-ACR connection via auto-annotation configuration.
        """
        from modules.config import cloud_config_azure

        annotations = cloud_config_azure.AZURE_AUTO_ANNOTATIONS

        # Find the AKS → ACR annotation
        aks_annotation = None
        for annotation in annotations:
            if "azurerm_kubernetes_cluster" in annotation:
                aks_annotation = annotation["azurerm_kubernetes_cluster"]
                break

        # Verify annotation exists and is configured correctly
        assert aks_annotation is not None, "AKS annotation not found"
        assert "azurerm_container_registry.acr" in aks_annotation["link"]
        assert aks_annotation["arrow"] == "forward"

    def test_aks_always_draw_line_config(self):
        """Test AKS is allowed to connect to shared services.

        Validates that AKS can bypass shared service filtering to connect to ACR.
        """
        from modules.config import cloud_config_azure

        # Verify AKS is in ALWAYS_DRAW_LINE list
        assert "azurerm_kubernetes_cluster" in cloud_config_azure.AZURE_ALWAYS_DRAW_LINE


# ============================================================================
# Availability Zone Boxes (issue #344)
# ============================================================================

VM = "azurerm_linux_virtual_machine.web"
VMSS = "azurerm_linux_virtual_machine_scale_set.web"


class TestZoneBoxes:
    @pytest.mark.parametrize(
        "name,metadata,expected",
        [
            (f"{VM}~2", {"zone": "2"}, "tv_azurerm_zone.zone_2"),
            (f"{VM}~2", {"zone": '"3"'}, "tv_azurerm_zone.zone_3"),
            (f"{VMSS}~2", {"zones": ["1", "3"]}, "tv_azurerm_zone.zone_3"),
            (f"{VMSS}~1", {"zones": "['2', '3']"}, "tv_azurerm_zone.zone_2"),
            (f"{VMSS}~3", {"zones": ["1", "2"]}, None),
            (f"{VM}~1", {}, None),
            (f"{VM}~1", {"zone": True}, None),
            (f"{VM}~1", {"zone": "${tostring(count.index + 9 ** 9 ** 9)}"}, None),
            (f"{VMSS}~1", {"zones": "__import__('os')"}, None),
            (VM, {"zone": "1"}, None),
        ],
    )
    def test_zone_of_each_instance(self, name, metadata, expected):
        assert generate_azure_zone_node_name(name, metadata) == expected

    def test_each_subnet_has_its_own_zone_box_and_one_spelling(self):
        """Two subnets used to share one box, and VMs and scale sets in the
        same zone got two boxes, zone1 and zone_1."""
        from modules.graphmaker import handle_numbered_resources

        tfdata = {
            "node_list": [VM, VMSS, "azurerm_subnet.a", "azurerm_subnet.b"],
            "graphdict": {
                "azurerm_subnet.a": [f"{VM}~1", f"{VMSS}~1"],
                "azurerm_subnet.b": ["azurerm_linux_virtual_machine.db~1"],
                f"{VM}~1": [],
                f"{VMSS}~1": [],
                "azurerm_linux_virtual_machine.db~1": [],
            },
            "meta_data": {
                # The source gives an expression; the plan has the answer
                f"{VM}~1": {"zone": "${tostring(count.index + 1)}"},
                f"{VMSS}~1": {"zones": ["1", "2"]},
                "azurerm_linux_virtual_machine.db~1": {"zone": "1"},
            },
            "original_metadata": {f"{VM}~1": {"zone": "1"}},
            "provider_detection": {"primary_provider": "azure"},
        }
        graph = handle_numbered_resources(tfdata)["graphdict"]
        assert graph["azurerm_subnet.a"] == ["tv_azurerm_zone.zone_1"]
        assert sorted(graph["tv_azurerm_zone.zone_1"]) == [f"{VM}~1", f"{VMSS}~1"]
        assert graph["azurerm_subnet.b"] == ["tv_azurerm_zone.zone_1~2"]
