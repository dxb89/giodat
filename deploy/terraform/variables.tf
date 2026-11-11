variable "kubeconfig" {
  type    = string
  default = "~/.kube/config"
}

variable "kube_context" {
  type    = string
  default = "kind-lab"
}

# The credentials: from TF_VAR_* in your shell (README), never in a file in git. Sensitive: plan and apply print
# "(sensitive value)". They still sit in plain text in terraform.tfstate (ignored by git): state is a secret too.
variable "postgres_password" {
  description = "The database owner's password (Postgres itself and the migrate Job)."
  type        = string
  sensitive   = true
}

variable "app_db_password" {
  description = "The services' login (giodat, member of giodat_app: rows only, no DDL)."
  type        = string
  sensitive   = true
}

variable "jwt_secret" {
  description = "The APIs' token key (HS256); the web apps' dev login signs with it too."
  type        = string
  sensitive   = true
  validation {
    condition     = length(var.jwt_secret) >= 32
    error_message = "jwt_secret: at least 32 characters."
  }
}

variable "web_auth_secrets" {
  description = "Each web app's session cookie key: web, admin-web, operator-web."
  type        = object({ web = string, admin_web = string, operator_web = string })
  sensitive   = true
  validation {
    condition     = alltrue([for s in values(var.web_auth_secrets) : length(s) >= 32])
    error_message = "web_auth_secrets: each at least 32 characters."
  }
}

variable "storage_secret_keys" {
  description = "Each storage identity's secret key, by its name in seaweedfs/s3.json (setup, api, finalizer, ...)."
  type        = map(string)
  sensitive   = true
  validation {
    condition     = toset(keys(var.storage_secret_keys)) == toset(local.s3_names)
    error_message = "storage_secret_keys: one key per identity in seaweedfs/s3.json, no more."
  }
  validation {
    condition     = alltrue([for k in values(var.storage_secret_keys) : length(k) >= 32])
    error_message = "storage_secret_keys: each at least 32 characters."
  }
}

variable "es_passwords" {
  description = "Each Elasticsearch user's password: search (the APIs), index, acl, deleter (the workers), admin (index setup, reindex)."
  type        = object({ search = string, index = string, acl = string, deleter = string, admin = string })
  sensitive   = true
  validation {
    condition     = alltrue([for p in values(var.es_passwords) : length(p) >= 32])
    error_message = "es_passwords: each at least 32 characters."
  }
}

variable "pg_backup_secret_key" {
  description = "The storage key Postgres backs up with (identity pgbackup: the pg-backups bucket only)."
  type        = string
  sensitive   = true
  validation {
    condition     = length(var.pg_backup_secret_key) >= 32
    error_message = "pg_backup_secret_key: at least 32 characters."
  }
}
