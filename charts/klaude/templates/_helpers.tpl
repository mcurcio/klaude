{{/*
The chart's name, or nameOverride.
*/}}
{{- define "klaude.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
The name every object carries: fullnameOverride; else the release name when it already contains the chart's
name; else <release>-<name>. Truncated to 63 characters (a DNS label).
*/}}
{{- define "klaude.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
<chart>-<version>, as the helm.sh/chart label.
*/}}
{{- define "klaude.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
The labels every object carries.
*/}}
{{- define "klaude.labels" -}}
helm.sh/chart: {{ include "klaude.chart" . }}
{{ include "klaude.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/*
The labels that select the pod (fixed for a release's life: a Deployment's selector cannot change).
*/}}
{{- define "klaude.selectorLabels" -}}
app.kubernetes.io/name: {{ include "klaude.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/*
An image reference: repository:tag (tag defaulting to the chart's appVersion), plus @digest when one is set.
Call with (dict "image" .Values.<x>.image "root" $).
*/}}
{{- define "klaude.image" -}}
{{- $tag := default .root.Chart.AppVersion .image.tag -}}
{{- if .image.digest -}}
{{- printf "%s:%s@%s" .image.repository $tag .image.digest -}}
{{- else -}}
{{- printf "%s:%s" .image.repository $tag -}}
{{- end -}}
{{- end -}}

{{/*
The claim of one of the server's volumes (a key of persistence: config or workspace): its existingClaim, or the one
the chart creates, <fullname>-<volume>. Call with (dict "volume" "config" "root" $).
*/}}
{{- define "klaude.claimName" -}}
{{- $persistence := index .root.Values.persistence .volume -}}
{{- default (printf "%s-%s" (include "klaude.fullname" .root) .volume) $persistence.existingClaim -}}
{{- end -}}

{{/*
Refuses persistence values the chart would otherwise misread: the single home volume's keys this chart replaced
(the schema lets them through so this message, not a generic schema error, reaches the user), and an existingClaim
on a disabled volume (which would silently become an emptyDir).
*/}}
{{- define "klaude.checkPersistence" -}}
{{- range $key := list "existingClaim" "size" "storageClass" "accessModes" }}
{{- if hasKey $.Values.persistence $key }}
{{- fail (printf "persistence.%s was removed: the chart has two volumes, persistence.config (the sign-in and Claude Code's state) and persistence.workspace (the home with the code), each with enabled, existingClaim, size, storageClass and accessModes. See \"Upgrading from 0.1\" in the chart's README" $key) }}
{{- end }}
{{- end }}
{{- range $volume := list "config" "workspace" }}
{{- $persistence := index $.Values.persistence $volume }}
{{- if and $persistence.existingClaim (not $persistence.enabled) }}
{{- fail (printf "persistence.%s.existingClaim is set but persistence.%s.enabled is false: the volume would be an emptyDir and the claim unused. Set enabled: true, or remove existingClaim" $volume $volume) }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
Refuses docker values that need a decision, or that would do nothing.
*/}}
{{- define "klaude.checkDocker" -}}
{{- $docker := .Values.docker -}}
{{- if and $docker.enabled (not $docker.acceptPrivileged) -}}
{{- fail "docker.enabled runs a privileged container: on a runtime that shares the node's kernel, everyone who can use a session can take over the node. Set docker.acceptPrivileged: true to accept that, and use a VM-isolated runtimeClassName." -}}
{{- end -}}
{{- if and (eq $docker.storage.kind "emptyDir") (or $docker.storage.storageClass (eq $docker.storage.volumeMode "Block")) -}}
{{- fail "docker.storage.storageClass and docker.storage.volumeMode: Block need docker.storage.kind: ephemeral: an emptyDir has neither" -}}
{{- end -}}
{{- end -}}

{{/*
The Docker container's resources. With its data on the node's disk, it requests that much of it, unless docker.resources
says something about ephemeral-storage itself: else the pod could land on a node without the space, and push it into disk
pressure.
*/}}
{{- define "klaude.dockerResources" -}}
{{- $resources := deepCopy (default dict .Values.docker.resources) -}}
{{- $requests := default dict $resources.requests -}}
{{- $limits := default dict $resources.limits -}}
{{- if and (eq .Values.docker.storage.kind "emptyDir") (not (hasKey $requests "ephemeral-storage")) (not (hasKey $limits "ephemeral-storage")) -}}
{{- $_ := set $resources "requests" (set $requests "ephemeral-storage" .Values.docker.storage.size) -}}
{{- end -}}
{{- toYaml $resources -}}
{{- end -}}

