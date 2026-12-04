"""The login's SQL on its own, and on a real Postgres when DB_LOGINS_TEST_URL names one (a superuser
connection to a database these tests may change; CI runs them against its Postgres service)."""

import os

import pytest

from db_logins import cloud, postgres

URL = os.environ.get("DB_LOGINS_TEST_URL", "")
SPEC = {"login": "emr_transform", "database": "emr", "createSchemas": True, "breakGlass": True, "tokenize": True,
        "reads": [{"schema": "public", "table": "notes",
                   "columns": ["note_id", "patient_id", "signed_at", "clinic_id", "_updated_at"]}]}


def text(stmts, conn=None):
    return "\n".join(s.as_string(conn) for s in stmts)


def login(**kw):
    return postgres.login_from_spec({**SPEC, **kw.pop("spec", {})}, kw.pop("principal", "emr-transform@p.iam"),
                                    kw.pop("kind", "gcp-iam"), **kw)


def test_a_login_gets_its_columns_its_schemas_and_nothing_else():
    import psycopg

    with psycopg.connect(URL) if URL else _nullconn() as conn:
        sql = text(postgres.plan(login(spec={"tokenize": False})), conn if URL else None)
    assert 'grant connect, create on database "emr" to "emr-transform@p.iam"' in sql
    assert ('grant select ("note_id", "patient_id", "signed_at", "clinic_id", "_updated_at") on "public"."notes"'
            ' to "emr-transform@p.iam"') in sql
    assert 'grant "emr_transform_break_glass" to "emr-transform@p.iam" with admin option' in sql
    import re

    for word in ("superuser", "createrole", "createdb", "all", "insert", "update", "delete", "password"):
        assert not re.search(rf"\b{word}\b", sql.lower()), word


def test_without_create_schemas_create_is_taken_back():
    sql = text(postgres.plan(login(spec={"createSchemas": False, "breakGlass": False, "tokenize": False})))
    assert 'grant connect on database "emr"' in sql and 'revoke create on database "emr"' in sql
    assert "break_glass" not in sql and "tokenize" not in sql


def test_the_tokenize_key_is_made_in_the_database_and_only_its_keyholder_reads_it():
    sql = text(postgres.plan(login()))
    assert 'create schema if not exists "emr_transform_key" authorization "emr_transform_keyholder"' in sql
    assert "security definer" in sql and 'revoke all on "emr_transform_key".keys from public' in sql
    assert 'grant execute on function "emr_transform_key".tokenize(text) to "emr-transform@p.iam"' in sql
    assert "select on" not in sql.split("emr_transform_key", 1)[1].lower()  # nobody is granted the key table


def test_azure_principals_are_made_by_their_object_id():
    sql = text(postgres.plan(login(kind="azure-entra", principal="vx-abc", azure_object_id="0000-oid")))
    assert "pgaadauth_create_principal_with_oid('vx-abc', '0000-oid', 'service', false, false)" in sql


def test_a_narrowed_contract_revokes_columns_it_no_longer_gives():
    held = [("public", "notes", "note_id"), ("public", "notes", "body"), ("public", "billing", "amount")]
    sql = text(postgres.stale_columns(login(), held))
    assert 'revoke select ("body") on "public"."notes"' in sql and '"public"."billing"' in sql
    assert '"note_id"' not in sql


@pytest.mark.parametrize("spec,says", [({"login": "Bad-Name"}, "must match"),
                                       ({"reads": [{"table": "t", "columns": []}]}, "lists no columns")])
def test_bad_specs_are_refused(spec, says):
    with pytest.raises(postgres.LoginError, match=says):
        login(spec=spec)


def test_password_sign_in_is_refused_outside_the_test(monkeypatch):
    monkeypatch.delenv("DB_LOGINS_ALLOW_PASSWORD", raising=False)
    with pytest.raises(cloud.NotReady, match="end-to-end test only"):
        cloud.server_from_configmap({"auth": "password", "host": "h", "database": "d", "adminUser": "a"})


def test_identities_become_database_roles():
    gcp = cloud.Server("h", 5432, "emr", "gcp-iam", "valxel-db-logins@p.iam", instance="p:i")
    p = cloud.principal_from_identity(gcp, {"status": {"roleArn": "vx-1a2b@p.iam.gserviceaccount.com"}})
    assert (p.name, p.kind) == ("vx-1a2b@p.iam", "gcp-iam")
    az = cloud.Server("h", 5432, "emr", "azure-entra", "valxel-db-logins")
    p = cloud.principal_from_identity(az, {"status": {"roleName": "vx-1a2b", "principalId": "oid-1"}})
    assert (p.name, p.azure_object_id) == ("vx-1a2b", "oid-1")
    with pytest.raises(cloud.NotReady):
        cloud.principal_from_identity(az, {"status": {"roleName": "vx-1a2b"}})


