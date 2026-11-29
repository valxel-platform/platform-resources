"""Writes the OpenChoreo resources for a GlitchTip (self-hosted error tracking).

    python3 observability/glitchtip/render.py --project emr --domain errors.emr.valxel.dev \
        --from-email errors@emr.valxel.dev --environments dev,staging,production > glitchtip-emr.yaml

Two ways to run it (sdlc-governance platform/error-tracking.yaml decides which a product may use):

    a product's own    in the product's OpenChoreo project, so it runs in each environment's own
                       account and region, next to the data its error reports describe: required
                       for payments and data in India, which always have clusters of their own
    a workspace's      `--shared-by PAY,FARM`: one GlitchTip per environment in the workspace's own
                       project on its shared clusters, for the products that share them, each with
                       an organization of its own in it (README)

Either way it is:

    Resource glitchtip-db          PostgreSQL (postgres-crossplane): events, issues, the task queue
                                   and the cache; kept when unbound
    Component glitchtip            the UI and the event intake (the DSN host), port 8000, external:
                                   mobile apps report straight to it
    Component glitchtip-worker     event processing, alerts and clean-up

Secrets come from OpenChoreo SecretReferences the platform team creates first (README).
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

IMAGE = "glitchtip/glitchtip:v6.0.10"
HERE = Path(__file__).resolve().parent
SIZES = {"production": "medium"}  # everything else small


def render(project: str, domain: str, from_email: str, environments: list[str], namespace: str = "default",
           retention_days: int = 90, shared_by: list[str] | None = None) -> list[dict]:
    """`shared_by`: the products whose reports it takes, when it is a workspace's (in the
    workspace's own project); empty for a product's own."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", project):
        raise ValueError(f"project {project!r} is not an OpenChoreo name")
    shared = sorted({p.strip().upper() for p in (shared_by or []) if p.strip()})
    if any(not re.fullmatch(r"[A-Z][A-Z0-9]{1,11}", p) for p in shared):
        raise ValueError(f"shared_by {shared_by!r}: product ids, 2-12 capitals and digits")
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain):
        raise ValueError(f"domain {domain!r} is not a host name")
    owner = {"projectName": project}
    docs: list[dict] = [{
        "apiVersion": "openchoreo.dev/v1alpha1", "kind": "Resource",
        "metadata": {"name": "glitchtip-db", "namespace": namespace},
        "spec": {"owner": owner, "type": {"kind": "ClusterResourceType", "name": "postgres-crossplane"},
                 "parameters": {"database": "glitchtip", "version": "17"}},
    }]
    for env in environments:
        docs.append({
            "apiVersion": "openchoreo.dev/v1alpha1", "kind": "ResourceReleaseBinding",
            "metadata": {"name": f"glitchtip-db-{env}", "namespace": namespace},
            "spec": {"owner": {**owner, "resourceName": "glitchtip-db"}, "environment": env,
                     # Error history outlives a re-deploy: never deleted with its binding.
                     "retainPolicy": "Retain",
                     "resourceTypeEnvironmentConfigs": {"size": SIZES.get(env, "small")}},
        })
    start = (HERE / "start.sh").read_text()
    for name, role, endpoint in (("glitchtip", "web", True), ("glitchtip-worker", "worker", False)):
        docs.append({
            "apiVersion": "openchoreo.dev/v1alpha1", "kind": "Component",
            "metadata": {"name": name, "namespace": namespace,
                         "annotations": {"openchoreo.dev/description":
                                         "Self-hosted GlitchTip error tracking (Valxel platform)"
                                         + (f", shared by {', '.join(shared)}" if shared else ""),
                                         **({"valxel.io/shared-by": ",".join(shared)} if shared else {})}},
            "spec": {"owner": owner, "componentType": {"kind": "ClusterComponentType", "name": "deployment/service"},
                     "autoDeploy": True},
        })
        env_vars = [
            {"key": "SERVER_ROLE", "value": role},
            {"key": "PORT", "value": "8000"},
            {"key": "GLITCHTIP_DOMAIN", "value": f"https://{domain}"},
            {"key": "CSRF_TRUSTED_ORIGINS", "value": f"https://{domain}"},
            {"key": "DEFAULT_FROM_EMAIL", "value": from_email},
            {"key": "ENABLE_USER_REGISTRATION", "value": "false"},
            {"key": "ENABLE_ORGANIZATION_CREATION", "value": "false"},
            {"key": "GLITCHTIP_MAX_EVENT_LIFE_DAYS", "value": str(retention_days)},
            {"key": "DEBUG", "value": "false"},
            {"key": "SECRET_KEY", "valueFrom": {"secretKeyRef": {"name": "glitchtip", "key": "secret-key"}}},
            {"key": "EMAIL_URL", "valueFrom": {"secretKeyRef": {"name": "glitchtip", "key": "email-url"}}},
        ]
        workload = {
            "apiVersion": "openchoreo.dev/v1alpha1", "kind": "Workload",
            "metadata": {"name": name, "namespace": namespace},
            "spec": {
                "owner": {**owner, "componentName": name},
                "dependencies": {"resources": [{"ref": "glitchtip-db", "envBindings": {
                    "host": "DB_HOST", "port": "DB_PORT", "database": "DB_NAME", "username": "DB_USER",
                    "password": "DB_PASSWORD"}}]},
                "container": {"image": IMAGE, "command": ["sh", "/valxel/start.sh"], "env": env_vars,
                              "files": [{"key": "start.sh", "mountPath": "/valxel", "value": start}]},
            },
        }
        if endpoint:
            # The DSN host: mobile apps on the internet report here, as do the web app (through its
            # own /sentry/ path) and the backends. Sign-in to the UI is GlitchTip's own (no sign-up).
            workload["spec"]["endpoints"] = {"http": {"type": "HTTP", "port": 8000, "visibility": ["external"]}}
        docs.append(workload)
    return docs


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--project", required=True,
                   help="the product's OpenChoreo project, or the workspace's for a shared one")
    p.add_argument("--domain", required=True, help="GlitchTip's public host, e.g. errors.emr.valxel.dev")
    p.add_argument("--from-email", required=True)
    p.add_argument("--environments", default="dev,staging,production")
    p.add_argument("--namespace", default="default")
    p.add_argument("--retention-days", type=int, default=90)
    p.add_argument("--shared-by", default="", help="a workspace's GlitchTip: the products sharing it, PAY,FARM")
    a = p.parse_args(argv)
    docs = render(a.project, a.domain, a.from_email, [e for e in a.environments.split(",") if e], a.namespace,
                  a.retention_days, shared_by=[x for x in a.shared_by.split(",") if x])
    yaml.safe_dump_all(docs, sys.stdout, sort_keys=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
