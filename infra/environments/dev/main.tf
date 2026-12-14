data "aws_iam_policy_document" "lambda_runtime_access" {
  statement {
    sid    = "DynamoDBStateReadWrite"
    effect = "Allow"

    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:Query",
    ]

    resources = [
      aws_dynamodb_table.triage_state.arn,
    ]
  }

  statement {
    sid    = "BedrockInvokeModel"
    effect = "Allow"

    actions = [
      "bedrock:InvokeModel",
      "bedrock:InvokeModelWithResponseStream",
    ]

    resources = [
      "arn:aws:bedrock:*::foundation-model/*",
      "arn:aws:bedrock:${var.aws_region}:113732353370:inference-profile/*",
    ]
  }
}

data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "ecr_lambda_pull" {
  statement {
    sid    = "LambdaPullFromEcr"
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }

    actions = [
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer",
    ]

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = ["113732353370"]
    }
  }
}

resource "aws_ecr_repository_policy" "agent_lambda_pull" {
  repository = aws_ecr_repository.agent.name
  policy     = data.aws_iam_policy_document.ecr_lambda_pull.json
}

resource "aws_dynamodb_table" "triage_state" {
  name         = "${var.project_name}-dev-state"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "session_id"
  range_key    = "run_id"

  attribute {
    name = "session_id"
    type = "S"
  }

  attribute {
    name = "run_id"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  point_in_time_recovery {
    enabled = true
  }
}

resource "aws_iam_role_policy" "lambda_runtime_access" {
  name   = "${var.project_name}-dev-runtime-policy"
  role   = aws_iam_role.lambda_exec.id
  policy = data.aws_iam_policy_document.lambda_runtime_access.json
}

resource "aws_ecr_repository" "agent" {
  name                 = var.project_name
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_iam_role" "lambda_exec" {
  name               = "${var.project_name}-dev-lambda-role"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

resource "aws_iam_role_policy_attachment" "lambda_basic_execution" {
  role       = aws_iam_role.lambda_exec.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_lambda_function" "triage_agent" {
  function_name = "${var.project_name}-dev"
  role          = aws_iam_role.lambda_exec.arn
  package_type  = "Image"
  image_uri     = "${aws_ecr_repository.agent.repository_url}:${var.image_tag}"
  timeout       = 30
  memory_size   = 512

  environment {
    variables = {
      ENVIRONMENT = "dev"
      STATE_TABLE_NAME = aws_dynamodb_table.triage_state.name
      BEDROCK_MODEL_ID = var.bedrock_model_id
    }
  }

  depends_on = [aws_iam_role_policy_attachment.lambda_basic_execution,aws_ecr_repository_policy.agent_lambda_pull]
}

output "ecr_repository_url" {
  value = aws_ecr_repository.agent.repository_url
}

output "lambda_function_name" {
  value = aws_lambda_function.triage_agent.function_name
}

output "lambda_function_arn" {
  value = aws_lambda_function.triage_agent.arn
}

