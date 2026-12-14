#!/usr/bin/env python3
"""
Sync PCAI project membership into Keycloak, for the PCAI access gate (any framework chart).

For each configured project it:
  1. ensures realm role  <role>   exists          (e.g. sp-pcai-access)
  2. ensures group       <group>  exists          (e.g. sp-pcai)
  3. ensures the group grants the role
  4. makes the group's members = users bound by RoleBindings in the project namespace
     (+ extraMembers, which are always kept)

Standard library only. Config comes from /config/sync.json, secrets from env.
DRY_RUN=true: report what it finds and what it would change, change nothing.
"""
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

CONFIG_PATH = os.environ.get("SYNC_CONFIG", "/config/sync.json")
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

# Marker set on groups this job owns. It never changes a group without it.
NEW_GROUP = "<new-group>"   # dry-run stand-in id for a group that would be created
MANAGED_ATTR = "managedBy"
MANAGED_VAL = "pcai-access-gate-sync"
# Which tile (<namespace>/<release>) owns the group. Only the owner's sync may change it,
# so two tiles can never fight over one group.
OWNER_ATTR = "managedByOwner"

# Names the job refuses to touch: Keycloak defaults and the roles PCAI itself relies on.
# Extended at run time by protectedNames from values.
RESERVED = {"admin", "ua-enabled", "offline_access", "uma_authorization", "member", "user"}

# Every write the job is able to make. Anything else is refused before it is sent.
#   create a realm role            POST   /roles
#   create a group                 POST   /groups
#   mark an adopted group          PUT    /groups/<managed id>          (attributes only)
#   give a managed group its role  POST   /groups/<managed id>/role-mappings/realm
#   add / remove a group member    PUT    /users/<id>/groups/<managed id>
#                                  DELETE /users/<id>/groups/<managed id>
# There is no write that deletes or edits a role, deletes a group, or edits a user.
WRITE_RULES = [
    ("POST", re.compile(r"^/roles$"), None),
    ("POST", re.compile(r"^/groups$"), None),
    ("PUT", re.compile(r"^/groups/(?P<gid>[^/]+)$"), "gid"),
    ("POST", re.compile(r"^/groups/(?P<gid>[^/]+)/role-mappings/realm$"), "gid"),
    ("PUT", re.compile(r"^/users/[^/]+/groups/(?P<gid>[^/]+)$"), "gid"),
    ("DELETE", re.compile(r"^/users/[^/]+/groups/(?P<gid>[^/]+)$"), "gid"),
]


def reserved(name):
    n = (name or "").strip().lower()
    return (not n) or n in RESERVED or n.startswith("default-roles-")


def log(msg):
    print(msg, flush=True)


def ssl_ctx(cafile=None):
    ctx = ssl.create_default_context()
    if cafile and os.path.exists(cafile):
        ctx.load_verify_locations(cafile)
    return ctx


def http(method, url, ctx, token=None, body=None, form=None, ok=(200, 201, 204)):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None), dict(r.headers)
    except urllib.error.HTTPError as e:
        if e.code in ok:
            return e.code, None, dict(e.headers)
        detail = e.read().decode(errors="replace")[:300]
        return e.code, {"error": detail}, dict(e.headers)


