#!/usr/bin/env bash
# Set the source CIDRs of the cluster firewall's admin rules (SSH, kube API,
# ICMP: every rule not open to 0.0.0.0/0) to the JSON list $1.
#
# deploy-hetzner runs on hosted runners whose IP changes every run, and the
# firewall admits SSH + the kube API only from ALLOWED_ADMIN_CIDRS: the job
# calls this with its own IP added before Terraform, and with the configured
# list again at the end. No firewall yet (first apply): nothing to do,
# Terraform creates it from TF_VAR_allowed_admin_cidrs.
#
# Needs TARGET (staging|prod, picks <TARGET>.tfvars) and TF_VAR_hcloud_token.
set -euo pipefail

cidrs="$1"
cd "$(dirname "$0")"
name="$(sed -nE 's/^cluster_name *= *"([^"]+)".*/\1/p' "${TARGET}.tfvars")-fw"
api="${HCLOUD_API:-https://api.hetzner.cloud/v1}"
auth="Authorization: Bearer ${TF_VAR_hcloud_token}"

fw="$(curl -fsS -H "$auth" "$api/firewalls?name=$name" | jq -c '.firewalls[0] // empty')"
if [ -z "$fw" ]; then
  echo "no firewall $name yet; the first apply creates it"
  exit 0
fi

rules="$(jq -c --argjson a "$cidrs" '.rules | map(
  (if (.source_ips | index("0.0.0.0/0")) then . else .source_ips = $a end)
  | {direction, protocol, port, source_ips, description}
  | with_entries(select(.value != null)))' <<<"$fw")"
resp="$(curl -fsS -X POST -H "$auth" -H "Content-Type: application/json" \
  -d "{\"rules\": $rules}" "$api/firewalls/$(jq -r .id <<<"$fw")/actions/set_rules")"

# The change reaches the servers asynchronously; wait so the next step's
# SSH / kube API call isn't refused.
for id in $(jq -r '.actions[].id' <<<"$resp"); do
  for _ in $(seq 60); do
    status="$(curl -fsS -H "$auth" "$api/actions/$id" | jq -r .action.status)"
    [ "$status" = running ] || break
    sleep 2
  done
  [ "$status" = success ] || { echo "firewall action $id: $status" >&2; exit 1; }
done
echo "$name admin rules now admit $cidrs"
