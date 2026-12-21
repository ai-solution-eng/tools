#!/usr/bin/env python3
"""Make a model InferenceService a Mooncake client.

WHAT GOES IN THE ISVC, AND WHY IT IS NOT EVERYTHING
---------------------------------------------------
KServe Serverless wraps the predictor in a Knative Revision, and Knative
validates that revision template far more strictly than it validates a Pod:

  hostPath volumes               never allowed
  env valueFrom.fieldRef         gated by kubernetes.podspec-fieldref
  securityContext.capabilities   gated by kubernetes.podspec-securitycontext

On the G2 unit those gates are closed, so anything a catalog cannot express has
to be injected at the POD level instead - by the Kyverno policy in deploy/.
This script therefore writes only the catalog-expressible part into the ISVC:

  * the two serve flags
  * the static env vars
  * MOONCAKE_RDMA=true          (a literal - the Kyverno policy keys on it)
  * MC_FORCE_HCA=true           (RDMA; a missing HCA becomes a startup error)
  * MOONCAKE_DEVICE=<verbs>     (RDMA, --device; pins the HCA)
  * nodeSelector pin            (--node; per-node pools need it)

and, in Knative-safe mode, REMOVES anything a previous run may have written
that Knative will reject, so a half-applied patch cannot wedge the controller.

--raw-deployment switches to the full pod-spec patch (fieldRef env vars, device
limit, IPC_LOCK, /dev/infiniband) for a KServe RawDeployment cluster with no
Knative in front of it.

ROLLOUT
-------
Patching an ISVC rolls a new Knative revision. With minReplicas >= 1 the
outgoing revision keeps its pod: min-scale is fixed when a revision is created,
revisions are immutable, and no annotation will scale an old one to zero. (An
earlier version of this script patched autoscaling.knative.dev/minScale on the
revision to try. That is the wrong key - Knative reads min-scale - so it lowered
nothing, and because Knative copies revision annotations into the pod template
it instead triggered a rolling restart of the live revision.)

So: apply the patch, wait for the new revision to report Ready, then DELETE the
previous revision, which is the only thing that actually removes its pod. Both
revisions hold a pod until then - that is the price of not taking the endpoint
down. --keep-old-revision leaves the old one in place.

A pinned 4-GPU model may not fit twice on its node: the new revision stays
Pending until the old pod is gone. Then the wait below times out and prints the
delete command; run that (or delete the old revision first, with brief downtime).

NODE PINNING AND PER-NODE POOLS
-------------------------------
--node writes spec.predictor.nodeSelector kubernetes.io/hostname=<node>
(Knative's nodeselector gate is enabled on G2). A model using a per-node
Mooncake pool must be pinned to that pool's node; otherwise a reschedule puts it
on the other node, talking to the wrong master or across the fabric.

Usage:
  export KUBECONFIG=~/SSH/G2/g2_kubeconfig.yaml
  export https_proxy=socks5://127.0.0.1:1080
  python3 scripts/patch-model-mooncake.py --isvc deepseek-v41-flash-offload \
    --protocol rdma --master mooncake-scs04-master.mooncake.svc.cluster.local \
    --node pcai-se-scs04.hst.lab --device mlx5_0 --dry-run
"""
import argparse
import json
import re
import subprocess
import sys
import time

CONTAINER = "/spec/predictor/containers/0"
PREDICTOR = "/spec/predictor"

FLAGS = ["--hicache-storage-backend", "mooncake",
         "--hicache-storage-prefetch-policy", "timeout"]

FIELDREF_NAMES = ("MOONCAKE_LOCAL_HOSTNAME", "MOONCAKE_HOST_ID")
RDMA_LIMIT = "rdma/rdma_shared_device_a"
INFINIBAND = "infiniband"

KUBE = ["kubectl"]

# The RDMA device node directory the NVIDIA device plugin exposes on the host. A
# RawDeployment pod mounts it as a hostPath volume to reach the HCAs. Knative
# rejects hostPath, which is why it is written only under --raw-deployment.
INFINIBAND_DEVICE_DIR = "/dev/infiniband"

# Seconds between polls of the ISVC status while waiting for the new revision to
# report Ready. Tunable with --poll-interval, and clipped to the deadline below.
POLL_INTERVAL_SECONDS = 15

