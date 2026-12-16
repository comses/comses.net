// Django publishes the shared cache. Cypress only imports it, so simultaneous
// builds do not overwrite each other's exports.
variable "CI_EXPORT_BUILD_CACHE" {
  default = false
}

target "server" {
  cache-from = ["type=gha,scope=comses-ci-server-v1"]
  cache-to   = CI_EXPORT_BUILD_CACHE ? ["type=gha,scope=comses-ci-server-v1,mode=max,ignore-error=true,timeout=3m"] : []
}

target "vite" {
  cache-from = ["type=gha,scope=comses-ci-vite-v1"]
  cache-to   = CI_EXPORT_BUILD_CACHE ? ["type=gha,scope=comses-ci-vite-v1,mode=max,ignore-error=true,timeout=3m"] : []
}