{{/*
A quantity with a unit (the schema asks for one), as a number of bytes.
*/}}
{{- define "klaude.bytes" -}}
{{- $units := dict "k" 1e3 "M" 1e6 "G" 1e9 "T" 1e12 "P" 1e15 "E" 1e18 "Ki" 1024 "Mi" 1048576 "Gi" 1073741824 "Ti" 1099511627776 "Pi" 1125899906842624 "Ei" 1152921504606846976 -}}
{{- $number := regexFind "^[0-9.]+" . -}}
{{- mulf (float64 $number) (get $units (trimPrefix $number .)) -}}
{{- end -}}

{{/*
Refuses a server.minFreeSpace that the workspace volume the chart makes can never have free: every session would be refused.
*/}}
{{- define "klaude.checkFreeSpace" -}}
{{- $workspace := .Values.persistence.workspace -}}
{{- if and .Values.repositories (not $workspace.existingClaim) (ge (include "klaude.bytes" .Values.server.minFreeSpace | float64) (include "klaude.bytes" $workspace.size | float64)) -}}
{{- fail (printf "server.minFreeSpace (%s) must be less than persistence.workspace.size (%s): no session could ever start" .Values.server.minFreeSpace $workspace.size) -}}
{{- end -}}
{{- end -}}

{{/*
The server's name: the template .Values.name filled in. Used as the pod's hostname and as KLAUDE_NAME, so it must be a DNS
label.
*/}}
{{- define "klaude.serverName" -}}
{{- $name := .Values.name -}}
{{- range $placeholder := list "{node}" "{pod}" -}}
{{- if contains $placeholder $name -}}
{{- fail (printf "name: %s is not known when the chart is rendered; {version}, {release} and {namespace} are" $placeholder) -}}
{{- end -}}
{{- end -}}
{{- range $placeholder, $value := dict "{version}" .Values.claudeCode.version "{release}" .Release.Name "{namespace}" .Release.Namespace -}}
{{- $name = replace $placeholder (replace "." "-" $value) $name -}}
{{- end -}}
{{- with regexFind "\\{[^{}]*\\}" $name -}}
{{- fail (printf "name: %s is no placeholder; {version}, {release} and {namespace} are" .) -}}
{{- end -}}
{{- if not (regexMatch "^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$" $name) -}}
{{- fail (printf "name: %q is no machine name: it must be a DNS label, lower-case letters, digits and dashes, at most 63 characters" $name) -}}
{{- end -}}
{{- $name -}}
{{- end -}}

{{/*
repositories as the server's KLAUDE_REPOSITORIES: [{"name", "url", "setup"}], the defaults filled in. Kubernetes expands
$(VAR) and $$ in an environment value, so a script's $ is written as JSON's \u0024.
*/}}
{{- define "klaude.repositoriesJson" -}}
{{- $repositories := list -}}
{{- $urls := dict -}}
{{- range .Values.repositories -}}
{{- $name := default (.url | base | trimSuffix ".git") .name -}}
{{- if not (regexMatch "^[A-Za-z0-9_-][A-Za-z0-9._-]{0,62}$" $name) -}}
{{- fail (printf "repositories: the name %q, from %s, is no folder name: set the repository's name" $name .url) -}}
{{- end -}}
{{- if or (contains ".." $name) (hasSuffix "." $name) (hasSuffix ".lock" $name) -}}
{{- fail (printf "repositories: git takes no name like %q (for %s): set another" $name .url) -}}
{{- end -}}
{{- if hasKey $urls $name -}}
{{- fail (printf "repositories: %s and %s are both named %q: set a name on one of them" (get $urls $name) .url $name) -}}
{{- end -}}
{{- $_ := set $urls $name .url -}}
{{- $setup := ternary .setup $.Values.setup (hasKey . "setup") -}}
{{- $repositories = append $repositories (dict "name" $name "url" .url "setup" $setup) -}}
{{- end -}}
{{- toJson $repositories | replace "$" "\\u0024" -}}
{{- end -}}

