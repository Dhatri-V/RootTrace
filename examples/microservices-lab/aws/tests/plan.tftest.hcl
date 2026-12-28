# Checks the plan with a pretend AWS: free, and no account needed. Run: terraform test

mock_provider "aws" {
  mock_data "aws_ssm_parameter" {
    defaults = { value = "ami-0123456789abcdef0" }
  }
}

variables {
  allowed_cidr = "203.0.113.7/32"
}

run "only_the_gateway_is_open_and_only_to_one_address" {
  command = plan
  assert {
    condition     = length(aws_security_group.shop.ingress) == 1
    error_message = "Exactly one port may be open."
  }
  assert {
    condition     = alltrue([for rule in aws_security_group.shop.ingress : rule.to_port == 8080 && rule.from_port == 8080 && tolist(rule.cidr_blocks) == tolist(["203.0.113.7/32"])])
    error_message = "Only the gateway may be open, and only to the allowed address."
  }
  assert {
    condition     = aws_instance.shop.instance_type == "t4g.micro"
    error_message = "A larger server costs more."
  }
}

run "refuses_to_open_the_shop_to_everyone" {
  command = plan
  variables {
    allowed_cidr = "0.0.0.0/0"
  }
  expect_failures = [var.allowed_cidr]
}