def test_on_rds_a_principal_is_a_login_role_with_rds_iam():
    aws = cloud.Server("db.example", 5432, "mlflow", "aws-iam", "valxel_db_logins", region="us-east-1",
                       master_secret="arn:aws:secretsmanager:us-east-1:111111111111:secret:rds!db-1")
    p = cloud.principal_from_identity(aws, {"status": {"roleName": "vx-mlflow-1a2b3c4d",
                                                       "roleArn": "arn:aws:iam::111111111111:role/vx-mlflow-1a2b3c4d"}})
    assert (p.name, p.kind) == ("vx-mlflow-1a2b3c4d", "aws-iam")
    sql = text(postgres.plan(login(kind="aws-iam", principal="vx-mlflow-1a2b3c4d")))
    assert 'create role "vx-mlflow-1a2b3c4d" login' in sql and 'grant rds_iam to "vx-mlflow-1a2b3c4d"' in sql
    assert "password" not in sql
    with pytest.raises(cloud.NotReady):
        cloud.principal_from_identity(aws, {"status": {}})


def test_an_rds_configmap_names_its_master_secret_or_waits():
    data = {"auth": "aws-iam", "host": "db.example", "database": "mlflow", "adminUser": "valxel_db_logins",
            "region": "us-east-1", "masterSecretArn": "arn:aws:secretsmanager:us-east-1:1:secret:rds!db-1"}
    s = cloud.server_from_configmap(data)
    assert (s.region, s.master_secret) == ("us-east-1", data["masterSecretArn"])
    with pytest.raises(cloud.NotReady, match="isn't ready"):
        cloud.server_from_configmap({**data, "masterSecretArn": ""})


def test_on_rds_the_master_password_is_read_once_to_make_the_controllers_own_role(monkeypatch):
    import psycopg

    server = cloud.Server("db.example", 5432, "mlflow", "aws-iam", "valxel_db_logins", region="us-east-1",
                          master_secret="arn:aws:secretsmanager:us-east-1:1:secret:rds!db-1")
    monkeypatch.setattr(cloud, "token", lambda auth, server=None: "iam-token")
    tries, made, executed = [], [], []

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, stmt):
            executed.append(stmt.as_string(None))

    def connector(**kw):
        tries.append((kw["user"], kw["password"], kw["sslmode"]))
        if kw["user"] == "valxel_db_logins" and not made:
            raise psycopg.OperationalError('FATAL:  PAM authentication failed for user "valxel_db_logins"')
        return "admin-conn"

    def boot(srv):
        made.append(srv)
        cloud.bootstrap_aws_admin(srv, connector=lambda **kw: (tries.append((kw["user"], "master", kw["sslmode"]))
                                                                or Conn()),
                                  credentials=lambda s: ("valxel_admin", "master-pw"))

    assert cloud.connect(server, connector=connector, bootstrap=boot) == "admin-conn"
    assert tries == [("valxel_db_logins", "iam-token", "require"), ("valxel_admin", "master", "require"),
                     ("valxel_db_logins", "iam-token", "require")]
    assert any('create role "valxel_db_logins" login createrole' in e for e in executed)
    assert 'grant "rds_iam" to "valxel_db_logins"' in executed and 'grant "rds_superuser" to "valxel_db_logins"' in executed
    # Any other failure isn't a bootstrap: it's raised.
    made.clear()

    def refused(**kw):
        raise psycopg.OperationalError("connection timeout expired")

    with pytest.raises(psycopg.OperationalError, match="timeout"):
        cloud.connect(server, connector=refused, bootstrap=boot)
    assert not made


class _nullconn:
    def __enter__(self):
        return None

    def __exit__(self, *a):
        return False


# On a real Postgres: what the login can and can't do.
pg = pytest.mark.skipif(not URL, reason="DB_LOGINS_TEST_URL not set")