{{/*
mcpServers as the server's KLAUDE_MCP_SERVERS: {"<name>": {"type": "http", "url": ..., "headers": {...}}},
headers omitted when empty.
*/}}
{{- define "klaude.mcpServersJson" -}}
{{- $servers := dict -}}
{{- range $name, $server := .Values.mcpServers -}}
{{- $entry := dict "type" "http" "url" $server.url -}}
{{- if $server.headers -}}
{{- $_ := set $entry "headers" $server.headers -}}
{{- end -}}
{{- $_ := set $servers $name $entry -}}
{{- end -}}
{{- toJson $servers -}}
{{- end -}}

{{/*
The API's KLAUDE_API_ALLOWED_HOSTS: the Service's DNS names (<svc>, <svc>.<ns>.svc, <svc>.<ns>.svc.<clusterDomain>),
then api.allowedHosts, comma-separated. The API adds loopback and the pod's IPs. Never <svc>.<ns>: with a namespace
that is a public top-level domain (ai, dev, io...) it is a registrable internet name whose owner could re-point it
at the API (DNS rebinding).
*/}}
{{- define "klaude.apiAllowedHosts" -}}
{{- $service := include "klaude.fullname" . -}}
{{- $namespace := .Release.Namespace -}}
{{- $hosts := list $service (printf "%s.%s.svc" $service $namespace) (printf "%s.%s.svc.%s" $service $namespace .Values.clusterDomain) -}}
{{- concat $hosts .Values.api.allowedHosts | uniq | join "," -}}
{{- end -}}

{{/*
The server's environment for Claude Code's own OpenTelemetry export (telemetry.*), as a YAML list of EnvVar objects: empty
while telemetry.enabled is false. The deployment takes the names the chart sets from this one list. KLAUDE_POD_NAME comes
first: Kubernetes expands $(VAR) only from variables defined before it. The entrypoint appends klaude.repository to
OTEL_RESOURCE_ATTRIBUTES for each repository's server. The content switches are always written, as "0" when off: Claude
Code takes OTEL_LOG_ASSISTANT_RESPONSES from OTEL_LOG_USER_PROMPTS when it is unset. In prometheus mode the server sends
metrics alone to the collector sidecar on loopback, cumulative: the Prometheus exporter serves running totals.
*/}}
{{- define "klaude.telemetryEnv" -}}
{{- $telemetry := .Values.telemetry -}}
{{- $env := list -}}
{{- if $telemetry.enabled -}}
{{- $attributes := list "service.name=klaude" (printf "k8s.namespace.name=%s" .Release.Namespace) "k8s.pod.name=$(KLAUDE_POD_NAME)" (printf "klaude.release=%s" .Release.Name) -}}
{{- range $key, $value := $telemetry.resourceAttributes -}}
{{- $attributes = append $attributes (printf "%s=%s" $key $value) -}}
{{- end -}}
{{- $env = append $env (dict "name" "KLAUDE_POD_NAME" "valueFrom" (dict "fieldRef" (dict "fieldPath" "metadata.name"))) -}}
{{- $env = append $env (dict "name" "CLAUDE_CODE_ENABLE_TELEMETRY" "value" "1") -}}
{{- if include "klaude.telemetryCollector" . -}}
{{- $env = append $env (dict "name" "OTEL_EXPORTER_OTLP_ENDPOINT" "value" (printf "http://127.0.0.1:%s" (include "klaude.collectorOtlpPort" .))) -}}
{{- $env = append $env (dict "name" "OTEL_EXPORTER_OTLP_PROTOCOL" "value" "http/protobuf") -}}
{{- $env = append $env (dict "name" "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE" "value" "cumulative") -}}
{{- $env = append $env (dict "name" "OTEL_METRICS_EXPORTER" "value" "otlp") -}}
{{- $env = append $env (dict "name" "OTEL_LOGS_EXPORTER" "value" "none") -}}
{{- $env = append $env (dict "name" "OTEL_TRACES_EXPORTER" "value" "none") -}}
{{- else -}}
{{- $env = append $env (dict "name" "OTEL_EXPORTER_OTLP_ENDPOINT" "value" $telemetry.otlp.endpoint) -}}
{{- $env = append $env (dict "name" "OTEL_EXPORTER_OTLP_PROTOCOL" "value" $telemetry.otlp.protocol) -}}
{{- with $telemetry.otlp.headersSecret -}}
{{- if .name -}}
{{- $env = append $env (dict "name" "OTEL_EXPORTER_OTLP_HEADERS" "valueFrom" (dict "secretKeyRef" (dict "name" .name "key" .key))) -}}
{{- end -}}
{{- end -}}
{{- $env = append $env (dict "name" "OTEL_METRICS_EXPORTER" "value" (ternary "otlp" "none" $telemetry.metrics)) -}}
{{- $env = append $env (dict "name" "OTEL_LOGS_EXPORTER" "value" (ternary "otlp" "none" $telemetry.logs)) -}}
{{- if $telemetry.traces -}}
{{- $env = append $env (dict "name" "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA" "value" "1") -}}
{{- $env = append $env (dict "name" "OTEL_TRACES_EXPORTER" "value" "otlp") -}}
{{- end -}}
{{- end -}}
{{- $env = append $env (dict "name" "OTEL_LOG_USER_PROMPTS" "value" (ternary "1" "0" $telemetry.content.prompts)) -}}
{{- $env = append $env (dict "name" "OTEL_LOG_ASSISTANT_RESPONSES" "value" (ternary "1" "0" $telemetry.content.responses)) -}}
{{- $env = append $env (dict "name" "OTEL_LOG_TOOL_DETAILS" "value" (ternary "1" "0" $telemetry.content.toolDetails)) -}}
{{- $env = append $env (dict "name" "OTEL_METRICS_INCLUDE_SESSION_ID" "value" "true") -}}
{{- $env = append $env (dict "name" "OTEL_METRICS_INCLUDE_ACCOUNT_UUID" "value" "false") -}}
{{- $env = append $env (dict "name" "OTEL_RESOURCE_ATTRIBUTES" "value" (join "," $attributes)) -}}
{{- end -}}
{{- toYaml $env -}}
{{- end -}}

