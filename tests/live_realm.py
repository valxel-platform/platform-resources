"""Signs in to a real Keycloak built from the rendered keycloak-realm Composition and checks what its
tokens carry: Keycloak's defaults decide that as much as the Composition does, so its text alone can't.

    python3 tests/live_realm.py <rendered.yaml> <xr.yaml> <keycloak url>    # admin / admin, throwaway only
"""

import base64
import hashlib
import html
import json
import re
import secrets
import sys
import urllib.error
import urllib.request
from urllib.parse import parse_qs, quote, urlencode, urlparse

import yaml

rendered, xr_file, url = sys.argv[1:4]
docs = [d for d in yaml.safe_load_all(open(rendered)) if d]
xr = yaml.safe_load(open(xr_file))["spec"]
EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS = "urn:ietf:params:oauth:token-type:access_token"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


_opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))


def http(method, to, body=None, form=None, headers=None):
    data = json.dumps(body).encode() if body is not None else urlencode(form).encode() if form else None
    kind = {"Content-Type": "application/json"} if body is not None else {}
    try:
        r = _opener.open(urllib.request.Request(to, data=data, method=method, headers={**kind, **(headers or {})}))
    except urllib.error.HTTPError as e:
        r = e
    text = r.read().decode()
    return r.status, r.headers, json.loads(text) if text.startswith(("{", "[")) else text


admin = http("POST", f"{url}/realms/master/protocol/openid-connect/token", form={
    "grant_type": "password", "client_id": "admin-cli", "username": "admin", "password": "admin"})[2]["access_token"]


def api(method, path, body=None):
    status, headers, out = http(method, f"{url}/admin/{path}", body, headers={"Authorization": f"Bearer {admin}"})
    assert status < 300, (method, path, status, out)
    return out or headers.get("Location", "").rsplit("/", 1)[-1]


def of(kind):
    return [(d["metadata"]["name"], d["spec"]["forProvider"]) for d in docs if d["kind"] == kind]


# --- the rendered objects, as provider-keycloak sends them
realm = of("Realm")[0][1]
R = f"realms/{realm['realm']}"
lockout = realm["securityDefenses"]["bruteForceDetection"]
api("POST", "realms", {
    "realm": realm["realm"], "enabled": True, "sslRequired": realm["sslRequired"], "accessTokenLifespan": 300,
    "revokeRefreshToken": realm["revokeRefreshToken"], "refreshTokenMaxReuse": realm["refreshTokenMaxReuse"],
    "passwordPolicy": realm["passwordPolicy"], "bruteForceProtected": True,
    "failureFactor": lockout["maxLoginFailures"]})
events = of("RealmEvents")[0][1]
api("PUT", f"{R}/events/config", {k: events[k] for k in events if k != "realmIdRef"})
clients, client_ids, roles = {}, {}, {}
for name, c in of("Client"):
    clients[name] = api("POST", f"{R}/clients", {
        "clientId": c["clientId"], "protocol": "openid-connect", "publicClient": c["accessType"] == "PUBLIC",
        "secret": "test", "fullScopeAllowed": c.get("fullScopeAllowed", True),
        "standardFlowEnabled": c["standardFlowEnabled"], "directAccessGrantsEnabled": False,
        "redirectUris": c.get("validRedirectUris", []),
        "attributes": {"standard.token.exchange.enabled": str(c["standardTokenExchangeEnabled"]).lower()}})
    client_ids[c["clientId"]] = c
for name, r in of("Role"):
    where = f"{R}/clients/{clients[r['clientIdRef']['name']]}/roles" if "clientIdRef" in r else f"{R}/roles"
    api("POST", where, {"name": r["name"]})
    roles[name] = api("GET", f"{where}/{quote(r['name'])}")
for name, r in of("Role"):
    if r.get("compositeRolesRefs"):
        api("POST", f"{R}/roles/{quote(r['name'])}/composites", [roles[x["name"]] for x in r["compositeRolesRefs"]])
for _, m in of("AudienceProtocolMapper"):
    api("POST", f"{R}/clients/{clients[m['clientIdRef']['name']]}/protocol-mappers/models", {
        "name": m["name"], "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
        "config": {"included.client.audience": m["includedClientAudience"], "access.token.claim": "true"}})