class Keycloak:
    def __init__(self, issuer, client_id, client_secret, cafile, dry_run):
        if "/realms/" not in issuer:
            sys.exit(f"issuerUrl must look like https://<host>/realms/<realm>, got {issuer}")
        base, realm = issuer.rstrip("/").split("/realms/", 1)
        self.admin = f"{base}/admin/realms/{realm}"
        self.ctx = ssl_ctx(cafile)
        self.dry = dry_run
        self.managed = set()        # group ids this job owns; writes to any other group are refused
        st, tok, _ = http("POST", f"{issuer.rstrip('/')}/protocol/openid-connect/token", self.ctx,
                          form={"grant_type": "client_credentials",
                                "client_id": client_id, "client_secret": client_secret})
        if st != 200:
            sys.exit(f"Keycloak login as {client_id} failed ({st}): {tok}")
        self.token = tok["access_token"]

    def call(self, method, path, body=None, ok=(200, 201, 204)):
        return http(method, self.admin + path, self.ctx, token=self.token, body=body, ok=ok)

    def check_write(self, method, path, body):
        for m, rx, gid_key in WRITE_RULES:
            mt = rx.match(path)
            if m != method or not mt:
                continue
            if gid_key and mt.group(gid_key) not in self.managed:
                raise RuntimeError(f"blocked {method} {path}: group is not managed by this sync")
            if method == "POST" and path == "/roles" and reserved((body or {}).get("name")):
                raise RuntimeError(f"blocked: refusing to create reserved role {body.get('name')}")
            if method == "POST" and path.endswith("/role-mappings/realm"):
                for r in body or []:
                    if reserved(r.get("name")):
                        raise RuntimeError(f"blocked: refusing to assign reserved role {r.get('name')}")
            if method == "PUT" and gid_key and path.startswith("/groups/"):
                if set(body or {}) - {"id", "name", "attributes"}:
                    raise RuntimeError("blocked: group update may only set attributes")
            return
        raise RuntimeError(f"blocked {method} {path}: not an allowed write")

    def write(self, method, path, body=None, what=""):
        self.check_write(method, path, body)
        if self.dry:
            log(f"    [dry-run] would {what}")
            return 204, None, {}
        st, res, hdr = self.call(method, path, body)
        if st not in (200, 201, 204):
            raise RuntimeError(f"{what} failed ({st}): {res}")
        log(f"    {what}")
        return st, res, hdr

    def ensure_role(self, name):
        st, role, _ = self.call("GET", f"/roles/{urllib.parse.quote(name)}")
        if st == 200:
            return role          # existing role: used as-is, never modified
        if st != 404:
            raise RuntimeError(f"reading role {name} failed ({st}): {role}")
        self.write("POST", "/roles", {"name": name, "description": "Managed by PCAI access-gate sync"},
                   what=f"create realm role {name}")
        if self.dry:
            return {"name": name, "id": None}
        return self.call("GET", f"/roles/{urllib.parse.quote(name)}")[1]

    def ensure_group(self, name, adopt, owner, take_over_from=""):
        """Return (group id, managed). managed=False means: exists but isn't ours; leave it alone."""
        st, found, _ = self.call("GET", f"/groups?search={urllib.parse.quote(name)}&exact=true&briefRepresentation=true")
        if st != 200:
            raise RuntimeError(f"searching group {name} failed ({st}): {found}")
        for g in found or []:
            if g.get("name") == name:
                st, full, _ = self.call("GET", f"/groups/{g['id']}")
                if st != 200:
                    raise RuntimeError(f"reading group {name} failed ({st}): {full}")
                attrs = full.get("attributes") or {}
                if MANAGED_VAL in (attrs.get(MANAGED_ATTR) or []):
                    current = (attrs.get(OWNER_ATTR) or [""])[0]
                    if current == owner:
                        self.managed.add(g["id"])
                        return g["id"], True
                    if current and current != take_over_from:
                        log(f"    ! group {name} is managed by another tile ({current}); leaving it untouched. "
                            f"Let that tile sync this project and only allow the role here "
                            f"(allowedGroups), or give this tile its own role/group names. "
                            f"To move ownership here on purpose set takeOverFrom: \"{current}\".")
                        return g["id"], False
                    why = f"take over from {current}" if current else "record owner (group from an older chart version)"
                    self.managed.add(g["id"])
                    self.write("PUT", f"/groups/{g['id']}",
                               {"id": g["id"], "name": full.get("name", name),
                                "attributes": {**attrs, OWNER_ATTR: [owner]}},
                               what=f"{why}: owner of {name} is now {owner}")
                    return g["id"], True
                if not adopt:
                    log(f"    ! group {name} already exists and was not created by this sync; leaving it "
                        f"untouched. Set adoptExisting: true to let the sync manage it.")
                    return g["id"], False
                self.managed.add(g["id"])
                self.write("PUT", f"/groups/{g['id']}",
                           {"id": g["id"], "name": full.get("name", name),
                            "attributes": {**attrs, MANAGED_ATTR: [MANAGED_VAL], OWNER_ATTR: [owner]}},
                           what=f"adopt existing group {name} (owner {owner})")
                return g["id"], True
        _, _, hdr = self.write("POST", "/groups",
                               {"name": name, "attributes": {MANAGED_ATTR: [MANAGED_VAL], OWNER_ATTR: [owner]}},
                               what=f"create group {name} (owner {owner})")
        if self.dry:
            self.managed.add(NEW_GROUP)
            return NEW_GROUP, True
        loc = hdr.get("Location") or hdr.get("location") or ""
        if loc:
            gid = loc.rstrip("/").split("/")[-1]
            self.managed.add(gid)
            return gid, True
        for g in self.call("GET", f"/groups?search={urllib.parse.quote(name)}&exact=true")[1] or []:
            if g.get("name") == name:
                self.managed.add(g["id"])
                return g["id"], True
        raise RuntimeError(f"group {name} created but not found")

    def ensure_group_role(self, gid, role):
        if gid == NEW_GROUP:
            log(f"    [dry-run] would assign role {role['name']} to the new group")
            return
        st, mapped, _ = self.call("GET", f"/groups/{gid}/role-mappings/realm")
        if any(r.get("name") == role["name"] for r in (mapped or [])):
            return
        self.write("POST", f"/groups/{gid}/role-mappings/realm",
                   [{"id": role["id"], "name": role["name"]}], what=f"assign role {role['name']} to group")

    def group_members(self, gid):
        if gid == NEW_GROUP:
            return {}
        members, first = {}, 0
        while True:
            st, page, _ = self.call("GET", f"/groups/{gid}/members?first={first}&max=200&briefRepresentation=true")
            if st != 200:
                raise RuntimeError(f"listing group members failed ({st}): {page}")
            for u in page or []:
                members[u["id"]] = u
            if not page or len(page) < 200:
                return members
            first += 200

    def find_user(self, ident, match):
        field = "email" if match == "email" else "username"
        st, users, _ = self.call("GET", f"/users?{field}={urllib.parse.quote(ident)}&exact=true")
        if st != 200:
            raise RuntimeError(f"user lookup {ident} failed ({st}): {users}")
        users = [u for u in users or [] if (u.get(field) or "").lower() == ident.lower()]
        return users[0] if users else None


