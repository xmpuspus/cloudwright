terraform {
  required_version = "= 1.9.8"
}

resource "terraform_data" "example" {
  input = "offline preview"
}
