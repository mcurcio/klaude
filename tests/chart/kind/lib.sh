# shellcheck shell=bash
# What install.sh and upgrade.sh share. Sourced by bash, with $namespace and $release set.
: "${namespace:?}" "${release:?}"

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# image -> "repository tag" (a tag is the part after the last ':' when that part holds no '/').
split_image() {
  local image=$1 repository tag
  repository=${image%:*}
  tag=${image##*:}
  if [[ "$repository" == "$image" || "$tag" == */* ]]; then
    repository=$image
    tag=latest
  fi
  printf '%s %s\n' "$repository" "$tag"
}

# set_image_options <server-image> <api-image>: helm's options for these images, `kind load`ed, in $image_options.
set_image_options() {
  local server_repository server_tag api_repository api_tag
  read -r server_repository server_tag < <(split_image "$1")
  read -r api_repository api_tag < <(split_image "$2")
  # shellcheck disable=SC2034 # the sourcing script's
  image_options=(
    --set-string "server.image.repository=$server_repository,server.image.tag=$server_tag"
    --set-string "api.image.repository=$api_repository,api.image.tag=$api_tag"
    --set "server.image.pullPolicy=Never,api.image.pullPolicy=Never"
  )
}

# in_container <container> <script>: runs the script with sh in the pod.
in_container() {
  kubectl -n "$namespace" exec "deploy/$release" -c "$1" -- sh -euc "$2"
}

# diagnose <container>...: the pod's description and these containers' logs, on stderr.
diagnose() {
  local container
  kubectl -n "$namespace" describe pod -l "app.kubernetes.io/instance=$release" >&2 || true
  for container in "$@"; do
    echo "--- logs: $container ---" >&2
    kubectl -n "$namespace" logs "deploy/$release" -c "$container" >&2 || true
  done
}
