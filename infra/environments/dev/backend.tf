terraform {
  backend "s3" {
    bucket       = "amzn-terraform-files"
    key          = "order-triage-agent/dev/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}