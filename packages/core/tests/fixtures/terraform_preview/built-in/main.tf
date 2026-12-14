terraform {
  required_version = ">= 1.4.0, < 2.0.0"
}

resource "terraform_data" "example" {
  input = "offline preview"
}
