# A code interpreter in VPC mode, with a subnet in each of two zones made
# with for_each: drawn as one copy per subnet (issue #313).

variable "zones" {
  type = map(string)
}

resource "aws_vpc" "sandbox" {
  cidr_block = "10.77.0.0/24"
}

resource "aws_subnet" "sandbox" {
  for_each             = var.zones
  vpc_id               = aws_vpc.sandbox.id
  cidr_block           = each.value
  availability_zone_id = each.key
}

resource "aws_security_group" "sandbox" {
  name   = "agent-sandbox"
  vpc_id = aws_vpc.sandbox.id
}

resource "aws_bedrockagentcore_code_interpreter" "vpc" {
  name = "agent_vpc_sandbox"
  network_configuration {
    network_mode = "VPC"
    vpc_config {
      subnets         = [for subnet in aws_subnet.sandbox : subnet.id]
      security_groups = [aws_security_group.sandbox.id]
    }
  }
}
