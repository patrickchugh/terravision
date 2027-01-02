"""Labels name the service briefly, so the resource's own name fits too."""

import pytest

from modules.config.cloud_config_aws import AWS_NAME_REPLACEMENTS
from modules.config.cloud_config_azure import AZURE_NAME_REPLACEMENTS
from modules.config.cloud_config_gcp import GCP_NAME_REPLACEMENTS
from modules.helpers import pretty_name


@pytest.mark.parametrize(
    "resource_type, service",
    [
        ("azurerm_function_app_flex_consumption", "Function App"),
        ("azurerm_linux_function_app", "Function App"),
        ("azurerm_servicebus_queue", "Service Bus Queue"),
        ("azurerm_eventhub", "Event Hub"),
        ("azurerm_mssql_database", "Azure SQL"),
        ("azurerm_cosmosdb_account", "CosmosDB"),
        ("azurerm_iothub", "IoT Hub"),
        ("azurerm_kubernetes_cluster_node_pool", "AKS Node Pool"),
        ("google_cloud_run_v2_service", "Cloud Run"),
        ("google_cloudfunctions2_function", "Cloud Function"),
        ("google_compute_router_nat", "Cloud NAT"),
        ("google_compute_security_policy", "Cloud Armor"),
        ("google_redis_instance", "Memorystore"),
        ("aws_cloudfront_distribution", "CloudFront"),
        ("aws_kinesis_firehose_delivery_stream", "Data Firehose"),
        ("aws_secretsmanager_secret", "Secrets Manager"),
        ("aws_elasticache_replication_group", "ElastiCache"),
    ],
)
def test_a_label_is_the_service_then_the_name(resource_type, service):
    label = pretty_name(f"{resource_type}.orders_api").replace("\n", " ")
    assert label == f"{service} Orders API"


@pytest.mark.parametrize(
    "prefix, names",
    [
        ("aws_", AWS_NAME_REPLACEMENTS),
        ("azurerm_", AZURE_NAME_REPLACEMENTS),
        ("google_", GCP_NAME_REPLACEMENTS),
    ],
)
def test_a_short_name_leaves_room_for_the_resources_own(prefix, names):
    cut = [t for t in names if "..." in pretty_name(f"{prefix}{t}.main_db")]
    assert cut == []


@pytest.mark.parametrize(
    "node, label",
    [
        ("tv_aws_iam.iam", "IAM"),
        ("tv_gcp_users_icon.api_clients", "API Clients"),
        ("tv_azurerm_internet.erp", "ERP"),
        ("tv_gcp_logical_group.https_load_balancer", "HTTPS Load Balancer"),
        ("tv_aws_users.site_to_site", "Site To Site"),
    ],
)
def test_an_invented_icon_keeps_acronyms_in_capitals(node, label):
    assert pretty_name(node).replace("\n", " ") == label
