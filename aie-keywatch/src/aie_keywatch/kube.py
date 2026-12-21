"""Kubernetes client setup.

Credential choice: an explicit ``KUBECONFIG`` wins (laptop, or an admin running it by hand);
otherwise the pod's own ServiceAccount is used (the normal in-cluster mode, with the small Role
from the Helm chart). The kubernetes client writes decoded certificates and keys of a kubeconfig
to disk, so they go to a private 0700 directory that is removed at exit, never to /tmp.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

from kubernetes import client, config


def core_api() -> client.CoreV1Api:
    kubeconfig = os.environ.get("KUBECONFIG")
    if kubeconfig:
        private = tempfile.mkdtemp(prefix="keywatch-")  # mkdtemp creates it with mode 0700
        atexit.register(shutil.rmtree, private, ignore_errors=True)
        config.load_kube_config(config_file=kubeconfig, temp_file_path=private)
    elif os.environ.get("KUBERNETES_SERVICE_HOST"):
        config.load_incluster_config()
    else:
        private = tempfile.mkdtemp(prefix="keywatch-")
        atexit.register(shutil.rmtree, private, ignore_errors=True)
        config.load_kube_config(temp_file_path=private)
    return client.CoreV1Api()
