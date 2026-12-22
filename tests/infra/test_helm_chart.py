"""The supervisor Helm chart (infra/charts/darwin-platform) is well-formed,
hardened by default, and every template value resolves.

The ``helm`` checks mirror .github/workflows/helm.yml so the same gate runs
locally; they skip when helm isn't installed."""

from __future__ import annotations

import re

import pytest
import yaml

CHART = "infra/charts/darwin-platform"
# Conventional overrides the chart reads but deliberately leaves unset.
OPTIONAL_VALUES = {"nameOverride", "fullnameOverride", "podDisruptionBudget.maxUnavailable"}


@pytest.fixture(scope="module")
def values(load_yaml):
    return load_yaml(f"{CHART}/values.yaml")


def _lookup(tree, dotted: str) -> bool:
    node = tree
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def test_chart_metadata(load_yaml):
    chart = load_yaml(f"{CHART}/Chart.yaml")
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "darwin-platform"
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(chart["version"])), "chart version must be semver"
    assert chart.get("appVersion"), "appVersion pins the image the chart is validated against"


def test_every_template_value_reference_resolves(repo, values):
    unresolved: dict[str, set[str]] = {}
    for template in (repo / CHART / "templates").iterdir():
        for ref in re.findall(r"\.Values\.([A-Za-z0-9_.]+)", template.read_text()):
            if ref not in OPTIONAL_VALUES and not _lookup(values, ref):
                unresolved.setdefault(ref, set()).add(template.name)
    assert not unresolved, f"templates reference values missing from values.yaml: {unresolved}"


def test_defaults_are_hardened(values):
    assert values["image"]["repository"].startswith("ghcr.io/")
    limits = values["resources"]["limits"]
    assert limits.get("cpu") and limits.get("memory"), "default resource limits required"
    assert values["podSecurityContext"]["runAsNonRoot"] is True, "must not run as root"
    container_sc = values["containerSecurityContext"]
    assert container_sc["allowPrivilegeEscalation"] is False
    assert container_sc["capabilities"]["drop"] == ["ALL"]
    assert values["networkPolicy"]["enabled"] is True, "default-deny egress is on by default"


def test_production_fixture_turns_on_auth_tls_and_monitoring(load_yaml):
    prod = load_yaml(f"{CHART}/tests/values-prod.yaml")
    assert prod["auth"]["enabled"] is True and prod["auth"].get("existingSecret")
    assert prod["ingress"]["enabled"] is True and prod["ingress"].get("tls")
    assert prod["serviceMonitor"]["enabled"] is True


def test_helm_lint(run_tool):
    proc = run_tool("helm", "lint", CHART)
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize(
    ("extra", "kinds"),
    [
        ([], {"Deployment", "Service", "PersistentVolumeClaim", "ServiceAccount", "NetworkPolicy"}),
        (["-f", f"{CHART}/tests/values-prod.yaml"], {"Deployment", "Ingress", "ServiceMonitor"}),
    ],
    ids=["default", "prod"],
)
def test_helm_template_renders_expected_kinds(run_tool, extra, kinds):
    proc = run_tool("helm", "template", "darwin", CHART, *extra)
    assert proc.returncode == 0, proc.stderr
    rendered = set(re.findall(r"^kind: (\w+)$", proc.stdout, flags=re.MULTILINE))
    assert kinds <= rendered, f"missing kinds: {kinds - rendered}"


def _supervisor(run_tool, *sets: str) -> dict:
    proc = run_tool("helm", "template", "darwin", CHART, *sets)
    assert proc.returncode == 0, proc.stderr
    docs = [d for d in yaml.safe_load_all(proc.stdout) if d]
    return next(d for d in docs if d["kind"] == "Deployment")


def test_auth_tokens_do_not_shadow_the_service_account_mount(run_tool):
    """Tokens were mounted read-only at /run/secrets; /var/run links there,
    so the kubelet couldn't create the service-account token mount and the
    supervisor pod never started (found on a real kind cluster)."""
    dep = _supervisor(run_tool, "--set", "auth.enabled=true",
                      "--set-json", 'auth.tokens=[{"token":"t","scopes":["owner"]}]')
    c = dep["spec"]["template"]["spec"]["containers"][0]
    mounts = [m["mountPath"].rstrip("/") for m in c["volumeMounts"]]
    sa = "/run/secrets/kubernetes.io/serviceaccount"
    assert not [m for m in mounts if sa.startswith(m) or ("/var" + sa).startswith(m)]
    tokens = next(a.split("=", 1)[1] for a in c["args"] if a.startswith("--auth-tokens="))
    assert any(tokens.startswith(m + "/") for m in mounts)


def test_sanctions_values_reach_the_supervisor(run_tool):
    """``providers.sanctions.provider`` and ``.denylist`` were documented but
    never rendered: screening silently stayed on the no-op local provider."""
    dep = _supervisor(run_tool, "--set", "providers.sanctions.provider=chainalysis",
                      "--set", 'providers.sanctions.denylist={"denylist": []}')
    c = dep["spec"]["template"]["spec"]["containers"][0]
    assert "--sanctions-provider=chainalysis" in c["args"]
    path = next(a.split("=", 1)[1] for a in c["args"]
                if a.startswith("--sanctions-denylist="))
    assert any(path.startswith(m["mountPath"] + "/") for m in c["volumeMounts"])


def test_ha_deploys_recreate(run_tool):
    """Under leader election only the leader is Ready, so a RollingUpdate's
    new pods never became Ready and every deploy hung (seen on kind)."""
    dep = _supervisor(run_tool, "--set", "leaderElection.enabled=true",
                      "--set", "database.url=postgresql://x@y/z")
    assert dep["spec"]["strategy"] == {"type": "Recreate"}
