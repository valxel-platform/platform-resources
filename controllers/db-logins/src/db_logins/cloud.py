"""Signing in without stored passwords, and finding the identity a login is for.

The controller signs in to a database as the platform's own identity, which the database's
Composition made its admin: a Cloud SQL IAM user with cloudsqlsuperuser (GCP), the server's
Microsoft Entra administrator (Azure), or an RDS IAM user (AWS). Its password is a short-lived
access token from the controller's workload identity, asked for at each connection.

RDS (aws-iam) can't name an IAM admin when it makes the instance: only its master user, whose
password RDS makes and rotates in Secrets Manager. So the first time an RDS database is reached the
controller reads that secret once, signs in as the master user, and makes its own role
(valxel_db_logins: login, createrole, rds_iam, rds_superuser); from then on it signs in as that
role with IAM tokens, and never reads the master password again.

What a database offers is in its ConfigMap <database>-sql-admin, made by its Composition (no
secret in it): host, port, database, auth, adminUser, and on GCP the instance (project:instance).

A workload signs in as its own workload identity (the component's WorkloadIdentity, which the
platform already makes per component):
  - AWS: a database role named for the component's IAM role, with rds_iam; the role may
    rds-db:connect as that user only (the database's Composition grants it).
  - GCP: the service account's IAM database user, named its email without .gserviceaccount.com.
    The controller makes it through the Cloud SQL Admin API (users.insert, CLOUD_IAM_SERVICE_ACCOUNT).
  - Azure: the user-assigned identity's name, made a principal by the Entra admin with its object
    (principal) id.
`password` (ConfigMap auth, and a login's principal) is for the end-to-end test only: the
controller refuses it unless DB_LOGINS_ALLOW_PASSWORD=1, which no environment sets.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

GCP_SUFFIX = ".gserviceaccount.com"
GCP_SCOPE = "https://www.googleapis.com/auth/sqlservice.login"
AZURE_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"
SQLADMIN = "https://sqladmin.googleapis.com/v1/projects/{project}/instances/{instance}/users"


class NotReady(Exception):
    """Something the login needs isn't there yet (the identity, its status); retried later."""


@dataclass(frozen=True)
class Server:
    host: str
    port: int
    database: str
    auth: str  # gcp-iam | azure-entra | aws-iam | password
    admin_user: str
    instance: str = ""  # GCP: project:instance
    password_secret: str = ""  # password only (end-to-end test)
    region: str = ""  # AWS
    master_secret: str = ""  # AWS: the RDS-managed master secret's ARN, for the one-time bootstrap


def password_allowed() -> bool:
    return os.environ.get("DB_LOGINS_ALLOW_PASSWORD") == "1"


def server_from_configmap(data: dict[str, str]) -> Server:
    auth = data.get("auth", "")
    if auth not in ("gcp-iam", "azure-entra", "aws-iam", "password"):
        raise NotReady(f"the database's ConfigMap names no known auth ({auth!r})")
    if auth == "password" and not password_allowed():
        raise NotReady("password sign-in is for the end-to-end test only (VX-20)")
    if auth == "aws-iam" and not (data.get("host") and data.get("region") and data.get("masterSecretArn")):
        raise NotReady("the RDS instance isn't ready yet (no host, region or master secret in its ConfigMap)")
    return Server(host=data["host"], port=int(data.get("port", "5432")), database=data["database"], auth=auth,
                  admin_user=data["adminUser"], instance=data.get("instance", ""),
                  password_secret=data.get("passwordSecret", ""), region=data.get("region", ""),
                  master_secret=data.get("masterSecretArn", ""))


def token(auth: str, server: Server | None = None) -> str:
    """A short-lived access token for the controller's own workload identity."""
    if auth == "aws-iam" and server is not None:
        import boto3

        rds = boto3.client("rds", region_name=server.region)
        return str(rds.generate_db_auth_token(DBHostname=server.host, Port=server.port, DBUsername=server.admin_user,
                                              Region=server.region))
    if auth == "gcp-iam":
        import google.auth
        import google.auth.transport.requests

        creds, _ = google.auth.default(scopes=[GCP_SCOPE])
        creds.refresh(google.auth.transport.requests.Request())
        return str(creds.token)
    if auth == "azure-entra":
        from azure.identity import DefaultAzureCredential

        return DefaultAzureCredential().get_token(AZURE_SCOPE).token
    raise ValueError(auth)


