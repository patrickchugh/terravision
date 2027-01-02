"""Invented node types and their public tv_ names (issue #255).

TerraVision draws some resources as a variant of their Terraform type (an
aws_lb as aws_nlb, an aws_ecs_service as aws_fargate, an aws_db_instance as
aws_rds_mysql), and adds boxes Terraform has no resource for (availability
zones, logical groups). These names are not Terraform resource types, so in every
graph TerraVision writes and in the published node types they carry the
tv_ prefix, like the other pseudo-nodes, and nobody mistakes them for real
types. The old names still draw the same when a graph uses them.

Real Terraform types that are also variants keep their names: aws_alb,
azurerm_linux_virtual_machine, azurerm_windows_virtual_machine.

Internally the pipeline keeps the short names, which its prefix rules
(FORCED_DEST "aws_rds", ALWAYS_DRAW_LINE "aws_nlb"...) are written for:
helpers.public_name() and helpers.internal_name() convert at the edges.
"""

RENAMED_TYPES = {
    name: "tv_" + name
    for name in (
        "aws_account",
        "aws_az",
        "aws_ec2ecs",
        "aws_ecs_ec2",
        "aws_ecs_fargate",
        "aws_eks_cluster_auto",
        "aws_eks_service",
        "aws_fargate",
        "aws_group",
        "aws_gwlb",
        "aws_lb_alb",
        "aws_lb_nlb",
        "aws_nlb",
        "aws_rds_aurora",
        "aws_rds_aurora_mysql",
        "aws_rds_aurora_postgres",
        "aws_rds_mariadb",
        "aws_rds_mysql",
        "aws_rds_oracle",
        "aws_rds_postgres",
        "aws_rds_sqlserver",
        "azurerm_group",
        "azurerm_sql_database_basic",
        "azurerm_sql_database_standard",
        "azurerm_virtual_machine_appliance",
        "google_compute_disk_hyperdisk",
        "google_compute_instance_n1",
        "google_compute_instance_n2",
        "google_sql_mysql",
        "google_sql_postgres",
    )
}

# A node TerraVision adds itself that had a real Terraform type's name. Graphs
# and terravision.yml files that use the old name still work.
RENAMED_NODES = {"aws_iam_group.of_services": "tv_aws_iam.iam"}
