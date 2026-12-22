variable "regions" {
  type = list(string)
}

resource "terraform_data" "example" {
  input = var.regions
}
