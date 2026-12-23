# Homelab dashboard — host metrics, disk usage by service, and quick
# access to every workload's logs, at dash.nuga.dev behind Cloudflare
# Access (see services/cloudflared). See README.md in this folder.
#
# The app is standard-library Python mounted from a ConfigMap onto a stock
# python image, so there is no image to build or registry to push to.
# Everything it touches is read-only:
#   - host directories via read-only hostPath mounts
#   - the Kubernetes API via a service account bound to a read-only
#     ClusterRole (pods, pod logs, metrics)
# It runs as root only so it can read root-owned files (Docker's log files,
# volume directories owned by other uids). All capabilities are dropped
# except DAC_READ_SEARCH, which grants reading/listing any file and
# nothing else: no writes, no ownership changes, no privilege escalation.

locals {
  app_files = {
    "server.py"  = file("${path.module}/app/server.py")
    "index.html" = file("${path.module}/app/index.html")
  }

  # host path -> mount path inside the container
  host_mounts = {
    proc        = { host = "/proc", mount = "/host/proc", propagation = "None" }
    sys         = { host = "/sys", mount = "/host/sys", propagation = "None" }
    k3s-storage = { host = "/var/lib/rancher/k3s/storage", mount = "/host/k3s-storage", propagation = "None" }
    containerd  = { host = "/var/lib/rancher/k3s/agent/containerd", mount = "/host/containerd", propagation = "None" }
    docker      = { host = "/var/lib/docker", mount = "/host/docker", propagation = "None" }
    homelab     = { host = "/home/nuga/homelab-data", mount = "/host/homelab-data", propagation = "None" }
    smart       = { host = "/var/lib/homelab-smart", mount = "/host/smart", propagation = "None" } # drive health, from host/smart
    # HostToContainer so the dashboard sees the USB drive if it gets
    # (re)mounted after this pod starts, and can flag it when it isn't.
    mnt-storage = { host = "/mnt/storage", mount = "/host/mnt-storage", propagation = "HostToContainer" }
  }
}

# ============================================================
# Read-only Kubernetes access
# ============================================================

resource "kubernetes_service_account" "dashboard" {
  metadata {
    name      = "dashboard"
    namespace = "homelab"
  }
}

resource "kubernetes_cluster_role" "dashboard" {
  metadata {
    name = "homelab-dashboard"
  }

  rule {
    api_groups = [""]
    resources  = ["pods", "pods/log"]
    verbs      = ["get", "list"]
  }

  rule {
    api_groups = ["metrics.k8s.io"]
    resources  = ["pods", "nodes"]
    verbs      = ["get", "list"]
  }
}

resource "kubernetes_cluster_role_binding" "dashboard" {
  metadata {
    name = "homelab-dashboard"
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role.dashboard.metadata[0].name
  }

  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account.dashboard.metadata[0].name
    namespace = "homelab"
  }
}

# ============================================================
# App
# ============================================================

resource "kubernetes_config_map" "dashboard" {
  metadata {
    name      = "dashboard-app"
    namespace = "homelab"
  }

  data = local.app_files
}

resource "kubernetes_deployment" "dashboard" {
  metadata {
    name      = "dashboard"
    namespace = "homelab"
    labels    = { app = "dashboard" }
  }

  spec {
    replicas = 1

    selector {
      match_labels = { app = "dashboard" }
    }

    template {
      metadata {
        labels = { app = "dashboard" }
        # Restart the pod whenever the app code changes.
        annotations = {
          "app-hash" = sha256(join("", values(local.app_files)))
        }
      }

      spec {
        service_account_name = kubernetes_service_account.dashboard.metadata[0].name

        container {
          name    = "dashboard"
          image   = var.python_image
          command = ["python", "-u", "-I", "/app/server.py"]

          env {
            name  = "LINKS"
            value = jsonencode(var.links)
          }

          # The container's own hostname is the pod name; show the node's.
          env {
            name = "NODE_NAME"
            value_from {
              field_ref {
                field_path = "spec.nodeName"
              }
            }
          }

          port {
            container_port = 8080
          }

          security_context {
            run_as_user                = 0
            read_only_root_filesystem  = true
            allow_privilege_escalation = false

            capabilities {
              drop = ["ALL"]
              add  = ["DAC_READ_SEARCH"]
            }
          }

          volume_mount {
            name       = "app"
            mount_path = "/app"
            read_only  = true
          }

          dynamic "volume_mount" {
            for_each = local.host_mounts
            content {
              name              = volume_mount.key
              mount_path        = volume_mount.value.mount
              read_only         = true
              mount_propagation = volume_mount.value.propagation
            }
          }

          readiness_probe {
            http_get {
              path = "/healthz"
              port = 8080
            }
            period_seconds = 10
          }

          resources {
            requests = { cpu = "20m", memory = "48Mi" }
            limits   = { cpu = "500m", memory = "256Mi" }
          }
        }

        volume {
          name = "app"

          config_map {
            name = kubernetes_config_map.dashboard.metadata[0].name
          }
        }

        dynamic "volume" {
          for_each = local.host_mounts
          content {
            name = volume.key

            host_path {
              path = volume.value.host
            }
          }
        }
      }
    }
  }
}

resource "kubernetes_service" "dashboard" {
  metadata {
    name      = "dashboard"
    namespace = "homelab"
  }

  spec {
    selector = { app = "dashboard" }

    port {
      port        = 80
      target_port = 8080
    }
  }
}

resource "kubernetes_ingress_v1" "dashboard" {
  metadata {
    name      = "dashboard"
    namespace = "homelab"
  }

  spec {
    ingress_class_name = "traefik"

    rule {
      host = var.hostname

      http {
        path {
          path      = "/"
          path_type = "Prefix"

          backend {
            service {
              name = kubernetes_service.dashboard.metadata[0].name

              port {
                number = 80
              }
            }
          }
        }
      }
    }
  }
}
