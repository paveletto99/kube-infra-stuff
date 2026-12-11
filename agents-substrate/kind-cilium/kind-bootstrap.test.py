"""Check Kind node address ownership and LoadBalancer provider retention."""

from pathlib import Path
import subprocess
import unittest

import yaml


ROOT = Path(__file__).resolve().parent


class KindBootstrapTests(unittest.TestCase):
    def test_bootstrap_leaves_node_addresses_to_kubelet(self):
        script = (ROOT / "kind-create-cluster-with-registry").read_text()
        configuration = "kind: Cluster\n" + script.split(
            "kind: Cluster\n", 1
        )[1].split("\nEOF", 1)[0]
        cluster = yaml.safe_load(configuration)

        for patch in cluster.get("kubeadmConfigPatches", []):
            for document in yaml.safe_load_all(patch):
                with self.subTest(kind=document["kind"]):
                    controller_args = document.get(
                        "controllerManager", {}
                    ).get("extraArgs", {})
                    kubelet_args = document.get(
                        "nodeRegistration", {}
                    ).get("kubeletExtraArgs", {})
                    self.assertNotIn("cloud-provider", controller_args)
                    self.assertNotIn("cloud-provider", kubelet_args)

    def test_cloud_provider_kind_still_runs_for_load_balancers(self):
        result = subprocess.run(
            [
                "make", "--no-print-directory", "-n",
                "kind-cloud-provider-start", "CRI_ENGINE=docker",
            ],
            cwd=ROOT.parent,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn("--network kind", result.stdout)
        self.assertIn("--enable-lb-port-mapping", result.stdout)
        self.assertIn("--enable-default-ingress=false", result.stdout)
        self.assertIn("--gateway-channel=disabled", result.stdout)


if __name__ == "__main__":
    unittest.main()