for _, m in of("RoleMapper"):
    role = roles[m["roleIdRef"]["name"]]
    api("POST", f"{R}/clients/{clients[m['clientIdRef']['name']]}/scope-mappings/clients/{role['containerId']}", [role])

# --- a person who holds every role of the product: what limits a token is the client, not the person
PASSWORD = "correct horse battery"
person = api("POST", f"{R}/users", {
    "username": "nurse", "email": "nurse@example.test", "firstName": "N", "lastName": "N", "emailVerified": True,
    "enabled": True, "credentials": [{"type": "password", "value": PASSWORD}]})
api("POST", f"{R}/users/{person}/role-mappings/realm", [roles[n] for n, r in of("Role") if "clientIdRef" not in r])
TOKEN = f"{url}/realms/{realm['realm']}/protocol/openid-connect/token"
AUTH = TOKEN.removesuffix("token") + "auth"
permissions = {a["audience"]: set(a.get("permissions") or []) for a in xr["apis"]}


def auth(client):
    return {"client_id": client} | ({} if client_ids[client]["accessType"] == "PUBLIC" else {"client_secret": "test"})


def sign_in(client):
    back, verifier = client_ids[client]["validRedirectUris"][0], secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    _, headers, page = http("GET", AUTH + "?" + urlencode({
        "client_id": client, "response_type": "code", "redirect_uri": back, "scope": "openid",
        "code_challenge": challenge, "code_challenge_method": "S256"}))
    cookies = "; ".join(c.split(";", 1)[0] for c in headers.get_all("Set-Cookie"))
    form = html.unescape(re.search(r'action="([^"]+)"', page).group(1))
    _, headers, _ = http("POST", form, form={"username": "nurse", "password": PASSWORD}, headers={"Cookie": cookies})
    code = parse_qs(urlparse(headers["Location"]).query)["code"][0]
    status, _, got = http("POST", TOKEN, form={**auth(client), "grant_type": "authorization_code", "code": code,
                                               "redirect_uri": back, "code_verifier": verifier})
    assert status == 200, got
    return got


def reach(token):
    """{API: the permissions the token carries for it}, for every API in its audience."""
    body = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    aud = claims.get("aud") or []
    held = claims.get("resource_access") or {}
    return {a: set((held.get(a) or {}).get("roles") or []) for a in ([aud] if isinstance(aud, str) else aud)}


subject = None
for app in xr["apps"]:
    if not client_ids[app["client"]].get("validRedirectUris"):
        continue  # no sign-in address in this environment
    tokens = sign_in(app["client"])
    got = reach(tokens["access_token"])
    want = {a: permissions.get(a, set()) for a in app["calls"]}
    assert got == want, f"{app['client']}: the design allows {want}, its token carries {got}"
    refresh = {**auth(app["client"]), "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
    assert [http("POST", TOKEN, form=refresh)[0] for _ in range(2)] == [200, 400], "a refresh token worked twice"
    subject = subject or sign_in(app["client"])["access_token"]  # the replay above ended that session
    print(f"{app['client']}: reaches {sorted(got)}, refresh token used once")

tried = 0
for caller in xr["apis"]:
    if not caller["calls"] or caller["audience"] not in reach(subject):
        continue  # Keycloak exchanges a token only for a client in its audience
    for target in permissions.keys() - {caller["audience"]}:
        status, _, got = http("POST", TOKEN, form={
            **auth(caller["audience"]), "grant_type": EXCHANGE, "subject_token": subject,
            "subject_token_type": ACCESS, "audience": target})
        allowed = target in caller["calls"]
        assert (status == 200) == allowed, f"{caller['audience']} -> {target}: design {allowed}, Keycloak {status} {got}"
        if allowed:
            assert reach(got["access_token"]) == {target: permissions[target]}
        tried += 1
        print(f"{caller['audience']} -> {target}: {'exchanged' if allowed else 'refused'}")
assert subject and tried, "the sample realm exercised no sign-in or no exchange"
now = api("GET", R)
assert now["bruteForceProtected"] and now["failureFactor"] == 5
