{{- define "arena.size" -}}
{{- if not (hasKey .Values.sizes .Values.size) }}{{ fail (printf "size: «%s» no existe. Usa small, medium o large." .Values.size) }}{{ end -}}
{{- toJson (get .Values.sizes .Values.size) -}}
{{- end }}

{{- define "arena.instanceDomain" -}}{{ .Values.hosts.instances | default (printf "retos.%s" .Values.domain) }}{{- end }}
{{- define "arena.apiHost" -}}api.{{ .Values.domain }}{{- end }}
{{- define "arena.tls" -}}{{ if ne .Values.tls.mode "none" }}true{{ end }}{{- end }}
{{- define "arena.scheme" -}}{{ if include "arena.tls" . }}https{{ else }}http{{ end }}{{- end }}
{{- define "arena.url" -}}
{{ .Values.web.url | trimSuffix "/" }}
{{- end }}

{{/* YAML reads a bare on or off as a boolean. */}}
{{- define "arena.userNamespaces" -}}
{{- $value := .Values.challenges.userNamespaces -}}
{{ if kindIs "bool" $value }}{{ $value | ternary "on" "off" }}{{ else }}{{ $value | default "auto" }}{{ end }}
{{- end }}

{{/* The namespace where builds run. */}}
{{- define "arena.builds" -}}{{ .Release.Namespace }}-builds{{- end }}

{{/* Labels. Call with (list $ "component"). */}}
{{- define "arena.labels" -}}
app.kubernetes.io/part-of: arena
app.kubernetes.io/managed-by: {{ (index . 0).Release.Service }}
helm.sh/chart: arena-{{ (index . 0).Chart.Version }}
{{ include "arena.selector" . }}
{{- end }}
{{- define "arena.selector" -}}
app.kubernetes.io/name: arena
app.kubernetes.io/component: {{ index . 1 }}
{{- end }}

{{- define "arena.match" -}}
{matchLabels: {app.kubernetes.io/name: arena, app.kubernetes.io/component: {{ index . 1 }}}}
{{- end }}

{{/* Keep the platform off the machines dedicated to challenges or builds, whether the marks or the settings say so, and copies of a part on different nodes.
     With a third argument, prefer the main server: the parts with a disk belong together, so that losing any other
     machine does not stop the platform. Only a preference: a disk that already exists elsewhere decides for itself. */}}
{{- define "arena.scheduling" -}}
{{- $dedicated := (index . 0).Values.challenges.nodeSelector }}
{{- $disk := and (gt (len .) 2) (index . 2) }}
priorityClassName: arena-system
affinity:
  nodeAffinity:
    {{- if eq (index . 1) "orchestrator" }}
    # It has the keys of the cluster: better stopped than next to the challenges.
    requiredDuringSchedulingIgnoredDuringExecution:
      nodeSelectorTerms: [{matchExpressions: [{key: arena/retos, operator: NotIn, values: ["true"]}]}]
    {{- end }}
    preferredDuringSchedulingIgnoredDuringExecution:
      {{- range list "arena/retos" "arena/construcciones" }}
      - weight: 100
        preference:
          matchExpressions:
            - {key: {{ . }}, operator: NotIn, values: ["true"]}
      {{- end }}
      {{- with $dedicated }}
      - weight: 100
        preference:
          matchExpressions:
            {{- range $key, $value := . }}
            - {key: {{ $key | quote }}, operator: NotIn, values: [{{ $value | quote }}]}
            {{- end }}
      {{- end }}
      {{- if $disk }}
      - weight: 100
        preference:
          matchExpressions:
            - {key: node-role.kubernetes.io/control-plane, operator: Exists}
      {{- end }}
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: kubernetes.io/hostname
    whenUnsatisfiable: ScheduleAnyway
    labelSelector: {{ include "arena.match" . }}
{{- end }}

{{- define "arena.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities: {drop: [ALL]}
{{- end }}

{{/* Our own images may live in the registry of the cluster. */}}
{{- define "arena.pullSecrets" -}}
imagePullSecrets:
  - name: arena-registry
  {{- with .Values.images.pullSecret }}
  - name: {{ . }}
  {{- end }}
{{- end }}

{{- define "arena.secretEnv" -}}
valueFrom: {secretKeyRef: {name: arena-secrets, key: {{ . }}}}
{{- end }}

{{/* The first pass of a production install brings up only the registry, to push the images into it. */}}
{{- define "arena.ready" -}}{{ if .Values.images.orchestrator }}true{{ end }}{{- end }}