def connect(server: Server, password: str = "", *, connector: Any = None, bootstrap: Any = None) -> Any:
    import psycopg

    def attempt() -> Any:
        secret = password if server.auth == "password" else token(server.auth, server)
        return (connector or psycopg.connect)(
            host=server.host, port=server.port, dbname=server.database, user=server.admin_user, password=secret,
            sslmode="disable" if server.auth == "password" else "require", autocommit=True, connect_timeout=10,
            application_name="valxel-db-logins")

    try:
        return attempt()
    except psycopg.OperationalError as exc:
        # RDS: the controller's role isn't there yet (a new instance). Make it once, then sign in as it.
        if server.auth != "aws-iam" or "authentication failed" not in str(exc):
            raise
        (bootstrap or bootstrap_aws_admin)(server)
        return attempt()


@dataclass(frozen=True)
class Principal:
    name: str  # the database role
    kind: str  # gcp-iam | azure-entra | aws-iam | password
    azure_object_id: str = ""
    email: str = ""  # GCP: the service account


def principal_from_identity(server: Server, identity: dict[str, Any]) -> Principal:
    """The database role a component's WorkloadIdentity signs in as."""
    status = identity.get("status") or {}
    if server.auth == "gcp-iam":
        email = str(status.get("roleArn") or "")
        if not email.endswith(GCP_SUFFIX):
            raise NotReady("the component's service account isn't ready yet")
        return Principal(name=email.removesuffix(GCP_SUFFIX), kind="gcp-iam", email=email)
    if server.auth == "azure-entra":
        name, oid = str(status.get("roleName") or ""), str(status.get("principalId") or "")
        if not (name and oid):
            raise NotReady("the component's managed identity isn't ready yet")
        return Principal(name=name, kind="azure-entra", azure_object_id=oid)
    if server.auth == "aws-iam":
        name = str(status.get("roleName") or "")
        if not name:
            raise NotReady("the component's IAM role isn't ready yet")
        return Principal(name=name, kind="aws-iam")
    raise NotReady(f"a component identity can't sign in to a {server.auth} database")


def ensure_gcp_user(server: Server, principal: Principal) -> None:
    """The Cloud SQL IAM database user for a service account (no database roles: grants come after)."""
    import google.auth
    import google.auth.transport.requests

    project, _, instance = server.instance.partition(":")
    if not (project and instance):
        raise NotReady("the database's ConfigMap names no Cloud SQL instance")
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/sqlservice.admin"])
    session = google.auth.transport.requests.AuthorizedSession(creds)
    url = SQLADMIN.format(project=project, instance=instance)
    resp = session.post(url, json={"name": principal.name, "type": "CLOUD_IAM_SERVICE_ACCOUNT"}, timeout=30)
    if resp.status_code not in (200, 409):  # 409: it exists
        raise NotReady(f"Cloud SQL didn't make the IAM user {principal.name}: {resp.status_code} {resp.text[:200]}")


AWS_ADMIN_GRANTS = ("rds_iam", "rds_superuser")


def master_credentials(server: Server) -> tuple[str, str]:
    """The RDS master user and password, from the secret RDS keeps for it (the bootstrap only)."""
    import json

    import boto3

    sm = boto3.client("secretsmanager", region_name=server.region)
    got = json.loads(sm.get_secret_value(SecretId=server.master_secret)["SecretString"])
    return str(got["username"]), str(got["password"])


def bootstrap_aws_admin(server: Server, *, connector: Any = None, credentials: Any = None) -> None:
    """Make the controller's own IAM role on an RDS instance, signed in once as the master user."""
    import psycopg
    from psycopg import sql

    user, password = (credentials or master_credentials)(server)
    conn = (connector or psycopg.connect)(host=server.host, port=server.port, dbname=server.database, user=user,
                                         password=password, sslmode="require", autocommit=True, connect_timeout=10,
                                         application_name="valxel-db-logins-bootstrap")
    admin = sql.Identifier(server.admin_user)
    with conn:
        conn.execute(sql.SQL(
            "do $$ begin if not exists (select 1 from pg_roles where rolname = {}) then"
            " create role {} login createrole; end if; end $$").format(sql.Literal(server.admin_user), admin))
        for granted in AWS_ADMIN_GRANTS:
            conn.execute(sql.SQL("grant {} to {}").format(sql.Identifier(granted), admin))
