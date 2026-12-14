terraform {
  required_version = "= 1.9.8"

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
