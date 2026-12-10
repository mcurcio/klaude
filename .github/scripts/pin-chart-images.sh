#!/bin/sh
# Sets the chart's default images to the ones a release pushed, by repository and digest, in values.yaml
# (edited in place, comments kept), so the released chart installs exactly the images that release built.
#
#   sh .github/scripts/pin-chart-images.sh <values.yaml> <server-repository> <server-digest> \
#     <api-repository> <api-digest>
#
# It edits the `repository:` and `digest:` lines of server.image and api.image only, and fails unless it set
# each of the four exactly once.
set -eu

values=${1:?usage: pin-chart-images.sh <values.yaml> <server-repo> <server-digest> <api-repo> <api-digest>}
server_repo=${2:?missing the server repository}
server_digest=${3:?missing the server digest}
api_repo=${4:?missing the API repository}
api_digest=${5:?missing the API digest}

for digest in "$server_digest" "$api_digest"; do
  case "$digest" in
    sha256:*) ;;
    *) echo "pin-chart-images: '$digest' is not a sha256 digest" >&2; exit 1 ;;
  esac
done

tmp="$values.pin.$$"
awk -v sr="$server_repo" -v sd="$server_digest" -v ar="$api_repo" -v ad="$api_digest" '
  /^[^ #]/ { top = $1; sub(/:.*/, "", top); image = 0 }
  /^  [^ #]/ { image = ($1 == "image:") }
  image && (top == "server" || top == "api") && /^    repository:/ {
    print "    repository: " (top == "server" ? sr : ar); set[top "repo"]++; next
  }
  image && (top == "server" || top == "api") && /^    digest:/ {
    print "    digest: \"" (top == "server" ? sd : ad) "\""; set[top "digest"]++; next
  }
  { print }
  END {
    if (set["serverrepo"] != 1 || set["serverdigest"] != 1 || set["apirepo"] != 1 || set["apidigest"] != 1) {
      print "pin-chart-images: server.image and api.image each need one repository and one digest line" > "/dev/stderr"
      exit 1
    }
  }
' "$values" > "$tmp" || { rm -f "$tmp"; exit 1; }
mv "$tmp" "$values"
