job "release-closure-agent" {
  datacenters = ["dc1"]
  type        = "service"
  namespace   = "default"

  # Ensure the agent always runs on exactly one node
  group "agent" {
    count = 1

    restart {
      attempts = 5
      interval = "10m"
      delay    = "15s"
      mode     = "delay"
    }

    # Persistent storage for SQLite state + queue databases
    volume "rca-data" {
      type      = "host"
      read_only = false
      source    = "rca-data"
    }

    network {
      port "webhook" {
        static = 8080
        to     = 8080
      }
    }

    service {
      name = "release-closure-agent"
      port = "webhook"

      check {
        type     = "http"
        path     = "/healthz"
        interval = "15s"
        timeout  = "5s"
      }
    }

    task "agent" {
      driver = "docker"

      config {
        image = "your-registry/release-closure-agent:latest"
        ports = ["webhook"]

        volumes = [
          "/opt/rca/config:/app/config:ro",
        ]
      }

      volume_mount {
        volume      = "rca-data"
        destination = "/data/rca"
        read_only   = false
      }

      env {
        RCA_CONFIG = "/app/config/settings.yaml"
      }

      # Secrets via Vault or environment injection
      # template {
      #   data        = <<EOT
      # {{ with secret "secret/rca/config" }}
      # GITHUB_TOKEN={{ .Data.data.github_token }}
      # {{ end }}
      # EOT
      #   destination = "secrets/env"
      #   env         = true
      # }

      resources {
        cpu    = 500   # MHz
        memory = 512   # MB
      }

      logs {
        max_files     = 5
        max_file_size = 20  # MB
      }
    }
  }
}
