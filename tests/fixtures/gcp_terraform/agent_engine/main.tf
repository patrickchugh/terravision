# A support agent on Vertex AI Agent Engine with its knowledge base, tools and
# web front end, and a Dialogflow CX phone agent that answers from the same
# knowledge base.

terraform {
  required_providers {
    google = {
      source = "hashicorp/google"
    }
  }
}

provider "google" {
  project = "support-agent-demo"
  region  = "us-central1"
}

# ------------------------------------------------------------ Agent Engine

resource "google_service_account" "agent" {
  account_id   = "support-agent"
  display_name = "Support agent"
}

resource "google_storage_bucket" "agent_package" {
  name     = "support-agent-package"
  location = "US"
}

resource "google_vertex_ai_reasoning_engine" "support" {
  display_name = "support-agent"
  region       = "us-central1"

  spec {
    agent_framework = "google-adk"
    service_account = google_service_account.agent.email

    package_spec {
      pickle_object_gcs_uri    = "${google_storage_bucket.agent_package.url}/agent.pkl"
      dependency_files_gcs_uri = "${google_storage_bucket.agent_package.url}/dependencies.tar.gz"
      requirements_gcs_uri     = "${google_storage_bucket.agent_package.url}/requirements.txt"
      python_version           = "3.12"
    }

    deployment_spec {
      env {
        name  = "KNOWLEDGE_ENGINE"
        value = google_discovery_engine_search_engine.knowledge.name
      }

      env {
        name  = "ORDERS_MCP_URL"
        value = google_cloud_run_v2_service.orders.uri
      }

      env {
        name  = "RERANKER_ENDPOINT"
        value = google_vertex_ai_endpoint_with_model_garden_deployment.reranker.id
      }

      env {
        name  = "SESSIONS_DATABASE"
        value = google_firestore_database.sessions.name
      }

      secret_env {
        name = "CRM_API_KEY"

        secret_ref {
          secret  = google_secret_manager_secret.crm.secret_id
          version = "latest"
        }
      }
    }
  }
}

resource "google_vertex_ai_endpoint_with_model_garden_deployment" "reranker" {
  publisher_model_name = "publishers/google/models/gemma3@gemma-3-1b-it"
  location             = "us-central1"

  model_config {
    accept_eula = true
  }
}

resource "google_secret_manager_secret" "crm" {
  secret_id = "crm-api-key"

  replication {
    auto {}
  }
}

# --------------------------------------------------------------- Knowledge

resource "google_storage_bucket" "manuals" {
  name     = "support-agent-manuals"
  location = "US"
}

resource "google_discovery_engine_data_store" "manuals" {
  location          = "global"
  data_store_id     = "manuals"
  display_name      = "Product manuals"
  industry_vertical = "GENERIC"
  content_config    = "CONTENT_REQUIRED"
  solution_types    = ["SOLUTION_TYPE_SEARCH"]
}

resource "google_discovery_engine_search_engine" "knowledge" {
  engine_id      = "knowledge"
  collection_id  = "default_collection"
  location       = google_discovery_engine_data_store.manuals.location
  display_name   = "Knowledge base"
  data_store_ids = [google_discovery_engine_data_store.manuals.data_store_id]

  search_engine_config {
    search_tier    = "SEARCH_TIER_ENTERPRISE"
    search_add_ons = ["SEARCH_ADD_ON_LLM"]
  }
}

# ------------------------------------------------------- Tools and data

resource "google_firestore_database" "sessions" {
  name        = "sessions"
  location_id = "nam5"
  type        = "FIRESTORE_NATIVE"
}

resource "google_cloud_run_v2_service" "orders" {
  name     = "orders-mcp"
  location = "us-central1"

  template {
    containers {
      image = "us-docker.pkg.dev/cloudrun/container/hello"
    }
  }
}

resource "google_cloud_run_v2_service_iam_member" "agent_calls_orders" {
  name     = google_cloud_run_v2_service.orders.name
  location = google_cloud_run_v2_service.orders.location
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.agent.email}"
}

resource "google_cloud_run_v2_service" "web" {
  name     = "support-web"
  location = "us-central1"

  template {
    containers {
      image = "us-docker.pkg.dev/cloudrun/container/hello"

      env {
        name  = "AGENT_ENGINE"
        value = google_vertex_ai_reasoning_engine.support.id
      }
    }
  }
}

# ----------------------------------------------------------- Phone agent

resource "google_dialogflow_cx_agent" "phone" {
  display_name          = "phone-agent"
  location              = "global"
  default_language_code = "en"
  time_zone             = "Europe/London"
}

resource "google_dialogflow_cx_tool" "knowledge" {
  parent       = google_dialogflow_cx_agent.phone.id
  display_name = "knowledge"
  description  = "Answers questions from the product manuals"

  data_store_spec {
    data_store_connections {
      data_store_type          = "UNSTRUCTURED"
      data_store               = google_discovery_engine_data_store.manuals.name
      document_processing_mode = "DOCUMENTS"
    }

    fallback_prompt {}
  }
}

resource "google_dialogflow_cx_webhook" "orders" {
  parent       = google_dialogflow_cx_agent.phone.id
  display_name = "orders"

  generic_web_service {
    uri = google_cloud_run_v2_service.orders.uri
  }
}

resource "google_dialogflow_cx_playbook" "triage" {
  parent           = google_dialogflow_cx_agent.phone.id
  display_name     = "triage"
  goal             = "Find out what the caller needs and answer or hand over"
  referenced_tools = [google_dialogflow_cx_tool.knowledge.id]
}

resource "google_dialogflow_cx_flow" "returns" {
  parent       = google_dialogflow_cx_agent.phone.id
  display_name = "returns"
}
