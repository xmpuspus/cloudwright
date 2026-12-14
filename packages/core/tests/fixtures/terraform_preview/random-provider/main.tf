terraform {
  required_version = ">= 1.4.0, < 2.0.0"

  required_providers {
    random = {
      source  = "hashicorp/random"
      version = "= 3.6.3"
    }
  }
}

resource "random_id" "example" {
  byte_length = 4
}