def project_users(ns, role_ref_filter, strip_prefix, ctx, token):
    url = f"https://kubernetes.default.svc/apis/rbac.authorization.k8s.io/v1/namespaces/{ns}/rolebindings"
    st, res, _ = http("GET", url, ctx, token=token)
    if st != 200:
        raise RuntimeError(f"cannot list RoleBindings in {ns} ({st}): {res}")
    rx = re.compile(role_ref_filter) if role_ref_filter else None
    users, seen = set(), []
    for rb in res.get("items", []):
        ref = rb.get("roleRef", {}).get("name", "")
        subs = rb.get("subjects") or []
        seen.append((rb["metadata"]["name"], ref,
                     [f"{s.get('kind')}:{s.get('name')}" for s in subs]))
        if rx and not rx.search(ref):
            continue
        for s in subs:
            if s.get("kind") != "User":
                continue
            name = s.get("name", "")
            if strip_prefix and name.startswith(strip_prefix):
                name = name[len(strip_prefix):]
            if name:
                users.add(name)
    return users, seen


def main():
    cfg = json.load(open(CONFIG_PATH))
    RESERVED.update(n.strip().lower() for n in cfg.get("protectedNames", []) if n.strip())
    dry = os.environ.get("DRY_RUN", "true").lower() == "true"
    if not cfg.get("owner"):
        sys.exit("config is missing owner (<namespace>/<release>)")
    log(f"PCAI access-gate sync  (dry-run={dry}, owner={cfg['owner']})")

    kc = Keycloak(cfg["issuerUrl"], os.environ["SYNC_CLIENT_ID"], os.environ["SYNC_CLIENT_SECRET"],
                  cfg.get("caFile"), dry)
    k8s_ctx = ssl_ctx(f"{SA_DIR}/ca.crt")
    k8s_token = open(f"{SA_DIR}/token").read().strip()

    failures = 0
    for p in cfg["projects"]:
        log(f"\n== project {p['name']}  namespace={p['namespace']}  role={p['role']}  group={p['group']}")
        try:
            if reserved(p["role"]) or reserved(p["group"]):
                raise RuntimeError(f"refusing reserved role/group name ({p['role']}, {p['group']})")
            wanted, seen = project_users(p["namespace"], cfg.get("roleRefFilter", ""),
                                         cfg.get("userPrefixStrip", ""), k8s_ctx, k8s_token)
            log("  RoleBindings found:")
            for name, ref, subs in seen:
                log(f"    {name}  roleRef={ref}  subjects={subs}")
            project_empty = not wanted
            wanted |= set(p.get("extraMembers") or [])
            log(f"  members to sync: {sorted(wanted) or '(none)'}")

            gid, managed = kc.ensure_group(p["group"], cfg.get("adoptExisting", False),
                                           cfg["owner"], cfg.get("takeOverFrom", ""))
            if not managed:
                failures += 1
                continue
            role = kc.ensure_role(p["role"])
            kc.ensure_group_role(gid, role)

            current = kc.group_members(gid)
            match = cfg.get("userMatch", "username")
            wanted_ids = {}
            for ident in sorted(wanted):
                u = kc.find_user(ident, match)
                if not u:
                    log(f"    ! no Keycloak user with {match}={ident} (skipped)")
                    continue
                wanted_ids[u["id"]] = ident
                if u["id"] not in current:
                    kc.write("PUT", f"/users/{u['id']}/groups/{gid}", what=f"add {ident} to {p['group']}")
            if project_empty:
                log("  ! no members found in the project namespace; not removing anyone "
                    "(protects against a wrong namespace or a transient read problem)")
            elif cfg.get("removeMissing", True):
                for uid, u in current.items():
                    if uid not in wanted_ids:
                        kc.write("DELETE", f"/users/{uid}/groups/{gid}",
                                 what=f"remove {u.get('username')} from {p['group']}")
            log(f"  done: {len(wanted_ids)} member(s) in sync")
        except Exception as e:  # keep going with other projects
            failures += 1
            log(f"  ERROR: {e}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
