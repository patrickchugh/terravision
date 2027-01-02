# A support agent on Azure AI Foundry: its project, models and connections, a
# web app that calls it, a Functions app it uses as a tool, and the search
# index and database behind it. Everything is reached with managed identities.

terraform {
  required_providers {
    azurerm = {
      source = "hashicorp/azurerm"
    }
  }
}

provider "azurerm" {
  features {}
}

resource "azurerm_resource_group" "agent" {
  name     = "rg-support-agent"
  location = "swedencentral"
}

# ---------------------------------------------------------------- Foundry

resource "azurerm_cognitive_account" "foundry" {
  name                       = "aif-support"
  location                   = azurerm_resource_group.agent.location
  resource_group_name        = azurerm_resource_group.agent.name
  kind                       = "AIServices"
  sku_name                   = "S0"
  custom_subdomain_name      = "aif-support"
  project_management_enabled = true
  local_auth_enabled         = false

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_cognitive_account_project" "support" {
  name                 = "support-agent"
  cognitive_account_id = azurerm_cognitive_account.foundry.id
  location             = azurerm_resource_group.agent.location
  display_name         = "Support agent"

  identity {
    type = "SystemAssigned"
  }
}

resource "azurerm_cognitive_deployment" "chat" {
  name                 = "chat"
  cognitive_account_id = azurerm_cognitive_account.foundry.id

  model {
    format  = "OpenAI"
    name    = "gpt-5-mini"
    version = "2025-08-07"
  }

  sku {
    name     = "GlobalStandard"
    capacity = 50
  }
}

resource "azurerm_cognitive_deployment" "embedding" {
  name                 = "embedding"
  cognitive_account_id = azurerm_cognitive_account.foundry.id

  model {
    format  = "OpenAI"
    name    = "text-embedding-3-large"
    version = "1"
  }

  sku {
    name     = "Standard"
    capacity = 50
  }
}

resource "azurerm_cognitive_account_rai_policy" "strict" {
  name                 = "strict"
  cognitive_account_id = azurerm_cognitive_account.foundry.id
  base_policy_name     = "Microsoft.Default"

  content_filter {
    name               = "Hate"
    filter_enabled     = true
    block_enabled      = true
    severity_threshold = "Low"
    source             = "Prompt"
  }
}

# What the project's agents can reach: knowledge, threads and traces

resource "azurerm_cognitive_account_project_connection_entra_id" "knowledge" {
  name                         = "knowledge"
  cognitive_account_project_id = azurerm_cognitive_account_project.support.id
  category                     = "CognitiveSearch"
  target                       = "https://${azurerm_search_service.knowledge.name}.search.windows.net"
}

resource "azurerm_cognitive_account_project_connection_entra_id" "threads" {
  name                         = "threads"
  cognitive_account_project_id = azurerm_cognitive_account_project.support.id
  category                     = "CosmosDb"
  target                       = azurerm_cosmosdb_account.threads.endpoint
}

# ------------------------------------------------------ Knowledge and data

resource "azurerm_search_service" "knowledge" {
  name                = "srch-support"
  resource_group_name = azurerm_resource_group.agent.name
  location            = azurerm_resource_group.agent.location
  sku                 = "standard"
}

resource "azurerm_cosmosdb_account" "threads" {
  name                = "cosmos-support-threads"
  location            = azurerm_resource_group.agent.location
  resource_group_name = azurerm_resource_group.agent.name
  offer_type          = "Standard"

  consistency_policy {
    consistency_level = "Session"
  }

  geo_location {
    location          = azurerm_resource_group.agent.location
    failover_priority = 0
  }
}

resource "azurerm_storage_account" "documents" {
  name                     = "stsupportdocs"
  resource_group_name      = azurerm_resource_group.agent.name
  location                 = azurerm_resource_group.agent.location
  account_tier             = "Standard"
  account_replication_type = "LRS"
}

resource "azurerm_role_assignment" "project_reads_index" {
  scope                = azurerm_search_service.knowledge.id
  role_definition_name = "Search Index Data Reader"
  principal_id         = azurerm_cognitive_account_project.support.identity[0].principal_id
}

resource "azurerm_role_assignment" "project_reads_documents" {
  scope                = azurerm_storage_account.documents.id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_cognitive_account_project.support.identity[0].principal_id
}

# -------------------------------------------------- The app and the tools

resource "azurerm_user_assigned_identity" "web" {
  name                = "id-support-web"
  location            = azurerm_resource_group.agent.location
  resource_group_name = azurerm_resource_group.agent.name
}

resource "azurerm_role_assignment" "web_uses_agent" {
  scope                = azurerm_cognitive_account.foundry.id
  role_definition_name = "Azure AI User"
  principal_id         = azurerm_user_assigned_identity.web.principal_id
}

resource "azurerm_container_app_environment" "agent" {
  name                       = "cae-support"
  location                   = azurerm_resource_group.agent.location
  resource_group_name        = azurerm_resource_group.agent.name
  log_analytics_workspace_id = azurerm_log_analytics_workspace.agent.id
}

resource "azurerm_container_app" "web" {
  name                         = "ca-support-web"
  container_app_environment_id = azurerm_container_app_environment.agent.id
  resource_group_name          = azurerm_resource_group.agent.name
  revision_mode                = "Single"

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.web.id]
  }

  ingress {
    external_enabled = true
    target_port      = 8080

    traffic_weight {
      percentage      = 100
      latest_revision = true
    }
  }

  template {
    container {
      name   = "web"
      image  = "mcr.microsoft.com/k8se/quickstart:latest"
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "PROJECT_ENDPOINT"
        value = azurerm_cognitive_account_project.support.id
      }

      env {
        name  = "CHAT_DEPLOYMENT"
        value = azurerm_cognitive_deployment.chat.name
      }
    }
  }
}

resource "azurerm_service_plan" "tools" {
  name                = "asp-support-tools"
  location            = azurerm_resource_group.agent.location
  resource_group_name = azurerm_resource_group.agent.name
  os_type             = "Linux"
  sku_name            = "Y1"
}

resource "azurerm_storage_account" "tools" {
  name                     = "stsupporttools"
  resource_group_name      = azurerm_resource_group.agent.name
  location                 = azurerm_resource_group.agent.location
  account_tier             = "Standard"
  account_replication_type = "LRS"
}

resource "azurerm_linux_function_app" "orders" {
  name                          = "func-support-orders"
  location                      = azurerm_resource_group.agent.location
  resource_group_name           = azurerm_resource_group.agent.name
  service_plan_id               = azurerm_service_plan.tools.id
  storage_account_name          = azurerm_storage_account.tools.name
  storage_uses_managed_identity = true

  identity {
    type = "SystemAssigned"
  }

  site_config {
    application_stack {
      python_version = "3.12"
    }
  }
}

resource "azurerm_role_assignment" "project_calls_orders" {
  scope                = azurerm_linux_function_app.orders.id
  role_definition_name = "Website Contributor"
  principal_id         = azurerm_cognitive_account_project.support.identity[0].principal_id
}

# --------------------------------------------------------------- Operations

resource "azurerm_log_analytics_workspace" "agent" {
  name                = "log-support"
  location            = azurerm_resource_group.agent.location
  resource_group_name = azurerm_resource_group.agent.name
}

resource "azurerm_application_insights" "agent" {
  name                = "appi-support"
  location            = azurerm_resource_group.agent.location
  resource_group_name = azurerm_resource_group.agent.name
  workspace_id        = azurerm_log_analytics_workspace.agent.id
  application_type    = "web"
}
