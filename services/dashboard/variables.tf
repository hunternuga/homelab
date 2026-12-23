variable "hostname" {
  type    = string
  default = "dash.nuga.dev"
}

variable "python_image" {
  type        = string
  default     = "docker.io/library/python:3.13-alpine"
  description = "Stock Python image; the app is standard-library only and is mounted from a ConfigMap, so there is nothing to build."
}

variable "links" {
  type = list(object({ name = string, url = string }))
  default = [
    { name = "Home Assistant", url = "https://home.nuga.dev" },
    { name = "Immich", url = "https://immich.nuga.dev" },
    { name = "Collection", url = "https://collection.nuga.dev" },
    { name = "MinePanel", url = "https://minepanel.nuga.dev" },
  ]
  description = "Quick links shown in the dashboard header."
}
