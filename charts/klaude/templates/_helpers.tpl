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
{{- fail (printf "persistence.%s was removed: the chart has two volumes, persistence.config (the home, with Claude Code's state) and persistence.workspace (the code), each with enabled, existingClaim, size, storageClass and accessModes. See \"Upgrading from 0.1\" in the chart's README" $key) }}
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
The prefix of every Remote Control session's name: server.sessionNamePrefix, or the full name.
*/}}
{{- define "klaude.sessionNamePrefix" -}}
{{- default (include "klaude.fullname" .) .Values.server.sessionNamePrefix -}}
{{- end -}}

{{/*
The pod's hostname, <hostnamePrefix>-<Claude Code version with dots as dashes>; empty when no prefix is set.
*/}}
{{- define "klaude.hostname" -}}
{{- if .Values.server.hostnamePrefix -}}
{{- printf "%s-%s" .Values.server.hostnamePrefix (.Values.claudeCode.version | replace "." "-") -}}
{{- end -}}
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
