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


resource "aws_ecr_repository" "agent" {
  name                 = var.project_name
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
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

