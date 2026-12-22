variable "timezone" {
  type    = string
  default = "America/Denver"
}

variable "immich_db_password" {
  type        = string
  sensitive   = true
  description = "Password for Immich's Postgres database. Letters/digits only, no special characters (Immich's own recommendation)."
}

variable "immich_version" {
  type        = string
  default     = "v4.0.1"
  description = "Immich server/ML image tag. Pinned so a new major release (with breaking changes) never deploys on its own; bump it deliberately after reading the release notes."
}