@pytest.fixture
def db():
    import psycopg

    with psycopg.connect(URL, autocommit=True) as conn:
        for stmt in ("drop schema if exists dbl_t_key cascade", "drop schema if exists mine cascade",
                     "drop table if exists public.notes", "drop table if exists public.billing"):
            conn.execute(stmt)
        for role in ("dbl_t", "dbl_t_break_glass", "dbl_t_keyholder", "reviewer"):
            conn.execute(f"do $$ begin if exists (select 1 from pg_roles where rolname = '{role}') then "
                         f"execute 'drop owned by {role}'; execute 'drop role {role}'; end if; end $$")
        conn.execute("create table public.notes (note_id text, patient_id text, signed_at timestamptz, clinic_id text,"
                     " body text, _updated_at timestamptz default now())")
        conn.execute("insert into public.notes values ('n1', 'p1', now(), 'c1', 'free text', now())")
        conn.execute("create table public.billing (id text, amount numeric)")
        conn.execute("create role reviewer login password 'reviewer-pw'")
        yield conn


def as_login(sql, password="login-pw-123"):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with psycopg.connect(make_conninfo(URL, user="dbl_t", password=password), autocommit=True) as c:
        return c.execute(sql).fetchall() if sql.lstrip().lower().startswith("select") else c.execute(sql)


@pg
def test_on_postgres_the_login_can_do_exactly_what_it_was_given(db, monkeypatch):
    the = login(kind="password", principal="dbl_t", password="login-pw-123",
                spec={"database": db.info.dbname, "login": "dbl_t"})
    made = postgres.apply(db, the)
    assert made["tokenizeFunction"] == "dbl_t_key.tokenize"
    assert as_login("select note_id, patient_id, signed_at, clinic_id, _updated_at from public.notes")
    for refused in ("select body from public.notes", "select * from public.billing",
                    "insert into public.notes (note_id) values ('x')", "select k from dbl_t_key.keys"):
        with pytest.raises(Exception, match="permission denied"):
            as_login(refused)
    as_login("create schema mine")
    as_login("grant dbl_t_break_glass to reviewer")
    [(token,)] = as_login("select dbl_t_key.tokenize('patient-1')")
    import hashlib
    import hmac

    [(key,)] = db.execute("select k from dbl_t_key.keys").fetchall()
    assert token == "v1:" + hmac.new(key.encode(), b"patient-1", hashlib.sha256).hexdigest()
    assert made["tokenizeKeyVersion"] == 1 and as_login("select dbl_t_key.key_version()") == [(1,)]
    # Again: idempotent, and the key is kept.
    postgres.apply(db, the)
    assert db.execute("select k from dbl_t_key.keys").fetchall() == [(key,)]
    # A narrowed contract takes the column away.
    narrowed = login(kind="password", principal="dbl_t", password="login-pw-123",
                     spec={"database": db.info.dbname, "login": "dbl_t", "reads": [
                         {"schema": "public", "table": "notes", "columns": ["note_id", "_updated_at"]}]})
    postgres.apply(db, narrowed)
    with pytest.raises(Exception, match="permission denied"):
        as_login("select patient_id from public.notes")
    # Removing it keeps what it owns (product data), and says so.
    kept = postgres.remove(db, narrowed)
    assert "still owns mine" in kept
    assert db.execute("select count(*) from pg_roles where rolname = 'dbl_t'").fetchone() == (1,)
    with pytest.raises(Exception, match="permission denied"):
        as_login("select note_id from public.notes")


@pg
def test_on_postgres_a_principal_with_unsafe_attributes_is_refused(db):
    db.execute("create role dbl_t login createrole password 'x'")
    with pytest.raises(postgres.LoginError, match="createrole"):
        postgres.apply(db, login(kind="password", principal="dbl_t", password="x",
                                 spec={"database": db.info.dbname, "login": "dbl_t"}))


def keys(db):
    return db.execute("select version, k is not null, request, retiring_since is not null, destroyed_at is not null"
                      " from dbl_t_key.keys order by version").fetchall()


def versioned(db, **key):
    return login(kind="password", principal="dbl_t", password="login-pw-123",
                 spec={"database": db.info.dbname, "login": "dbl_t", "tokenizeKey": key})