# Kubernetes names are checked against their grammar before they reach an argv.
# No shell is involved, but kubectl reads any element that starts with "-" as a
# flag: --isvc=--kubeconfig=/x would otherwise be a flag, not a name.
LABEL_RE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
SUBDOMAIN_RE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")


def is_rfc1123_label(value):
    """RFC 1123 label: what a namespace and a store namespace must be."""
    return len(value) <= 63 and LABEL_RE.fullmatch(value) is not None


def is_rfc1123_subdomain(value):
    """RFC 1123 subdomain: what an InferenceService or revision name must be."""
    return len(value) <= 253 and SUBDOMAIN_RE.fullmatch(value) is not None


def _exec(cmd):
    """Run one argv list, return its CompletedProcess; never exits.

    The single exec path in this file. The argv is a non-empty list of strings
    and shell=False is explicit, so no element can be re-parsed as shell syntax.
    policy_present() needs the exit status as data, so this never touches the
    exit code; run() is the wrapper that stops the script on a failure.
    """
    if not isinstance(cmd, (list, tuple)) or not cmd or not all(isinstance(a, str) for a in cmd):
        raise TypeError("the exec path takes a non-empty argv list of strings, never a shell string")
    # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit — argv list of str, no shell
    return subprocess.run(list(cmd), shell=False, capture_output=True, check=False)


def run(cmd, check=True):
    """Run an argv list, return stdout; stop with the kubectl context help on failure."""
    proc = _exec(cmd)
    if proc.returncode == 0:
        return proc.stdout
    if not check:
        return b""
    detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
    sys.stderr.write(detail + "\n\n")
    sys.stderr.write(
        "kubectl failed. This script uses whatever context your shell provides -\n"
        "export the cluster settings first, do not pass them here:\n"
        "  export KUBECONFIG=~/SSH/G2/g2_kubeconfig.yaml\n"
        "  export https_proxy=socks5://127.0.0.1:1080\n"
        "  python3 %s --isvc <name> --protocol rdma\n" % sys.argv[0])
    sys.exit(2)


def _isvc_error(ns, isvc, detail):
    """Stop with one message: kubectl answered with something that is not an ISVC."""
    print(f"ERROR: could not read ISVC {isvc} in namespace {ns}: {detail}.")
    print("       Ask the API directly to see what it returns:")
    print(f"  kubectl -n {ns} get isvc {isvc} -o json")
    sys.exit(2)


def get_isvc(ns, isvc):
    """Read one ISVC as JSON, or stop with one clear message and exit 2.

    kubectl can exit 0 with an empty or truncated body when a proxy or a webhook
    answers instead of the API server. json.loads then raised JSONDecodeError - a
    traceback with no ISVC or namespace in it - and a payload that decoded to null
    surfaced later as an AttributeError, while a silent {} made current_revision()
    report that there was nothing to retire."""
    raw = run(KUBE + ["-n", ns, "get", "isvc", isvc, "-o", "json"])
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        _isvc_error(ns, isvc, f"kubectl answered with text that is not JSON ({exc})")
    if not isinstance(obj, dict):
        _isvc_error(ns, isvc, f"kubectl answered with JSON {type(obj).__name__!r}, not an ISVC object")
    if not obj:
        _isvc_error(ns, isvc, "kubectl answered with an empty JSON object")
    return obj


def current_revision(ns, isvc):
    """The revision KServe last rolled out.

    KServe keeps it under status.components.predictor; a bare Knative Service
    keeps it at the top level. Read both. The first version of this script only
    read the latter, which is always empty on a KServe ISVC, so current_revision
    returned None, the scale-down was skipped with a warning, and every patch
    left the outgoing revision holding its pod."""
    status = get_isvc(ns, isvc).get("status") or {}
    comp = ((status.get("components") or {}).get("predictor") or {})
    return (comp.get("latestReadyRevision")
            or comp.get("latestCreatedRevision")
            or status.get("latestReadyRevisionName")
            or status.get("latestCreatedRevisionName"))


def policy_present():
    """True / False / None. None means we could not tell (no RBAC to read a
    cluster-scoped ClusterPolicy)."""
    proc = _exec(KUBE + ["get", "clusterpolicy", "mlis-mooncake-rdma", "-o", "name"])
    if proc.returncode == 0:
        return bool((proc.stdout or b"").strip())
    err = (proc.stderr or b"").decode("utf-8", "replace")
    if "NotFound" in err or "not found" in err.lower():
        return False
    return None


