"""deploy-hetzner admits its own runner through the cluster firewall.

The firewall lets SSH + the kube API in only from ALLOWED_ADMIN_CIDRS
(0.0.0.0/0 refused) and a hosted runner's IP changes every run, so the job
couldn't fetch the kubeconfig or reach the cluster. admin-firewall.sh
rewrites just the admin rules; a stub ``curl`` plays the Hetzner API.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

SCRIPT = "infra/terraform/envs/hetzner/admin-firewall.sh"
WORLD = ["0.0.0.0/0", "::/0"]

FAKE_CURL = r"""#!/usr/bin/env bash
# Stub Hetzner API: log every call, answer from $FAKE_DIR.
url="${@: -1}"; body=""
while [ $# -gt 0 ]; do [ "$1" = -d ] && body="$2"; shift; done
echo "$url" >> "$FAKE_DIR/calls"
case "$url" in
  *"/firewalls?name="*) cat "$FAKE_DIR/firewalls.json" ;;
  */set_rules) printf '%s' "$body" > "$FAKE_DIR/set_rules.json"; echo '{"actions":[{"id":7}]}' ;;
  */actions/7) echo '{"action":{"status":"success"}}' ;;
  *) exit 22 ;;
esac
"""


def _rule(port, sources, protocol="tcp"):
    return {
        "direction": "in",
        "protocol": protocol,
        "port": port,
        "source_ips": sources,
        "destination_ips": [],
        "description": None,
    }


def _run(repo, tmp_path, firewalls, cidrs):
    if shutil.which("jq") is None:
        pytest.skip("jq not on PATH")
    (tmp_path / "curl").write_text(FAKE_CURL)
    (tmp_path / "curl").chmod(0o755)
    (tmp_path / "firewalls.json").write_text(json.dumps({"firewalls": firewalls}))
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "FAKE_DIR": str(tmp_path),
        "TARGET": "staging",
        "TF_VAR_hcloud_token": "t",
    }
    return subprocess.run(
        ["bash", str(repo / SCRIPT), json.dumps(cidrs)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_rewrites_only_the_admin_rules(repo, tmp_path):
    admin = ["1.2.3.4/32"]
    fw = {
        "id": 42,
        "name": "darwin-staging-fw",
        "rules": [
            _rule("22", admin),
            _rule("6443", admin),
            _rule("80", WORLD),
            _rule("443", WORLD),
            _rule(None, admin, protocol="icmp"),
        ],
    }
    proc = _run(repo, tmp_path, [fw], admin + ["5.6.7.8/32"])
    assert proc.returncode == 0, proc.stderr
    calls = (tmp_path / "calls").read_text()
    assert "/firewalls?name=darwin-staging-fw" in calls  # name from staging.tfvars
    assert "/firewalls/42/actions/set_rules" in calls and "/actions/7" in calls
    rules = json.loads((tmp_path / "set_rules.json").read_text())["rules"]
    by_port = {r.get("port", "icmp"): r for r in rules}
    assert by_port["22"]["source_ips"] == ["1.2.3.4/32", "5.6.7.8/32"]
    assert by_port["6443"]["source_ips"] == ["1.2.3.4/32", "5.6.7.8/32"]
    assert by_port["icmp"]["source_ips"] == ["1.2.3.4/32", "5.6.7.8/32"]
    assert by_port["80"]["source_ips"] == WORLD and by_port["443"]["source_ips"] == WORLD
    assert all("port" not in r for r in rules if r["protocol"] == "icmp")  # null fields dropped
    assert all("description" not in r for r in rules)


def test_no_firewall_yet_is_a_no_op(repo, tmp_path):
    proc = _run(repo, tmp_path, [], ["1.2.3.4/32"])
    assert proc.returncode == 0, proc.stderr
    assert "first apply creates it" in proc.stdout
    assert not (tmp_path / "set_rules.json").exists()