@pg
def test_on_postgres_keys_rotate_and_old_ones_are_destroyed(db):
    postgres.apply(db, versioned(db))
    [(t1,)] = as_login("select dbl_t_key.tokenize('patient-1')")
    # A requested rotation: v2 is active, v1 retiring (kept for the retire window), tokens change.
    made = postgres.apply(db, versioned(db, rotateRequest="yearly-2027"))
    assert made["tokenizeKeyVersion"] == 2
    assert keys(db) == [(1, True, "first", True, False), (2, True, "yearly-2027", False, False)]
    [(t2,)] = as_login("select dbl_t_key.tokenize('patient-1')")
    assert t1.startswith("v1:") and t2.startswith("v2:") and t1[3:] != t2[3:]
    # The same request again rotates nothing.
    postgres.apply(db, versioned(db, rotateRequest="yearly-2027"))
    assert [k[0] for k in keys(db)] == [1, 2]
    # Past the retire window, v1's key is destroyed (its row stays, as a record).
    postgres.apply(db, versioned(db, rotateRequest="yearly-2027", retireAfterDays=0))
    assert keys(db)[0] == (1, False, "first", True, True)
    # Past the cryptoperiod: a new key on its own.
    db.execute("update dbl_t_key.keys set created_at = now() - interval '400 days' where version = 2")
    assert postgres.apply(db, versioned(db))["tokenizeKeyVersion"] == 3
    assert keys(db)[2][2] == "cryptoperiod"
    # Compromised: the replaced key goes at once.
    postgres.apply(db, versioned(db, rotateRequest="leak-2028-01", compromised=True))
    assert keys(db)[2] == (3, False, "cryptoperiod", True, True) and keys(db)[3][0] == 4
    [(t4,)] = as_login("select dbl_t_key.tokenize('patient-1')")
    assert t4.startswith("v4:")


def store_login(db, user, access, **spec):
    return postgres.login_from_spec({"login": user, "database": db.info.dbname, "access": access, **spec}, user,
                                    "password", password=f"{user}-pw-123")


def as_(user, *stmts):
    import psycopg
    from psycopg.conninfo import make_conninfo

    with psycopg.connect(make_conninfo(URL, user=user, password=f"{user}-pw-123"), autocommit=True) as c:
        out = None
        for s in stmts:
            cur = c.execute(s)
            out = cur.fetchall() if cur.description else None
        return out


@pg
def test_on_postgres_an_owner_owns_through_the_stores_role_and_others_read_or_get_columns(db):
    name = db.info.dbname
    for role in ("dbl_rep", "dbl_api", "dbl_tr", f"{name}_owner", f"{name}_reader", "dbl_report_reader"):
        db.execute(f"do $$ begin if exists (select 1 from pg_roles where rolname = '{role}') then "
                   f"execute 'drop owned by {role}'; execute 'drop role {role}'; end if; end $$")
    db.execute("drop table if exists public.visits")
    made = postgres.apply(db, store_login(db, "dbl_rep", "owner", grantRoles=["dbl_report_reader"]))
    assert made["role"] == f"{name}_owner"
    # The owner makes its tables as the store's role, so they don't belong to its login.
    as_("dbl_rep", f"set role {name}_owner", "create table public.visits (id text, patient text, clinic text)",
        "insert into public.visits values ('v1', 'p1', 'c1')", "grant dbl_report_reader to reviewer")
    assert db.execute("select tableowner from pg_tables where tablename = 'visits'").fetchone() == (f"{name}_owner",)
    # A reader reads every table the owner makes, and writes none.
    postgres.apply(db, store_login(db, "dbl_api", "reader"))
    assert as_("dbl_api", "select id from public.visits") == [("v1",)]
    with pytest.raises(Exception, match="permission denied"):
        as_("dbl_api", "insert into public.visits values ('v2', 'p2', 'c2')")
    # A transform gets exactly its columns of the owner's table: the admin acts for the owner.
    postgres.apply(db, store_login(db, "dbl_tr", "columns",
                                   reads=[{"schema": "public", "table": "visits", "columns": ["id", "clinic"]}]))
    assert as_("dbl_tr", "select id, clinic from public.visits") == [("v1", "c1")]
    with pytest.raises(Exception, match="permission denied"):
        as_("dbl_tr", "select patient from public.visits")
    # Taking the owner login away leaves the store's tables where they are.
    assert postgres.remove(db, store_login(db, "dbl_rep", "owner", grantRoles=["dbl_report_reader"])) == ""
    assert db.execute("select count(*) from public.visits").fetchone() == (1,)


def test_owner_and_reader_specs_are_checked():
    with pytest.raises(postgres.LoginError, match="grantRoles is for an owner"):
        login(spec={"access": "reader", "reads": [], "grantRoles": ["x"]})
    with pytest.raises(postgres.LoginError, match="reads is for a columns login"):
        login(spec={"access": "owner"})
