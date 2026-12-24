# An agent on Amazon Bedrock AgentCore, all in Terraform: a runtime with a
# live endpoint, a gateway whose targets are Lambda tools, memory with a
# strategy, a code interpreter, a browser, API key credentials, online
# evaluation and an S3 Vectors index. Fixture for issue #315.

terraform {
  required_providers {
    aws = { source = "hashicorp/aws" }
  }
}

provider "aws" {
  region = "eu-west-1"
}

data "aws_iam_policy_document" "agentcore_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["bedrock-agentcore.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "runtime" {
  name               = "agent-runtime"
  assume_role_policy = data.aws_iam_policy_document.agentcore_assume.json
}

resource "aws_iam_role" "gateway" {
  name               = "agent-gateway"
  assume_role_policy = data.aws_iam_policy_document.agentcore_assume.json
}

resource "aws_iam_role" "evaluation" {
  name               = "agent-evaluation"
  assume_role_policy = data.aws_iam_policy_document.agentcore_assume.json
}

resource "aws_iam_role" "tools" {
  name               = "agent-tools"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_dynamodb_table" "sessions" {
  name         = "agent-sessions"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"
  attribute {
    name = "id"
    type = "S"
  }
}

resource "aws_lambda_function" "search" {
  function_name = "agent-tool-search"
  role          = aws_iam_role.tools.arn
  runtime       = "python3.13"
  handler       = "search.handler"
  filename      = "tools.zip"
}

resource "aws_lambda_function" "orders" {
  function_name = "agent-tool-orders"
  role          = aws_iam_role.tools.arn
  runtime       = "python3.13"
  handler       = "orders.handler"
  filename      = "tools.zip"
  environment {
    variables = { TABLE = aws_dynamodb_table.sessions.name }
  }
}

resource "aws_bedrockagentcore_memory" "chat" {
  name                  = "agent_memory"
  event_expiry_duration = 30
}

resource "aws_bedrockagentcore_memory_strategy" "facts" {
  memory_id           = aws_bedrockagentcore_memory.chat.id
  name                = "facts"
  type                = "SEMANTIC"
  namespace_templates = ["/facts/{actorId}"]
}

resource "aws_bedrockagentcore_gateway" "tools" {
  name            = "agent-tools"
  protocol_type   = "MCP"
  authorizer_type = "AWS_IAM"
  role_arn        = aws_iam_role.gateway.arn
}

resource "aws_bedrockagentcore_gateway_target" "search" {
  name               = "search"
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.search.arn
        tool_schema {
          inline_payload {
            name        = "search"
            description = "Search the catalogue"
            input_schema {
              type = "object"
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_gateway_target" "orders" {
  name               = "orders"
  gateway_identifier = aws_bedrockagentcore_gateway.tools.gateway_id
  target_configuration {
    mcp {
      lambda {
        lambda_arn = aws_lambda_function.orders.arn
        tool_schema {
          inline_payload {
            name        = "orders"
            description = "Look up an order"
            input_schema {
              type = "object"
            }
          }
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_code_interpreter" "sandbox" {
  name = "agent_sandbox"
  network_configuration {
    network_mode = "SANDBOX"
  }
}

resource "aws_bedrockagentcore_browser" "web" {
  name = "agent_browser"
  network_configuration {
    network_mode = "PUBLIC"
  }
}

resource "aws_bedrockagentcore_agent_runtime" "agent" {
  agent_runtime_name = "agent"
  role_arn           = aws_iam_role.runtime.arn
  agent_runtime_artifact {
    container_configuration {
      container_uri = "123456789012.dkr.ecr.eu-west-1.amazonaws.com/agent:latest"
    }
  }
  network_configuration {
    network_mode = "PUBLIC"
  }
  environment_variables = {
    MEMORY_ID       = aws_bedrockagentcore_memory.chat.id
    GATEWAY_URL     = aws_bedrockagentcore_gateway.tools.gateway_url
    SESSIONS_TABLE  = aws_dynamodb_table.sessions.name
    CODE_SANDBOX_ID = aws_bedrockagentcore_code_interpreter.sandbox.code_interpreter_id
    BROWSER_ID      = aws_bedrockagentcore_browser.web.browser_id
  }
}

resource "aws_bedrockagentcore_agent_runtime_endpoint" "live" {
  name             = "live"
  agent_runtime_id = aws_bedrockagentcore_agent_runtime.agent.agent_runtime_id
}

resource "aws_bedrockagentcore_workload_identity" "agent" {
  name = "agent-identity"
}

resource "aws_bedrockagentcore_api_key_credential_provider" "search_api" {
  name               = "search-api"
  api_key_wo         = "placeholder"
  api_key_wo_version = 1
}

resource "aws_kms_key" "token_vault" {
  description = "Token vault key"
}

resource "aws_bedrockagentcore_token_vault_cmk" "default" {
  kms_configuration {
    key_type    = "CustomerManagedKey"
    kms_key_arn = aws_kms_key.token_vault.arn
  }
}

resource "aws_cloudwatch_log_group" "agent" {
  name = "/aws/bedrock-agentcore/runtimes/agent"
}

resource "aws_bedrockagentcore_evaluator" "helpful" {
  evaluator_name = "helpful"
  level          = "TRACE"
  evaluator_config {
    llm_as_a_judge {
      instructions = "Rate how helpful the answer is."
      model_config {
        bedrock_evaluator_model_config {
          model_id = "anthropic.claude-haiku-4-5-20251001-v1:0"
        }
      }
      rating_scale {
        numerical {
          definition = "Helpful"
          label      = "good"
          value      = 1
        }
      }
    }
  }
}

resource "aws_bedrockagentcore_online_evaluation_config" "live" {
  online_evaluation_config_name = "live"
  enable_on_create              = true
  evaluation_execution_role_arn = aws_iam_role.evaluation.arn
  data_source_config {
    cloudwatch_logs {
      log_group_names = [aws_cloudwatch_log_group.agent.name]
      service_names   = ["agent"]
    }
  }
  evaluator {
    evaluator_id = aws_bedrockagentcore_evaluator.helpful.evaluator_id
  }
  rule {
    sampling_config {
      sampling_percentage = 10
    }
  }
}

resource "aws_s3vectors_vector_bucket" "knowledge" {
  vector_bucket_name = "agent-knowledge"
}

resource "aws_s3vectors_index" "documents" {
  vector_bucket_name = aws_s3vectors_vector_bucket.knowledge.vector_bucket_name
  index_name         = "documents"
  data_type          = "float32"
  dimension          = 1024
  distance_metric    = "cosine"
}

module "sandbox" {
  source = "./modules/sandbox"
  zones = {
    "euw1-az1" = "10.77.0.0/26"
    "euw1-az2" = "10.77.0.64/26"
  }
}