def wait_for_new_revision(ns, isvc, previous, timeout, interval=POLL_INTERVAL_SECONDS):
    """Block until the ISVC reports a ready revision that is not 'previous'."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = get_isvc(ns, isvc).get("status") or {}
        comp = ((status.get("components") or {}).get("predictor") or {})
        ready = comp.get("latestReadyRevision") or status.get("latestReadyRevisionName")
        if ready and ready != previous:
            return ready
        print("  waiting for the new revision to become ready (latest ready: %s)..."
              % (ready or "-"))
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        # The poll interval is deliberate (--poll-interval, 15s by default) and
        # clipped to what is left of --timeout, so the last sleep cannot overshoot
        # the deadline and keep the script alive past it.
        # nosemgrep: python.lang.best-practice.arbitrary-sleep — deliberate poll, clipped to the deadline
        time.sleep(min(interval, remaining))
    return None


def delete_revision(ns, revision):
    if not is_rfc1123_subdomain(revision):
        print(f"WARNING: not deleting revision {revision!r} - the name the API reported")
        print("         is not a valid Kubernetes name, so it is never handed to kubectl.")
        print(f"         Check it by hand with: kubectl -n {ns} get revisions")
        return
    run(KUBE + ["-n", ns, "delete", "revision", revision, "--ignore-not-found=true"])


def plan(container, predictor, protocol, master, raw, node="", device=""):
    """Decide every change and explain it. Returns (patches, notes).

    Env, volumeMounts, volumes and securityContext are written as whole-list
    replacements rather than index-level adds: the lists are small, the result
    is idempotent, and it cannot mis-index when entries are also being removed.
    Args are append-only because sglang parses argv in order and the existing
    list is the model's tuned command line.
    """
    patches, notes = [], []

    # ---- serve flags
    args = list(container.get("args") or [])
    missing = []
    for i in range(0, len(FLAGS), 2):
        if FLAGS[i] not in args:
            missing.extend([FLAGS[i], FLAGS[i + 1]])
    if missing:
        if container.get("args") is None:
            patches.append({"op": "add", "path": CONTAINER + "/args", "value": missing})
        else:
            for value in missing:
                patches.append({"op": "add", "path": CONTAINER + "/args/-", "value": value})
        notes.append("added serve flags: " + " ".join(missing))

    # ---- env
    had_env = container.get("env") is not None
    env = [dict(e) for e in (container.get("env") or [])]
    want = [
        {"name": "MOONCAKE_MASTER", "value": master + ":50051"},
        {"name": "MOONCAKE_TE_META_DATA_SERVER",
         "value": "http://" + master + ":8080/metadata"},
        {"name": "MOONCAKE_PROTOCOL", "value": protocol},
        {"name": "MOONCAKE_GLOBAL_SEGMENT_SIZE", "value": "0"},
        {"name": "MOONCAKE_CHECK_SERVER", "value": "1"},
    ]
    if protocol == "rdma":
        want.append({"name": "MOONCAKE_RDMA", "value": "true"})
        want.append({"name": "MC_FORCE_HCA", "value": "true"})
        if device:
            want.append({"name": "MOONCAKE_DEVICE", "value": device})
    if raw:
        want.append({"name": "MOONCAKE_LOCAL_HOSTNAME",
                     "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}})
        want.append({"name": "MOONCAKE_HOST_ID",
                     "valueFrom": {"fieldRef": {"fieldPath": "spec.nodeName"}}})

    changed = False
    for item in want:
        idx = next((i for i, e in enumerate(env) if e.get("name") == item["name"]), None)
        if idx is None:
            env.append(item)
            changed = True
            notes.append("added env " + item["name"])
        elif env[idx] != item:
            env[idx] = item
            changed = True
            notes.append("updated env " + item["name"])

    if not raw:
        kept = []
        for e in env:
            if e.get("name") in FIELDREF_NAMES and (e.get("valueFrom") or {}).get("fieldRef"):
                notes.append("removed env %s - a Knative revision cannot carry "
                             "valueFrom.fieldRef" % e.get("name"))
                changed = True
                continue
            kept.append(e)
        env = kept

    if protocol != "rdma":
        rdma_only = {"MOONCAKE_RDMA", "MC_FORCE_HCA", "MOONCAKE_DEVICE"}
        removed = [e.get("name") for e in env if e.get("name") in rdma_only]
        if removed:
            notes.append("removed RDMA-only env: " + ", ".join(removed) + " (tcp)")
            env = [e for e in env if e.get("name") not in rdma_only]
            changed = True

    if changed:
        patches.append({"op": "replace" if had_env else "add",
                        "path": CONTAINER + "/env", "value": env})

    # ---- node pin (per-node pools)
    if node:
        selector = dict(predictor.get("nodeSelector") or {})
        if selector.get("kubernetes.io/hostname") != node:
            selector["kubernetes.io/hostname"] = node
            patches.append({"op": "replace" if predictor.get("nodeSelector") is not None
                            else "add",
                            "path": PREDICTOR + "/nodeSelector", "value": selector})
            notes.append(f"pinned to node {node} (nodeSelector kubernetes.io/hostname)")

    # ---- rdma plumbing
    limits = dict(((container.get("resources") or {}).get("limits") or {}))
    had_sc = container.get("securityContext") is not None
    sc = dict(container.get("securityContext") or {})
    caps = list(((sc.get("capabilities") or {}).get("add")) or [])
    mounts = [dict(m) for m in (container.get("volumeMounts") or [])]
    vols = [dict(v) for v in (predictor.get("volumes") or [])]

    if raw and protocol == "rdma":
        if "IPC_LOCK" not in caps:
            # CAP_IPC_LOCK lifts RLIMIT_MEMLOCK so the mlock'd registered segment
            # can be created; without it mooncake falls back to TCP (or fails the
            # registration). The Kyverno policy grants the same capability on the
            # Knative path, where Knative would reject it in the pod template.
            # nosemgrep: AEGIS-LLM-013 — CAP_IPC_LOCK lifts RLIMIT_MEMLOCK for the mlock'd segment
            caps.append("IPC_LOCK")
            sc["capabilities"] = {"add": caps}
            patches.append({"op": "replace" if had_sc else "add",
                            "path": CONTAINER + "/securityContext", "value": sc})
            notes.append("added securityContext capabilities: IPC_LOCK")
        if RDMA_LIMIT not in limits:
            patches.append({"op": "add",
                            "path": "%s/resources/limits/%s"
                                    % (CONTAINER, RDMA_LIMIT.replace("/", "~1")),
                            "value": "1"})
            notes.append("added limit " + RDMA_LIMIT)
        if not any(m.get("name") == INFINIBAND for m in mounts):
            patches.append({"op": "add", "path": CONTAINER + "/volumeMounts/-",
                            "value": {"name": INFINIBAND, "mountPath": INFINIBAND_DEVICE_DIR}})
            notes.append(f"mounted {INFINIBAND_DEVICE_DIR}")
        if not any(v.get("name") == INFINIBAND for v in vols):
            # hostPath is the only way to hand a pod the RDMA device nodes, and it is
            # written only for --raw-deployment: a Knative revision rejects hostPath.
            # nosemgrep: AEGIS-LLM-012 — required RDMA hostPath device node mount on RawDeployment
            patches.append({"op": "add", "path": PREDICTOR + "/volumes/-",
                            "value": {"name": INFINIBAND,
                                      "hostPath": {"path": INFINIBAND_DEVICE_DIR}}})
            notes.append(f"added hostPath volume {INFINIBAND_DEVICE_DIR}")
    else:
        if "IPC_LOCK" in caps:
            caps = [c for c in caps if c != "IPC_LOCK"]
            if caps:
                sc["capabilities"] = {"add": caps}
            else:
                sc.pop("capabilities", None)
            if sc:
                patches.append({"op": "replace", "path": CONTAINER + "/securityContext",
                                "value": sc})
            else:
                patches.append({"op": "remove", "path": CONTAINER + "/securityContext"})
            notes.append("removed IPC_LOCK - Knative gates securityContext.capabilities; "
                         "the policy injects it at the pod")
        if RDMA_LIMIT in limits:
            patches.append({"op": "remove",
                            "path": "%s/resources/limits/%s"
                                    % (CONTAINER, RDMA_LIMIT.replace("/", "~1"))})
            notes.append("removed limit %s - the policy injects it at the pod" % RDMA_LIMIT)
        if any(m.get("name") == INFINIBAND for m in mounts):
            mounts = [m for m in mounts if m.get("name") != INFINIBAND]
            patches.append({"op": "replace", "path": CONTAINER + "/volumeMounts",
                            "value": mounts})
            notes.append("removed the /dev/infiniband mount - hostPath is not allowed in "
                         "a Knative revision")
        if any(v.get("name") == INFINIBAND for v in vols):
            vols = [v for v in vols if v.get("name") != INFINIBAND]
            patches.append({"op": "replace", "path": PREDICTOR + "/volumes", "value": vols})
            notes.append("removed the infiniband volume")

    return patches, notes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--isvc", required=True)
    ap.add_argument("--namespace", default="project-user-andrew-bydlon")
    ap.add_argument("--store-namespace", default="mooncake")
    ap.add_argument("--master", default="",
                    help="master service host only (no scheme, no port), e.g. "
                         "mooncake-scs04-master.mooncake.svc.cluster.local; default "
                         "<store-namespace>-master.<store-namespace>.svc.cluster.local")
    ap.add_argument("--node", default="",
                    help="pin the serving pod to this node (nodeSelector "
                         "kubernetes.io/hostname); required when it uses a per-node pool")
    ap.add_argument("--device", default="",
                    help="RDMA verbs device(s) for MOONCAKE_DEVICE (e.g. mlx5_0); "
                         "only valid with --protocol rdma")
    ap.add_argument("--protocol", choices=["tcp", "rdma"], default="tcp")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--raw-deployment", action="store_true",
                    help="KServe RawDeployment (no Knative): write the fieldRef env vars "
                         "and the RDMA plumbing into the ISVC itself")
    ap.add_argument("--allow-missing-policy", action="store_true",
                    help="proceed with --protocol rdma even though the Kyverno policy "
                         "could not be found")
    ap.add_argument("--keep-old-revision", action="store_true",
                    help="leave the previous revision (and its pod) in place instead of "
                         "deleting it once the new one is ready")
    ap.add_argument("--timeout", type=int, default=1800,
                    help="seconds to wait for the new revision to become ready")
    ap.add_argument("--poll-interval", type=int, default=POLL_INTERVAL_SECONDS,
                    help="seconds between ISVC status polls while waiting "
                         "(default: %(default)s)")
    args = ap.parse_args()

    # Everything below reaches kubectl as an argv element. There is no shell, but
    # kubectl parses any element that starts with "-" as a flag, so a name like
    # --isvc=--kubeconfig=/somewhere would be read as a flag, not as a name.
    # Refuse anything that is not a Kubernetes name before anything is executed.
    for flag, value in (("--namespace", args.namespace), ("--store-namespace", args.store_namespace)):
        if not is_rfc1123_label(value):
            print(f"ERROR: {flag} {value!r} is not a valid Kubernetes namespace.")
            print("       Use an RFC 1123 label: 1-63 chars of [a-z0-9-], starting and")
            print("       ending with an alphanumeric.")
            return 2
    if not is_rfc1123_subdomain(args.isvc):
        print(f"ERROR: --isvc {args.isvc!r} is not a valid InferenceService name.")
        print("       Use an RFC 1123 subdomain: 1-253 lowercase alphanumerics, '-'")
        print("       and '.' separators.")
        return 2
    if args.poll_interval <= 0:
        print(f"ERROR: --poll-interval must be a positive number of seconds (got {args.poll_interval}).")
        return 2
    if args.master and not is_rfc1123_subdomain(args.master):
        print(f"ERROR: --master {args.master!r} is not a bare DNS host.")
        print("       Pass the service host only (no http://, no :port, no path), e.g.")
        print("       mooncake-scs04-master.mooncake.svc.cluster.local")
        return 2
    if args.node and (not is_rfc1123_subdomain(args.node) or len(args.node) > 63):
        print(f"ERROR: --node {args.node!r} is not a valid node name (RFC 1123, <=63 chars).")
        return 2
    if args.device and args.protocol != "rdma":
        print("ERROR: --device is only used with --protocol rdma.")
        return 2
    if args.device and re.fullmatch(r"[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*", args.device) is None:
        print(f"ERROR: --device {args.device!r} must be comma-separated verbs device names (e.g. mlx5_0).")
        return 2

    master = (args.master or
              "%s-master.%s.svc.cluster.local" % (args.store_namespace, args.store_namespace))
    obj = get_isvc(args.namespace, args.isvc)
    predictor = obj["spec"]["predictor"]
    container = predictor["containers"][0]

    raw = args.raw_deployment

    if args.protocol == "rdma" and not args.device:
        print("WARNING: --device not given; MOONCAKE_DEVICE stays unset. On a multi-HCA")
        print("         host (G2 exposes 8 HCAs) pass --device mlx5_0 so both sides use gnd0.")
    if (args.protocol == "rdma" and not args.node
            and not (predictor.get("nodeSelector") or {}).get("kubernetes.io/hostname")):
        print("WARNING: --node not given; the serving pod is not pinned. A per-node pool")
        print("         needs its client on that pool's node; pass --node <hostname>.")

    if args.protocol == "rdma" and not raw:
        present = policy_present()
        if present is False and not args.allow_missing_policy:
            print("ERROR: --protocol rdma on a Knative/KServe ISVC needs the Kyverno policy")
            print("       deploy/kyverno-mlis-mooncake-rdma.yaml. It injects the device limit")
            print("       and IPC_LOCK at pod-create time, where Knative cannot reject them.")
            print("       Install it as a cluster admin, or re-run with")
            print("       --allow-missing-policy to write only the ISVC-expressible part.")
            return 3
        if present is None:
            print("WARNING: could not read ClusterPolicy mlis-mooncake-rdma (no cluster-scoped")
            print("         RBAC for this identity); assuming it is installed.")

    patches, notes = plan(container, predictor, args.protocol, master, raw,
                          node=args.node, device=args.device)

    if not patches:
        print("nothing to do: %s already carries the Mooncake client config" % args.isvc)
        return 0

    print("== %d change(s) ==" % len(patches))
    for note in notes:
        print("  * " + note)
    print("")
    print(json.dumps(patches, indent=2))

    if args.dry_run:
        print("")
        rev = current_revision(args.namespace, args.isvc)
        if args.keep_old_revision:
            print("(--keep-old-revision: %s keeps its pod; two copies until you remove it)"
                  % (rev or "the current revision"))
        elif rev:
            print("(rollout would: apply -> wait for the new revision to report Ready ->")
            print(" delete revision %s, which removes its pod. Two copies during the reload.)" % rev)
        else:
            print("(no current revision found in the status; nothing to retire)")
        return 0

    previous = None if args.keep_old_revision else current_revision(args.namespace, args.isvc)

    run(KUBE + ["-n", args.namespace, "patch", "isvc", args.isvc,
                "--type=json", "-p", json.dumps(patches)])

    if previous:
        print("")
        print("== waiting for the new revision, then retiring %s ==" % previous)
        new_rev = wait_for_new_revision(args.namespace, args.isvc, previous, args.timeout, args.poll_interval)
        if new_rev:
            delete_revision(args.namespace, previous)
            print("  retired %s - %s holds the only copy of the model now."
                  % (previous, new_rev))
        else:
            print("  the new revision was not ready within %ds, so %s is still running."
                  % (args.timeout, previous))
            print("  Remove the old copy once it is ready with:")
            print("    kubectl -n %s delete revision %s" % (args.namespace, previous))

    print("")
    print("Rolled a new revision. Verify once it is up:")
    print("  kubectl -n %s get pods -l serving.kserve.io/inferenceservice=%s"
          % (args.namespace, args.isvc))
    print("  kubectl -n %s logs -f <new-pod> -c kserve-container | grep -iE 'mooncake|rdma|memcpy'"
          % args.namespace)
    print("")
    print("Success is BOTH lines:")
    print("    Mooncake store setup successfully.")
    print("    Mooncake store warmup successfully.")
    if args.node:
        print(f"    Pod pinned to node {args.node} (nodeSelector kubernetes.io/hostname).")
    if args.protocol == "rdma":
        print("and 'Found 1 HCAs' / 'Using RDMA transport', never 'TCP-only environment'.")
        if args.device:
            print(f"and the client pinned to MOONCAKE_DEVICE={args.device}; the store's "
                  "store.rdma.device must name the same device(s).")
        if not raw:
            print("")
            print("The RDMA device and IPC_LOCK come from the Kyverno policy at pod create.")
            print("If the pod has no /dev/infiniband, the policy did not fire - check")
            print("  kubectl get clusterpolicy mlis-mooncake-rdma")
    return 0


if __name__ == "__main__":
    sys.exit(main())