{{/*
Whether Claude Code's metrics go to the collector sidecar in the pod, which Prometheus scrapes (telemetry.export:
prometheus), rather than out to an OTLP endpoint. "true" or "".
*/}}
{{- define "klaude.telemetryCollector" -}}
{{- if and .Values.telemetry.enabled (eq .Values.telemetry.export "prometheus") -}}true{{- end -}}
{{- end -}}

{{/*
Where the server sends its metrics in prometheus mode: the collector sidecar's OTLP receiver, on the pod's loopback only.
*/}}
{{- define "klaude.collectorOtlpPort" -}}4318{{- end -}}

{{/*
The collector sidecar's configuration (telemetry.export: prometheus). OTLP over HTTP on loopback only, from the servers and
sessions in the pod; Claude Code's own claude_code.* metrics and nothing else; the account's identity (user.*, enduser.*,
organization.id) deleted wherever Claude Code puts it; out as one Prometheus endpoint on telemetry.prometheus.port, on every
interface for the scrape. Every resource attribute is also a label of each series, so klaude.repository is on every
series and the processes' series stay apart. The collector's own metrics are off: nothing else of it listens.
*/}}
{{- define "klaude.collectorConfig" -}}
receivers:
  otlp:
    protocols:
      http:
        endpoint: {{ printf "127.0.0.1:%s" (include "klaude.collectorOtlpPort" .) | quote }}
processors:
  filter/claude-code:
    error_mode: propagate
    metrics:
      metric:
        - {{ `not IsMatch(metric.name, "^claude_code\\.")` | quote }}
  transform/identity:
    error_mode: propagate
    metric_statements:
      {{- range $context := list "resource" "scope" "datapoint" }}
      - context: {{ $context }}
        statements:
          - {{ printf `delete_matching_keys(%s.attributes, "^(user|enduser)\\.")` $context | quote }}
          - {{ printf `delete_key(%s.attributes, "organization.id")` $context | quote }}
      {{- end }}
exporters:
  prometheus:
    endpoint: {{ printf ":%d" (int .Values.telemetry.prometheus.port) | quote }}
    resource_constant_labels:
      included:
        - "*"
service:
  telemetry:
    metrics:
      level: none
  pipelines:
    metrics:
      receivers:
        - otlp
      processors:
        - filter/claude-code
        - transform/identity
      exporters:
        - prometheus
{{- end -}}
