// Django publishes the shared cache. Cypress only imports it, so simultaneous
// builds do not overwrite each other's exports.
variable "CI_EXPORT_BUILD_CACHE" {
  default = false
}

target "server" {
  args = { UBUNTU_APT_HTTPS = "true" }
  cache-from = ["type=gha,scope=comses-ci-server-v2"]
  cache-to   = CI_EXPORT_BUILD_CACHE ? ["type=gha,scope=comses-ci-server-v2,mode=max,ignore-error=true,timeout=3m"] : []
}

target "vite" {
  cache-from = ["type=gha,scope=comses-ci-vite-v2"]
  cache-to   = CI_EXPORT_BUILD_CACHE ? ["type=gha,scope=comses-ci-vite-v2,mode=max,ignore-error=true,timeout=3m"] : []
}
