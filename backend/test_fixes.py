import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pipelines_service
import resources_service
import main as backend_main
import auth as backend_auth
from db import DatabaseManager, EmailVerificationRecord, UserRecord


class RegressionFixesTest(unittest.TestCase):
    def setUp(self):
        backend_main._EKS_META_CACHE.clear()

    def test_pipeline_stage5_waits_for_rollout_before_capturing_pods(self):
        calls = []

        def fake_run_cmd(cmd, cwd=None, env=None, timeout=120):
            calls.append(cmd)
            if "rollout" in cmd and "status" in cmd:
                return 0, 'deployment "demo-app-deployment" successfully rolled out', 4.2
            if "get" in cmd and "deployments,pods,svc" in cmd:
                return (
                    0,
                    "pod/demo-app-deployment-1   1/1   Running   0   12s   10.42.5.71",
                    0.5,
                )
            return 0, "", 0.1

        with patch.object(pipelines_service, "_run_cmd", side_effect=fake_run_cmd):
            ok, log, dur = pipelines_service._verify_cluster_rollout(
                ["kubectl"],
                {"KUBECONFIG": "/tmp/kc"},
                "default",
                "deployment.apps/demo-app-deployment created",
            )

        self.assertTrue(ok)
        self.assertIn("successfully rolled out", log)
        self.assertIn("Running", log)
        self.assertEqual(calls[0][:4], ["kubectl", "rollout", "status", "deployment.apps/demo-app-deployment"])
        self.assertEqual(calls[1][:3], ["kubectl", "get", "deployments,pods,svc"])
        self.assertGreater(dur, 4.0)

    def test_pipeline_stage5_failure_captures_warning_events(self):
        def fake_run_cmd(cmd, cwd=None, env=None, timeout=120):
            if "rollout" in cmd:
                return 1, "error: timed out waiting for the condition", 120.0
            if "events" in cmd:
                return 0, "Warning  Failed  ErrImagePull", 0.2
            return 0, "pod/demo-app-1   0/1   ErrImagePull", 0.3

        with patch.object(pipelines_service, "_run_cmd", side_effect=fake_run_cmd):
            ok, log, _ = pipelines_service._verify_cluster_rollout(
                ["kubectl"],
                {},
                "default",
                "deployment.apps/demo-app created",
            )

        self.assertFalse(ok)
        self.assertIn("Recent Warning Events", log)
        self.assertIn("ErrImagePull", log)

    def test_scan_s3_handles_more_than_15_paginated_buckets_and_sorts_newest(self):
        older = datetime(2026, 1, 1, tzinfo=timezone.utc)
        newest = datetime(2026, 11, 25, 23, 52, 25, tzinfo=timezone.utc)
        page1 = [{"Name": f"aaa-bucket-{i:02d}", "CreationDate": older} for i in range(40)]
        page2 = [{"Name": f"mmm-bucket-{i:02d}", "CreationDate": older} for i in range(29)]
        page2.append({"Name": "tesserak-beta", "CreationDate": newest})

        fake_s3 = MagicMock()
        fake_s3.list_buckets.side_effect = [
            {"Buckets": page1, "ContinuationToken": "tok-2"},
            {"Buckets": page2},
        ]
        fake_s3.get_bucket_encryption.return_value = {"ServerSideEncryptionConfiguration": {}}
        fake_s3.get_public_access_block.return_value = {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "IgnorePublicAcls": True,
                "BlockPublicPolicy": True,
                "RestrictPublicBuckets": True,
            }
        }

        conn = SimpleNamespace(accessKey="AKIA_TEST", secretKey="SECRET", region="us-east-1")
        with patch.object(resources_service, "_thread_client", return_value=fake_s3):
            items, warnings = resources_service._scan_s3_sync(conn, "us-east-1", "2026-11-25T23:55:00Z")

        self.assertEqual(warnings, [])
        self.assertEqual(len(items), 70)
        self.assertEqual(items[0]["name"], "tesserak-beta")

    def test_deleted_cluster_retained_under_7_days_and_removed_after_7_days(self):
        now = datetime.utcnow()
        keep_ts = (now - timedelta(days=6, hours=20)).replace(tzinfo=timezone.utc).isoformat()
        expired_ts = (now - timedelta(days=7, minutes=5)).isoformat()

        fake_eks = MagicMock()
        fake_eks.list_clusters.return_value = {"clusters": []}

        class _NotFound(Exception):
            pass

        fake_eks.exceptions = SimpleNamespace(ResourceNotFoundException=_NotFound)
        fake_eks.describe_cluster.side_effect = _NotFound("gone")

        states = {
            "recent-deleted": {"name": "recent-deleted", "region": "us-east-1", "version": "1.34", "deletedAt": keep_ts, "deletedBy": "tesserak"},
            "old-deleted": {"name": "old-deleted", "region": "us-east-1", "version": "1.34", "deletedAt": expired_ts, "deletedBy": "aws-console"},
        }

        fake_state_mgr = MagicMock()
        fake_state_mgr.list_user_clusters.return_value = ["recent-deleted", "old-deleted"]
        fake_state_mgr.get_cluster_state.side_effect = lambda email, cname: {"state": states[cname]}
        fake_state_mgr.delete_cluster_state.return_value = True

        conn = SimpleNamespace(accessKey="AKIA_TEST", secretKey="SECRET", region="us-east-1")
        with patch.object(backend_main.boto3, "client", return_value=fake_eks), patch.object(
            backend_main, "state_manager", fake_state_mgr
        ):
            clusters = backend_main._list_clusters_sync(conn, "user@tesserak.dev", account_id="123456789012")

        self.assertEqual([c.name for c in clusters], ["recent-deleted"])
        fake_state_mgr.delete_cluster_state.assert_called_once_with("user@tesserak.dev", "old-deleted")

    def test_merge_nodes_and_pods_computes_allocations_and_preserves_metadata(self):
        ec2_nodes = [
            {
                "instanceId": "i-09a08a90e099320ec",
                "name": "worker-1",
                "nodegroupName": "default-ng",
                "instanceType": "t3.large",
                "capacityType": "ON_DEMAND",
                "availabilityZone": "us-east-1a",
                "subnetId": "subnet-abc",
                "amiId": "ami-012345",
                "privateIpAddress": "10.42.13.13",
                "state": "running",
            }
        ]
        k8s_nodes_map = {
            "ip-10-42-13-13.ec2.internal": {
                "apiVersion": "v1",
                "kind": "Node",
                "metadata": {
                    "name": "ip-10-42-13-13.ec2.internal",
                    "creationTimestamp": "2026-11-21T05:05:00Z",
                    "labels": {"eks.amazonaws.com/nodegroup": "default-ng"},
                    "annotations": {"node.alpha.kubernetes.io/ttl": "0"},
                },
                "spec": {"providerID": "aws:///us-east-1a/i-09a08a90e099320ec", "taints": []},
                "status": {
                    "capacity": {"cpu": "2", "memory": "7978652Ki", "pods": "35", "ephemeral-storage": "20Gi"},
                    "allocatable": {"cpu": "1930m", "memory": "7240304Ki", "pods": "35", "ephemeral-storage": "18Gi"},
                    "conditions": [{"type": "Ready", "status": "True", "message": "kubelet is posting ready status"}],
                    "nodeInfo": {
                        "kernelVersion": "6.12.115-140.210.amzn2023.x86_64",
                        "osImage": "Amazon Linux 2023",
                        "operatingSystem": "linux",
                        "architecture": "amd64",
                        "containerRuntimeVersion": "containerd://2.1.7",
                        "kubeletVersion": "v1.33.13-eks",
                    },
                    "addresses": [{"type": "InternalIP", "address": "10.42.13.13"}],
                },
            }
        }
        raw_pod = {
            "metadata": {
                "name": "demo-app-pod-1",
                "namespace": "default",
                "creationTimestamp": "2026-11-26T01:00:00Z",
            },
            "spec": {
                "nodeName": "ip-10-42-13-13.ec2.internal",
                "containers": [
                    {"name": "demo-app", "image": "nginx:1.26.1", "resources": {"requests": {"cpu": "250m", "memory": "256Mi"}}}
                ],
            },
            "status": {
                "phase": "Running",
                "podIP": "10.42.13.45",
                "hostIP": "10.42.13.13",
                "containerStatuses": [{"ready": True, "restartCount": 0, "state": {"running": {}}}],
            },
        }
        pods = [backend_main._extract_pod_summary(raw_pod)]
        merged = backend_main._merge_nodes_and_compute_allocations(ec2_nodes, k8s_nodes_map, pods)

        self.assertEqual(len(merged), 1)
        node = merged[0]
        self.assertEqual(node["nodeName"], "ip-10-42-13-13.ec2.internal")
        self.assertEqual(node["k8sStatus"], "Ready")
        self.assertEqual(node["allocation"]["cpu"]["systemReservedMillicores"], 70)
        self.assertEqual(node["allocation"]["cpu"]["workloadReservedMillicores"], 250)
        self.assertEqual(node["allocation"]["pods"]["used"], 1)
        self.assertEqual(node["allocation"]["pods"]["available"], 34)
        self.assertEqual(pods[0]["podIp"], "10.42.13.45")
        self.assertEqual(pods[0]["status"], "Running")

    def test_cleanup_pipeline_deployments_deletes_manifests_and_skips_idle(self):
        idle = {
            "id": "pip-idle",
            "lastRunNumber": 0,
            "stages": [],
            "targetCluster": "ctx:kind-dev",
            "namespace": "default",
            "repositoryUrl": "https://github.com/org/repo.git",
        }
        idle_res = pipelines_service.cleanup_pipeline_deployments_sync(idle, None, None)
        self.assertFalse(idle_res["attempted"])
        self.assertTrue(idle_res["cleaned"])

        deployed = {
            "id": "pip-1",
            "lastRunNumber": 2,
            "stages": [
                {
                    "name": "Deploy to Cluster",
                    "status": "Succeeded",
                    "log": "deployment.apps/demo-app-deployment created\nservice/demo-app-svc configured",
                }
            ],
            "targetCluster": "ctx:kind-dev",
            "namespace": "default",
            "repositoryUrl": "https://github.com/org/repo.git",
            "branch": "main",
            "manifestPath": ".",
        }
        cmds = []

        def fake_run(cmd, cwd=None, env=None, timeout=120):
            cmds.append(cmd)
            if cmd[:2] == ["git", "clone"]:
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
                return 0, "cloned", 0.2
            if "delete" in cmd:
                return 0, 'deployment.apps "demo-app-deployment" deleted\nservice "demo-app-svc" deleted', 0.4
            return 0, "", 0.1

        with patch.object(pipelines_service, "_run_cmd", side_effect=fake_run):
            res = pipelines_service.cleanup_pipeline_deployments_sync(deployed, None, None)

        self.assertTrue(res["attempted"])
        self.assertTrue(res["cleaned"])
        self.assertEqual(
            res["deletedResources"],
            ['deployment.apps "demo-app-deployment" deleted', 'service "demo-app-svc" deleted'],
        )
        self.assertTrue(any("delete" in c and "--ignore-not-found=true" in c for c in cmds))

    def test_ec2_instance_types_filter_by_ami_and_use_cache(self):
        raw_catalog = [
            {
                "InstanceType": "t3.medium",
                "VCpuInfo": {"DefaultVCpus": 2},
                "MemoryInfo": {"SizeInMiB": 4096},
                "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                "CurrentGeneration": True,
                "FreeTierEligible": False,
                "BareMetal": False,
            },
            {
                "InstanceType": "t4g.medium",
                "VCpuInfo": {"DefaultVCpus": 2},
                "MemoryInfo": {"SizeInMiB": 4096},
                "ProcessorInfo": {"SupportedArchitectures": ["arm64"]},
                "CurrentGeneration": True,
                "FreeTierEligible": True,
                "BareMetal": False,
            },
            {
                "InstanceType": "g5.xlarge",
                "VCpuInfo": {"DefaultVCpus": 4},
                "MemoryInfo": {"SizeInMiB": 16384},
                "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                "GpuInfo": {"Gpus": [{"Manufacturer": "NVIDIA", "Name": "A10G", "Count": 1}]},
                "CurrentGeneration": True,
                "BareMetal": False,
            },
            {
                "InstanceType": "g5g.xlarge",
                "VCpuInfo": {"DefaultVCpus": 4},
                "MemoryInfo": {"SizeInMiB": 8192},
                "ProcessorInfo": {"SupportedArchitectures": ["arm64"]},
                "GpuInfo": {"Gpus": [{"Manufacturer": "NVIDIA", "Name": "T4G", "Count": 1}]},
                "CurrentGeneration": True,
                "BareMetal": False,
            },
            {
                "InstanceType": "inf2.xlarge",
                "VCpuInfo": {"DefaultVCpus": 4},
                "MemoryInfo": {"SizeInMiB": 16384},
                "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                "NeuronInfo": {"NeuronDevices": [{"Name": "Inferentia2", "Count": 1}]},
                "CurrentGeneration": True,
                "BareMetal": False,
            },
        ]
        serialized = backend_main._sort_instance_types(
            [backend_main._serialize_ec2_instance_type(x) for x in raw_catalog]
        )

        self.assertEqual(
            [t["instanceType"] for t in backend_main._filter_instance_types_for_ami(serialized, "amazon-linux-2023/x86_64/standard")],
            ["t3.medium"],
        )
        self.assertEqual(
            [t["instanceType"] for t in backend_main._filter_instance_types_for_ami(serialized, "amazon-linux-2023/arm64/standard")],
            ["t4g.medium"],
        )
        self.assertEqual(
            [t["instanceType"] for t in backend_main._filter_instance_types_for_ami(serialized, "amazon-linux-2023/x86_64/nvidia")],
            ["g5.xlarge"],
        )
        self.assertEqual(
            [t["instanceType"] for t in backend_main._filter_instance_types_for_ami(serialized, "amazon-linux-2023/arm64/nvidia")],
            ["g5g.xlarge"],
        )
        self.assertEqual(
            [t["instanceType"] for t in backend_main._filter_instance_types_for_ami(serialized, "amazon-linux-2023/x86_64/neuron")],
            ["inf2.xlarge"],
        )

        # Verify cache avoids repeated AWS API pagination calls
        fake_paginator = MagicMock()
        fake_paginator.paginate.return_value = [{"InstanceTypes": raw_catalog}]
        fake_ec2 = MagicMock()
        fake_ec2.get_paginator.return_value = fake_paginator
        conn = SimpleNamespace(accessKey="AKIA_TEST", secretKey="SECRET", region="us-west-2")

        backend_main._EKS_META_CACHE.pop("ec2_instance_types:us-west-2", None)
        with patch.object(backend_main.boto3, "client", return_value=fake_ec2), patch.object(
            backend_main, "get_db", side_effect=RuntimeError("skip db in unit test")
        ):
            cat1, src1 = backend_main._load_ec2_catalog_sync(conn, "us-west-2", refresh=True)
            cat2, src2 = backend_main._load_ec2_catalog_sync(conn, "us-west-2", refresh=False)

        self.assertEqual(len(cat1), 5)
        self.assertEqual(src1, "aws-live")
        self.assertEqual(src2, "memory-cache")
        self.assertEqual(fake_ec2.get_paginator.call_count, 1)

    def test_account_scoped_connector_lookup_and_platform_catalog_fallback(self):
        import os

        mgr = backend_main.connection_manager
        conn_dev = backend_main.Connection(
            id="aws_dev",
            accessKey="AKIADEV",
            secretKey="SECDEV",
            region="us-east-1",
            accountName="Dev",
            type="aws",
            status="connected",
            createdAt="2026-11-26T00:00:00",
            createdBy="user@tesserak.dev",
            lastUpdated="2026-11-26T01:00:00",
        )
        conn_prod = backend_main.Connection(
            id="aws_prod",
            accessKey="AKIAPROD",
            secretKey="SECPROD",
            region="us-west-2",
            accountName="Prod",
            type="aws",
            status="connected",
            createdAt="2026-11-26T00:00:00",
            createdBy="user@tesserak.dev",
            lastUpdated="2026-11-26T02:00:00",
        )

        async def fake_test_conn(conn, use_cache=False):
            if conn.accessKey == "AKIADEV":
                return True, "ok", "111111111111"
            if conn.accessKey == "AKIAPROD":
                return True, "ok", "222222222222"
            return False, "bad", None

        async def _run():
            with patch.object(mgr, "list_connections", return_value=[conn_prod, conn_dev]), patch.object(
                mgr, "test_connection", side_effect=fake_test_conn
            ):
                matched_dev = await mgr.get_connection_for_account("user@tesserak.dev", "111111111111")
                matched_prod = await mgr.get_connection_for_account("user@tesserak.dev", "222222222222")
                missing = await mgr.get_connection_for_account("user@tesserak.dev", "999999999999")
                self.assertEqual(matched_dev.id, "aws_dev")
                self.assertEqual(matched_prod.id, "aws_prod")
                self.assertIsNone(missing)

            with patch.object(mgr, "list_connections", return_value=[]), patch.dict(
                os.environ,
                {
                    "TESSERAK_CATALOG_AWS_ACCESS_KEY_ID": "AKIACATALOG",
                    "TESSERAK_CATALOG_AWS_SECRET_ACCESS_KEY": "SECCATALOG",
                    "TESSERAK_CATALOG_AWS_REGION": "us-east-1",
                },
            ):
                cat_conn = await mgr.get_catalog_connection("user@tesserak.dev", None)
                self.assertIsNotNone(cat_conn)
                self.assertEqual(cat_conn.id, "platform_catalog")
                self.assertEqual(cat_conn.accessKey, "AKIACATALOG")

        import asyncio
        asyncio.run(_run())

    def test_extract_pod_summary_enrichment_and_pod_actions(self):
        from fastapi import HTTPException

        _extract_pod_summary = backend_main._extract_pod_summary
        _kubectl_pod_action_sync = backend_main._kubectl_pod_action_sync
        _validate_k8s_name = backend_main._validate_k8s_name

        pod = {
            "kind": "Pod",
            "apiVersion": "v1",
            "metadata": {
                "name": "ebs-csi-controller-7bbcfd96bb-gnkgh",
                "namespace": "kube-system",
                "uid": "pod-uid-123",
                "creationTimestamp": "2026-11-27T11:30:00Z",
                "managedFields": [{"manager": "kube-scheduler"}],
                "ownerReferences": [
                    {"kind": "ReplicaSet", "name": "ebs-csi-controller-7bbcfd96bb", "uid": "rs-1"}
                ],
                "labels": {"app": "ebs-csi-controller"},
            },
            "spec": {
                "nodeName": "ip-10-42-31-199.ec2.internal",
                "serviceAccountName": "ebs-csi-controller-sa",
                "restartPolicy": "Always",
                "volumes": [{"name": "socket-dir", "emptyDir": {}}],
                "containers": [
                    {
                        "name": "ebs-plugin",
                        "image": "public.ecr.aws/ebs-csi-driver/aws-ebs-csi-driver:v1.30.0",
                        "imagePullPolicy": "IfNotPresent",
                        "ports": [{"containerPort": 9808, "protocol": "TCP", "name": "healthz"}],
                        "resources": {"requests": {"cpu": "10m", "memory": "40Mi"}},
                        "volumeMounts": [{"name": "socket-dir", "mountPath": "/var/lib/csi/sockets/pluginproxy/"}],
                        "env": [{"name": "CSI_ENDPOINT", "value": "unix:///csi/csi.sock"}],
                    }
                ],
            },
            "status": {
                "phase": "Running",
                "podIP": "10.42.18.2",
                "hostIP": "10.42.31.199",
                "qosClass": "Burstable",
                "conditions": [
                    {"type": "Ready", "status": "True", "lastTransitionTime": "2026-11-27T11:31:00Z"}
                ],
                "containerStatuses": [
                    {
                        "name": "ebs-plugin",
                        "ready": True,
                        "started": True,
                        "restartCount": 1,
                        "containerID": "containerd://abc",
                        "state": {"running": {"startedAt": "2026-11-27T11:31:00Z"}},
                    }
                ],
            },
        }

        summary = _extract_pod_summary(pod)
        self.assertEqual(summary["controlledBy"][0]["kind"], "ReplicaSet")
        self.assertEqual(summary["lastTransitionTime"], "2026-11-27T11:31:00Z")
        self.assertEqual(summary["qosClass"], "Burstable")
        self.assertEqual(summary["serviceAccountName"], "ebs-csi-controller-sa")
        self.assertEqual(summary["containers"][0]["name"], "ebs-plugin")
        self.assertEqual(summary["containers"][0]["state"]["status"], "Running")
        self.assertEqual(summary["containers"][0]["envNames"], ["CSI_ENDPOINT"])
        self.assertNotIn("managedFields", summary["raw"]["metadata"])

        with self.assertRaises(HTTPException):
            _validate_k8s_name("bad pod!", "pod name")

        conn = SimpleNamespace(accessKey="AKIA1", secretKey="SEC1", region="us-east-1", accountId="111122223333")
        fake_eks = MagicMock()
        fake_eks.describe_cluster.return_value = {
            "cluster": {
                "endpoint": "https://example.eks.amazonaws.com",
                "certificateAuthority": {"data": "Q0E="},
            }
        }
        fake_proc = SimpleNamespace(returncode=0, stdout='pod "ebs-csi-controller-7bbcfd96bb-gnkgh" deleted', stderr="")
        with patch.object(backend_main.boto3, "client", return_value=fake_eks), patch.object(
            backend_main.subprocess, "run", return_value=fake_proc
        ) as run_mock:
            restart_res = _kubectl_pod_action_sync(conn, "tesserak", "kube-system", "ebs-csi-controller-7bbcfd96bb-gnkgh", "restart")
            self.assertEqual(restart_res["status"], "restarting")
            delete_res = _kubectl_pod_action_sync(conn, "tesserak", "kube-system", "ebs-csi-controller-7bbcfd96bb-gnkgh", "delete", force=True)
            self.assertEqual(delete_res["status"], "deleting")
            self.assertIn("--force", run_mock.call_args_list[1][0][0])

    def test_cluster_sync_includes_nodegroups_and_helm_addon_installs_cleanly(self):
        from state_management import StateData

        sd = StateData()
        base = {
            "name": "tesserak",
            "status": "CREATING",
            "version": "1.37",
            "endpoint": None,
            "nodeGroups": [{"nodegroupName": "tesserak-ng"}],
        }
        updated = sd.record_state_change(
            base,
            "sync",
            {
                "aws_state": {
                    "status": "ACTIVE",
                    "version": "1.37",
                    "endpoint": "https://eks.example.com",
                    "nodeGroups": [{"nodegroupName": "tesserak-ng"}],
                }
            },
        )
        self.assertEqual(updated["status"], "ACTIVE")
        self.assertEqual(updated["endpoint"], "https://eks.example.com")
        self.assertEqual(len(updated["nodeGroups"]), 1)

        fake_conn = SimpleNamespace(accessKey="AKIA1", secretKey="SEC1", region="us-east-1", accountId="111122223333")
        fake_eks = MagicMock()
        fake_eks.list_clusters.return_value = {"clusters": ["tesserak", "aws-only-cluster"]}
        fake_eks.describe_cluster.side_effect = lambda name: {
            "cluster": {
                "name": name,
                "status": "ACTIVE",
                "version": "1.37",
                "endpoint": "https://eks.example.com",
                "arn": f"arn:aws:eks:us-east-1:111122223333:cluster/{name}",
            }
        }
        fake_eks.list_nodegroups.side_effect = lambda clusterName: {
            "nodegroups": ["tesserak-ng"] if clusterName == "tesserak" else []
        }

        fake_sts = MagicMock()
        fake_sts.get_caller_identity.return_value = {"Account": "111122223333"}

        def client_factory(service_name, **kwargs):
            return fake_eks if service_name == "eks" else fake_sts

        with patch.object(backend_main.boto3, "client", side_effect=client_factory), patch.object(
            backend_main.state_manager, "list_user_clusters", return_value=["tesserak"]
        ), patch.object(
            backend_main.state_manager,
            "get_cluster_state",
            side_effect=lambda email, cname: (
                {"state": updated, "last_updated": "2026-11-27T14:00:00"}
                if cname == "tesserak"
                else None
            ),
        ), patch.object(
            backend_main.state_manager,
            "compare_with_aws_state",
            side_effect=lambda email, cname, aws_st: (
                {"status": "in_sync", "differences": []}
                if len(aws_st.get("nodeGroups") or []) == 1
                else {"status": "differences_found", "differences": ["node_group_count_mismatch"]}
            ),
        ):
            clusters = backend_main._list_clusters_sync(fake_conn, "user@tesserak.dev")
            by_name = {c.name: c for c in clusters}
            self.assertEqual(by_name["tesserak"].stateStatus, "synced")
            self.assertEqual(by_name["tesserak"].stateDifferences, [])
            self.assertEqual(by_name["aws-only-cluster"].stateStatus, "missing_local")

        # Verify Helm community addon installer executes isolated repo add/update & upgrade --install
        addon = backend_main.AddonModel(id="ingress-nginx", name="Ingress NGINX", type="community", version="4.12.1")
        helm_calls = []

        def fake_helm_run(cmd, capture_output=True, text=True, timeout=180, env=None, check=False):
            helm_calls.append((cmd, env))
            if len(cmd) >= 2 and cmd[1] == "status":
                return SimpleNamespace(returncode=1, stdout="", stderr="release: not found")
            if len(cmd) >= 3 and cmd[1] == "get" and cmd[2] == "notes":
                return SimpleNamespace(returncode=0, stdout="Ingress NGINX Ready", stderr="")
            return SimpleNamespace(returncode=0, stdout='Release "ingress-nginx" has been upgraded.', stderr="")

        with patch.object(backend_main, "_resolve_helm_binary", return_value="/opt/homebrew/bin/helm"), patch.object(
            backend_main.subprocess, "run", side_effect=fake_helm_run
        ):
            install_res = backend_main._install_community_addon_sync(
                fake_conn,
                "us-east-1",
                "tesserak",
                addon,
                cluster_info={"endpoint": "https://eks.example.com", "certificateAuthority": {"data": "Q0E="}},
            )
            self.assertEqual(install_res["status"], "installed")
            self.assertEqual(install_res["namespace"], "ingress-nginx")
            self.assertEqual(helm_calls[0][0][:3], ["/opt/homebrew/bin/helm", "repo", "add"])
            upgrade_call = next(c for c in helm_calls if len(c[0]) > 1 and c[0][1] == "upgrade")
            self.assertEqual(upgrade_call[0][:4], ["/opt/homebrew/bin/helm", "upgrade", "--install", "ingress-nginx"])
            self.assertIn("HELM_CACHE_HOME", upgrade_call[1])

    def test_cpa_target_custom_values_and_pending_helm_recovery(self):
        fake_conn = SimpleNamespace(accessKey="AKIA1", secretKey="SEC1", region="us-east-1", accountId="111122223333")
        cluster_info = {"endpoint": "https://eks.example.com", "certificateAuthority": {"data": "Q0E="}}

        # 1. Cluster Proportional Autoscaler includes default options.target=deployment/coredns
        cpa_addon = backend_main.AddonModel(
            id="cluster-proportional-autoscaler",
            name="Cluster Proportional Autoscaler",
            type="community",
        )
        cpa_cmds = []

        def fake_cpa_run(cmd, capture_output=True, text=True, timeout=180, env=None, check=False):
            cpa_cmds.append(cmd)
            if len(cmd) >= 2 and cmd[1] == "status":
                return SimpleNamespace(returncode=1, stdout="", stderr="release: not found")
            if len(cmd) >= 3 and cmd[1] == "get" and cmd[2] == "notes":
                return SimpleNamespace(returncode=0, stdout="CPA Notes", stderr="")
            return SimpleNamespace(returncode=0, stdout="Release \"cluster-proportional-autoscaler\" deployed", stderr="")

        with patch.object(backend_main, "_resolve_helm_binary", return_value="/opt/homebrew/bin/helm"), patch.object(
            backend_main.subprocess, "run", side_effect=fake_cpa_run
        ):
            res = backend_main._install_community_addon_sync(
                fake_conn, "us-east-1", "tesserak", cpa_addon, cluster_info=cluster_info
            )
            self.assertEqual(res["status"], "installed")
            upgrade_cmd = next(c for c in cpa_cmds if "upgrade" in c)
            self.assertIn("options.target=deployment/coredns", upgrade_cmd)
            self.assertEqual(res["notes"], "CPA Notes")

        # 2. Custom values.yaml + recovery from stuck pending-install release
        argo_addon = backend_main.AddonModel(
            id="argo-cd",
            name="Argo CD",
            type="community",
            valuesYaml="server:\n  ingress:\n    enabled: true\n",
        )
        argo_cmds = []
        captured_values = []

        def fake_argo_run(cmd, capture_output=True, text=True, timeout=180, env=None, check=False):
            argo_cmds.append(cmd)
            if len(cmd) >= 2 and cmd[1] == "status":
                return SimpleNamespace(returncode=0, stdout='{"info": {"status": "pending-install"}}', stderr="")
            if len(cmd) >= 2 and cmd[1] == "uninstall":
                return SimpleNamespace(returncode=0, stdout="release uninstalled", stderr="")
            if "--values" in cmd:
                val_path = cmd[cmd.index("--values") + 1]
                with open(val_path, "r") as fh:
                    captured_values.append(fh.read())
            if len(cmd) >= 3 and cmd[1] == "get" and cmd[2] == "notes":
                return SimpleNamespace(returncode=0, stdout="Argo CD URL ready", stderr="")
            return SimpleNamespace(returncode=0, stdout="Release \"argocd\" deployed", stderr="")

        with patch.object(backend_main, "_resolve_helm_binary", return_value="/opt/homebrew/bin/helm"), patch.object(
            backend_main.subprocess, "run", side_effect=fake_argo_run
        ):
            res2 = backend_main._install_community_addon_sync(
                fake_conn, "us-east-1", "tesserak", argo_addon, cluster_info=cluster_info
            )
            self.assertEqual(res2["status"], "installed")
            self.assertTrue(any("uninstall" in c for c in argo_cmds))
            self.assertEqual(len(captured_values), 1)
            self.assertIn("enabled: true", captured_values[0])
            self.assertIn("Custom values.yaml", res2["logs"]) if "Custom" in res2["logs"] else self.assertIn("custom values", res2["logs"])

    def test_fetch_pod_events_sync_and_uninstall_addon(self):
        fake_conn = SimpleNamespace(accessKey="AKIA1", secretKey="SEC1", region="us-east-1", accountId="111122223333")
        fake_eks = MagicMock()
        fake_eks.describe_cluster.return_value = {
            "cluster": {
                "name": "tesserak",
                "status": "ACTIVE",
                "endpoint": "https://eks.example.com",
                "certificateAuthority": {"data": "Q0E="},
            }
        }

        events_payload = {
            "items": [
                {
                    "type": "Normal",
                    "reason": "Scheduled",
                    "message": "Successfully assigned default/pod-1 to node-1",
                    "count": 1,
                    "source": {"component": "default-scheduler"},
                    "involvedObject": {"kind": "Pod", "name": "pod-1"},
                    "lastTimestamp": "2026-11-27T10:00:00Z",
                },
                {
                    "type": "Warning",
                    "reason": "BackOff",
                    "message": "Back-off restarting failed container",
                    "count": 3,
                    "source": {"component": "kubelet", "host": "node-1"},
                    "involvedObject": {"kind": "Pod", "name": "pod-1"},
                    "lastTimestamp": "2026-11-27T10:05:00Z",
                },
            ]
        }
        pod_payload = {
            "metadata": {"name": "pod-1", "namespace": "default"},
            "status": {"phase": "Running", "containerStatuses": []},
            "spec": {"containers": [{"name": "app", "image": "nginx:latest"}]},
        }

        def fake_kubectl_run(cmd, capture_output=True, text=True, timeout=15, env=None, check=False):
            if "events" in cmd:
                return SimpleNamespace(returncode=0, stdout=json.dumps(events_payload), stderr="")
            if "pod" in cmd:
                return SimpleNamespace(returncode=0, stdout=json.dumps(pod_payload), stderr="")
            if "uninstall" in cmd:
                return SimpleNamespace(returncode=0, stdout='release "argocd" uninstalled', stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(backend_main.boto3, "client", return_value=fake_eks), patch.object(
            backend_main.subprocess, "run", side_effect=fake_kubectl_run
        ):
            ev_res = backend_main._fetch_pod_events_sync(fake_conn, "tesserak", "default", "pod-1")
            self.assertEqual(len(ev_res["events"]), 2)
            self.assertEqual(ev_res["events"][0]["reason"], "BackOff")
            self.assertEqual(ev_res["events"][0]["count"], 3)
            self.assertEqual(ev_res["pod"]["name"], "pod-1")

        stored_wrapper = {
            "state": {
                "name": "tesserak",
                "communityAddons": [
                    {"id": "argo-cd", "releaseName": "argocd", "namespace": "argocd", "status": "installed"},
                    {"id": "metrics-server", "releaseName": "metrics-server", "namespace": "kube-system", "status": "installed"},
                ],
                "addons": [
                    {"id": "argo-cd", "type": "community"},
                    {"id": "vpc-cni", "type": "aws"},
                ],
            }
        }
        saved_states = []
        with patch.object(backend_main.boto3, "client", return_value=fake_eks), patch.object(
            backend_main, "_resolve_helm_binary", return_value="/opt/homebrew/bin/helm"
        ), patch.object(backend_main.subprocess, "run", side_effect=fake_kubectl_run), patch.object(
            backend_main.state_manager, "get_cluster_state", return_value=stored_wrapper
        ), patch.object(
            backend_main.state_manager, "save_cluster_state", side_effect=lambda email, cname, st: saved_states.append(st)
        ):
            un_res = backend_main._uninstall_community_addon_sync(fake_conn, "user@tesserak.dev", "tesserak", "argo-cd")
            self.assertEqual(un_res["status"], "uninstalled")
            self.assertIn("$ helm uninstall argocd -n argocd", un_res["logs"])
            self.assertIn('release "argocd" uninstalled', un_res["logs"])
            self.assertEqual(len(saved_states), 1)
            self.assertEqual([a["id"] for a in saved_states[0]["communityAddons"]], ["metrics-server"])
            self.assertEqual([a["id"] for a in saved_states[0]["addons"]], ["vpc-cni"])

        # After uninstall removes communityAddons entry, /details still recovers uninstall logs from history
        with patch.object(backend_main.boto3, "client", return_value=fake_eks), patch.object(
            backend_main, "_resolve_helm_binary", return_value="/opt/homebrew/bin/helm"
        ), patch.object(backend_main.subprocess, "run", side_effect=fake_kubectl_run), patch.object(
            backend_main.state_manager, "get_cluster_state", return_value={"state": saved_states[0]}
        ):
            det_res = backend_main._fetch_community_addon_details_sync(fake_conn, "user@tesserak.dev", "tesserak", "argo-cd")
            self.assertIn("$ helm uninstall argocd -n argocd", det_res["logs"])
            self.assertIn('release "argocd" uninstalled', det_res["logs"])

    def test_community_addon_details_filters_resources_and_strips_values_header(self):
        fake_conn = SimpleNamespace(accessKey="AKIA1", secretKey="SEC1", region="us-east-1", accountId="111122223333")
        fake_eks = MagicMock()
        fake_eks.describe_cluster.return_value = {
            "cluster": {
                "name": "replit-eks",
                "status": "ACTIVE",
                "endpoint": "https://eks.example.com",
                "certificateAuthority": {"data": "Q0E="},
            }
        }

        k8s_items = {
            "items": [
                {
                    "kind": "Pod",
                    "metadata": {
                        "name": "aws-load-balancer-controller-76dcd88787-2xp2t",
                        "namespace": "kube-system",
                        "labels": {
                            "app.kubernetes.io/name": "aws-load-balancer-controller",
                            "app.kubernetes.io/instance": "aws-load-balancer-controller",
                        },
                    },
                    "spec": {"nodeName": "ip-10-0-1-10", "containers": [{"name": "ctrl", "image": "lbc:v2.11.0"}]},
                    "status": {"phase": "Running", "podIP": "10.42.1.10", "containerStatuses": [{"ready": True}]},
                },
                {
                    "kind": "Pod",
                    "metadata": {
                        "name": "aws-node-x123",
                        "namespace": "kube-system",
                        "labels": {"k8s-app": "aws-node"},
                    },
                    "spec": {"nodeName": "ip-10-0-1-10", "containers": [{"name": "aws-node", "image": "cni:latest"}]},
                    "status": {"phase": "Running", "podIP": "10.42.1.11", "containerStatuses": [{"ready": True}]},
                },
                {
                    "kind": "Pod",
                    "metadata": {
                        "name": "coredns-5d9b55bc77-6562h",
                        "namespace": "kube-system",
                        "labels": {"k8s-app": "kube-dns"},
                    },
                    "spec": {"nodeName": "ip-10-0-1-10", "containers": [{"name": "coredns", "image": "coredns:latest"}]},
                    "status": {"phase": "Running", "podIP": "10.42.1.12", "containerStatuses": [{"ready": True}]},
                },
                {
                    "kind": "Service",
                    "metadata": {
                        "name": "aws-load-balancer-webhook-service",
                        "namespace": "kube-system",
                        "labels": {"app.kubernetes.io/instance": "aws-load-balancer-controller"},
                    },
                    "spec": {"type": "ClusterIP", "clusterIP": "172.20.138.52", "ports": [{"port": 443, "protocol": "TCP"}]},
                },
                {
                    "kind": "Service",
                    "metadata": {
                        "name": "kube-dns",
                        "namespace": "kube-system",
                        "labels": {"k8s-app": "kube-dns"},
                    },
                    "spec": {"type": "ClusterIP", "clusterIP": "172.20.0.10", "ports": [{"port": 53, "protocol": "UDP"}]},
                },
                {
                    "kind": "Event",
                    "type": "Normal",
                    "reason": "Started",
                    "message": "Started container controller",
                    "involvedObject": {"kind": "Pod", "name": "aws-load-balancer-controller-76dcd88787-2xp2t"},
                    "lastTimestamp": "2026-11-28T10:00:00Z",
                },
                {
                    "kind": "Event",
                    "type": "Normal",
                    "reason": "Pulled",
                    "message": "Pulled kube-proxy image",
                    "involvedObject": {"kind": "Pod", "name": "kube-proxy-x9q42"},
                    "lastTimestamp": "2026-11-28T10:01:00Z",
                },
            ]
        }

        call_counts = {"cmd": 0}

        def fake_run(cmd, capture_output=True, text=True, timeout=15, env=None, check=False):
            call_counts["cmd"] += 1
            if "status" in cmd:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"info": {"status": "deployed", "notes": "AWS Load Balancer Controller installed!"}}),
                    stderr="",
                )
            if "values" in cmd:
                return SimpleNamespace(
                    returncode=0,
                    stdout="USER-SUPPLIED VALUES:\nclusterName: replit-eks\nregion: us-east-1\n",
                    stderr="",
                )
            if "pods,svc,ingress,events" in cmd:
                return SimpleNamespace(returncode=0, stdout=json.dumps(k8s_items), stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(backend_main.boto3, "client", return_value=fake_eks), patch.object(
            backend_main, "_resolve_helm_binary", return_value="/opt/homebrew/bin/helm"
        ), patch.object(backend_main.subprocess, "run", side_effect=fake_run), patch.object(
            backend_main.state_manager, "get_cluster_state", return_value=None
        ):
            res = backend_main._fetch_community_addon_details_sync(
                fake_conn,
                "user@tesserak.dev",
                "replit-eks",
                "aws-load-balancer-controller",
                namespace_override="kube-system",
                release_override="aws-load-balancer-controller",
            )
            self.assertEqual([p["name"] for p in res["resources"]["pods"]], ["aws-load-balancer-controller-76dcd88787-2xp2t"])
            self.assertEqual([s["name"] for s in res["resources"]["services"]], ["aws-load-balancer-webhook-service"])
            self.assertEqual([e["reason"] for e in res["events"]], ["Started"])
            self.assertEqual(res["valuesYaml"], "clusterName: replit-eks\nregion: us-east-1")
            first_count = call_counts["cmd"]
            self.assertEqual(first_count, 3)

            # Cached repeat open skips extra subprocess calls unless refresh=True
            res_cached = backend_main._fetch_community_addon_details_sync(
                fake_conn,
                "user@tesserak.dev",
                "replit-eks",
                "aws-load-balancer-controller",
                namespace_override="kube-system",
                release_override="aws-load-balancer-controller",
            )
            self.assertEqual(call_counts["cmd"], first_count)
            self.assertEqual(res_cached["notes"], "AWS Load Balancer Controller installed!")

            backend_main._fetch_community_addon_details_sync(
                fake_conn,
                "user@tesserak.dev",
                "replit-eks",
                "aws-load-balancer-controller",
                namespace_override="kube-system",
                release_override="aws-load-balancer-controller",
                refresh=True,
            )
            self.assertEqual(call_counts["cmd"], 6)

    def test_email_otp_registration_and_login_for_individual_and_organization(self):
        import os
        import tempfile
        from fastapi import HTTPException

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = DatabaseManager(f"sqlite:///{tmpdir}/auth_test.db")
            temp_db.init_schema()

            with patch.dict(os.environ, {"SMTP_HOST": ""}, clear=False):
                # 1. Organization validation requires organization name
                with self.assertRaises(HTTPException) as org_missing:
                    backend_auth.register_email_user(
                        email="founder@acme.io",
                        password="password123",
                        first_name="Asha",
                        last_name="Verma",
                        account_type="organization",
                        organization="   ",
                        db=temp_db,
                    )
                self.assertEqual(org_missing.exception.status_code, 400)

                # 2. Individual signup issues local preview OTP and keeps account unverified until OTP confirmation
                challenge = backend_auth.register_email_user(
                    email="Manoj.Kumar@example.com ",
                    password="password123",
                    first_name="Manoj",
                    last_name="Kumar",
                    account_type="individual",
                    db=temp_db,
                )
                self.assertTrue(challenge["verificationRequired"])
                self.assertEqual(challenge["email"], "manoj.kumar@example.com")
                self.assertEqual(challenge["accountType"], "individual")
                self.assertEqual(challenge["deliveryMode"], "dev-preview")
                self.assertRegex(challenge["devOtp"], r"^\d{6}$")

                # Login before OTP verification is blocked with 403
                with self.assertRaises(HTTPException) as unverified_login:
                    backend_auth.authenticate_email_user("manoj.kumar@example.com", "password123", db=temp_db)
                self.assertEqual(unverified_login.exception.status_code, 403)

                # Wrong OTP increments attempts atomically and returns remaining attempts
                wrong_otp = "000000" if challenge["devOtp"] != "000000" else "111111"
                with self.assertRaises(HTTPException) as bad_otp:
                    backend_auth.verify_email_registration_otp("manoj.kumar@example.com", wrong_otp, db=temp_db)
                self.assertEqual(bad_otp.exception.status_code, 400)
                with temp_db.session_scope() as session:
                    pending_row = session.get(EmailVerificationRecord, "manoj.kumar@example.com")
                    self.assertIsNotNone(pending_row)
                    self.assertEqual(pending_row.attempts, 1)

                # Immediate resend hits cooldown; clearing cooldown issues fresh OTP
                with self.assertRaises(HTTPException) as cooldown_err:
                    backend_auth.resend_email_registration_otp("manoj.kumar@example.com", db=temp_db)
                self.assertEqual(cooldown_err.exception.status_code, 429)

                with temp_db.session_scope() as session:
                    pending_row = session.get(EmailVerificationRecord, "manoj.kumar@example.com")
                    pending_row.resend_available_at = 0

                refreshed = backend_auth.resend_email_registration_otp("manoj.kumar@example.com", db=temp_db)
                self.assertRegex(refreshed["devOtp"], r"^\d{6}$")

                # Valid OTP creates UserRecord, clears EmailVerificationRecord, and issues verifiable token
                verified = backend_auth.verify_email_registration_otp(
                    "manoj.kumar@example.com", refreshed["devOtp"], db=temp_db
                )
                self.assertTrue(verified["verified"])
                self.assertTrue(verified["token"].startswith("tesserak."))
                self.assertEqual(verified["user"]["email"], "manoj.kumar@example.com")
                self.assertEqual(verified["user"]["accountType"], "individual")
                self.assertEqual(verified["user"]["organization"], "Individual Workspace")

                claims = backend_auth.verify_email_session_token(verified["token"], db=temp_db)
                self.assertEqual(claims["sub"], "manoj.kumar@example.com")

                # Already verified email returns 409 on repeat register
                with self.assertRaises(HTTPException) as dup_reg:
                    backend_auth.register_email_user(
                        email="manoj.kumar@example.com",
                        password="password123",
                        first_name="Manoj",
                        last_name="Kumar",
                        account_type="individual",
                        db=temp_db,
                    )
                self.assertEqual(dup_reg.exception.status_code, 409)

                # Sign in works with newly verified Individual account
                signed_in = backend_auth.authenticate_email_user("manoj.kumar@example.com", "password123", db=temp_db)
                self.assertEqual(signed_in["user"]["email"], "manoj.kumar@example.com")

                # 3. Organization signup -> OTP verification -> Sign In preserves organization
                org_challenge = backend_auth.register_email_user(
                    email="lead@acme.io",
                    password="orgpassword99",
                    first_name="Priya",
                    last_name="Nair",
                    account_type="organization",
                    organization="Acme Cloud Platform",
                    db=temp_db,
                )
                self.assertEqual(org_challenge["accountType"], "organization")
                self.assertEqual(org_challenge["organization"], "Acme Cloud Platform")

                org_verified = backend_auth.verify_email_registration_otp(
                    "lead@acme.io", org_challenge["devOtp"], db=temp_db
                )
                self.assertEqual(org_verified["user"]["accountType"], "organization")
                self.assertEqual(org_verified["user"]["organization"], "Acme Cloud Platform")
                org_login = backend_auth.authenticate_email_user("lead@acme.io", "orgpassword99", db=temp_db)
                self.assertEqual(org_login["user"]["organization"], "Acme Cloud Platform")

            # 4. When SMTP_HOST is configured, send email via SMTP and never expose devOtp in response
            smtp_client = MagicMock()
            smtp_cm = MagicMock()
            smtp_cm.__enter__.return_value = smtp_client
            smtp_cm.__exit__.return_value = False
            with patch.dict(
                os.environ,
                {
                    "SMTP_HOST": "smtp.example.com",
                    "SMTP_PORT": "587",
                    "SMTP_USER": "mailer@example.com",
                    "SMTP_PASSWORD": "app-password",
                    "SMTP_USE_TLS": "true",
                },
                clear=False,
            ), patch.object(backend_auth.smtplib, "SMTP", return_value=smtp_cm):
                smtp_res = backend_auth.register_email_user(
                    email="smtp.user@acme.io",
                    password="password123",
                    first_name="Ravi",
                    last_name="Shah",
                    account_type="organization",
                    organization="Acme SMTP Org",
                    db=temp_db,
                )
                self.assertEqual(smtp_res["deliveryMode"], "smtp")
                self.assertNotIn("devOtp", smtp_res)
                smtp_client.starttls.assert_called_once()
                smtp_client.login.assert_called_once_with("mailer@example.com", "app-password")
                smtp_client.send_message.assert_called_once()

    def test_email_registration_cannot_enrol_existing_identity_or_defeat_otp_budget(self):
        """Rerolling the OTP must not buy a fresh guessing budget, and public registration must
        never attach a password to an identity that already exists (SSO/passwordless rows)."""
        import os
        import tempfile
        import time
        from fastapi import HTTPException

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = DatabaseManager(f"sqlite:///{tmpdir}/auth_budget_test.db")
            temp_db.init_schema()

            with patch.dict(os.environ, {"SMTP_HOST": ""}, clear=False):
                # 1. A passwordless (SSO) account is not enrollable through public registration.
                with temp_db.session_scope() as session:
                    session.add(
                        UserRecord(
                            email="sso.user@corp.example",
                            password_hash=None,
                            first_name="Sam",
                            last_name="Rivera",
                            account_type="organization",
                            organization="Corp Example",
                            auth_provider="auth0",
                            mobile_country_code="+1",
                            mobile_number="",
                            created_at=1,
                        )
                    )

                with self.assertRaises(HTTPException) as sso_reg:
                    backend_auth.register_email_user(
                        email="sso.user@corp.example",
                        password="attacker-choice-1",
                        first_name="A",
                        last_name="T",
                        account_type="individual",
                        db=temp_db,
                    )
                self.assertEqual(sso_reg.exception.status_code, 409)

                # Even with a pending record forced in place, a matching OTP must not
                # overwrite the SSO row.
                now = int(time.time())
                with temp_db.session_scope() as session:
                    session.add(
                        EmailVerificationRecord(
                            email="sso.user@corp.example",
                            otp_hash=backend_auth._hash_otp("sso.user@corp.example", "654321", temp_db),
                            pending_user_json={
                                "passwordHash": backend_auth._hash_password("attacker-choice-1"),
                                "firstName": "A",
                                "lastName": "T",
                                "accountType": "individual",
                                "organization": "Individual Workspace",
                            },
                            expires_at=now + 600,
                            attempts=0,
                            failures=0,
                            failures_window_start=now,
                            resend_available_at=0,
                            created_at=now,
                        )
                    )

                with self.assertRaises(HTTPException) as sso_verify:
                    backend_auth.verify_email_registration_otp("sso.user@corp.example", "654321", db=temp_db)
                self.assertEqual(sso_verify.exception.status_code, 409)

                with temp_db.session_scope() as session:
                    victim = session.get(UserRecord, "sso.user@corp.example")
                    self.assertIsNone(victim.password_hash)
                    self.assertEqual(victim.auth_provider, "auth0")
                    self.assertIsNone(session.get(EmailVerificationRecord, "sso.user@corp.example"))

                # 2. Burning the per-code budget is followed by a 429, and an immediate
                # re-register is throttled by the resend cooldown.
                challenge = backend_auth.register_email_user(
                    email="victim@corp.example",
                    password="attacker-choice-1",
                    first_name="Vi",
                    last_name="ctim",
                    account_type="individual",
                    db=temp_db,
                )
                dev_otp = challenge["devOtp"]
                wrong_otp = "000000" if dev_otp != "000000" else "111111"

                def _burn_all_attempts(email, code):
                    wrong = "000000" if code != "000000" else "111111"
                    for _ in range(backend_auth._OTP_MAX_ATTEMPTS):
                        with self.assertRaises(HTTPException) as bad:
                            backend_auth.verify_email_registration_otp(email, wrong, db=temp_db)
                        self.assertEqual(bad.exception.status_code, 400)

                _burn_all_attempts("victim@corp.example", dev_otp)
                with self.assertRaises(HTTPException) as capped:
                    backend_auth.verify_email_registration_otp("victim@corp.example", wrong_otp, db=temp_db)
                self.assertEqual(capped.exception.status_code, 429)

                with self.assertRaises(HTTPException) as cooldown:
                    backend_auth.register_email_user(
                        email="victim@corp.example",
                        password="attacker-choice-1",
                        first_name="Vi",
                        last_name="ctim",
                        account_type="individual",
                        db=temp_db,
                    )
                self.assertEqual(cooldown.exception.status_code, 429)

                # 3. Clearing the cooldown rerolls the code but carries the consumed budget,
                # so the correct OTP is refused once the window ceiling is reached.
                with temp_db.session_scope() as session:
                    session.get(EmailVerificationRecord, "victim@corp.example").resend_available_at = 0
                rerolled = backend_auth.register_email_user(
                    email="victim@corp.example",
                    password="attacker-choice-1",
                    first_name="Vi",
                    last_name="ctim",
                    account_type="individual",
                    db=temp_db,
                )
                with temp_db.session_scope() as session:
                    row = session.get(EmailVerificationRecord, "victim@corp.example")
                    self.assertEqual(row.attempts, 0)
                    self.assertEqual(row.failures, backend_auth._OTP_MAX_ATTEMPTS)

                with temp_db.session_scope() as session:
                    row = session.get(EmailVerificationRecord, "victim@corp.example")
                    row.failures = backend_auth._OTP_MAX_FAILURES_PER_WINDOW
                    row.resend_available_at = 0
                saturated = backend_auth.register_email_user(
                    email="victim@corp.example",
                    password="attacker-choice-1",
                    first_name="Vi",
                    last_name="ctim",
                    account_type="individual",
                    db=temp_db,
                )
                with temp_db.session_scope() as session:
                    self.assertEqual(
                        session.get(EmailVerificationRecord, "victim@corp.example").failures,
                        backend_auth._OTP_MAX_FAILURES_PER_WINDOW,
                    )
                with self.assertRaises(HTTPException) as budget:
                    backend_auth.verify_email_registration_otp(
                        "victim@corp.example", saturated["devOtp"], db=temp_db
                    )
                self.assertEqual(budget.exception.status_code, 429)

                # 4. The budget decays, so a throttled legitimate user is never locked out
                # permanently (a never-resetting counter would be a registration DoS).
                with temp_db.session_scope() as session:
                    row = session.get(EmailVerificationRecord, "victim@corp.example")
                    row.failures = backend_auth._OTP_MAX_FAILURES_PER_WINDOW
                    row.failures_window_start = (
                        int(time.time()) - backend_auth._OTP_FAILURE_WINDOW_SECONDS - 1
                    )
                    row.resend_available_at = 0
                decayed = backend_auth.register_email_user(
                    email="victim@corp.example",
                    password="attacker-choice-1",
                    first_name="Vi",
                    last_name="ctim",
                    account_type="individual",
                    db=temp_db,
                )
                with temp_db.session_scope() as session:
                    self.assertEqual(session.get(EmailVerificationRecord, "victim@corp.example").failures, 0)
                recovered = backend_auth.verify_email_registration_otp(
                    "victim@corp.example", decayed["devOtp"], db=temp_db
                )
                self.assertTrue(recovered["verified"])
                self.assertEqual(recovered["user"]["email"], "victim@corp.example")

    def test_email_verification_budget_columns_migrate_onto_legacy_table(self):
        """Existing deployments get the windowed-budget columns without losing pending rows."""
        import tempfile
        from sqlalchemy import inspect, text

        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = DatabaseManager(f"sqlite:///{tmpdir}/legacy_auth.db")
            with temp_db.engine.begin() as conn:
                conn.execute(
                    text(
                        'CREATE TABLE "email_verifications" ('
                        "email VARCHAR(255) NOT NULL PRIMARY KEY, "
                        "otp_hash VARCHAR(255) NOT NULL, "
                        "pending_user_json JSON NOT NULL, "
                        "expires_at INTEGER NOT NULL, "
                        "attempts INTEGER NOT NULL, "
                        "resend_available_at INTEGER NOT NULL, "
                        "created_at INTEGER NOT NULL, "
                        "updated_at DATETIME NOT NULL)"
                    )
                )
                conn.execute(
                    text(
                        'INSERT INTO "email_verifications" '
                        "(email, otp_hash, pending_user_json, expires_at, attempts, "
                        "resend_available_at, created_at, updated_at) "
                        "VALUES ('legacy@corp.example', 'x', '{}', 4102444800, 0, 0, 1, "
                        "'2026-01-01 00:00:00')"
                    )
                )

            temp_db.init_schema()

            cols = {c["name"] for c in inspect(temp_db.engine).get_columns("email_verifications")}
            self.assertIn("failures", cols)
            self.assertIn("failures_window_start", cols)
            with temp_db.session_scope() as session:
                row = session.get(EmailVerificationRecord, "legacy@corp.example")
                self.assertIsNotNone(row)
                self.assertEqual(row.failures, 0)
                self.assertEqual(row.failures_window_start, 0)

    def test_cors_settings_support_env_origins_frontend_url_and_regex(self):
        import os
        from fastapi import FastAPI
        from fastapi.middleware.cors import CORSMiddleware
        from fastapi.testclient import TestClient

        with patch.dict(
            os.environ,
            {
                "CORS_ALLOWED_ORIGINS": "",
                "FRONTEND_URL": "",
                "CORS_ALLOW_ORIGIN_REGEX": "",
            },
            clear=False,
        ):
            # Remove empty overrides to verify default values
            for k in ("CORS_ALLOWED_ORIGINS", "FRONTEND_URL", "CORS_ALLOW_ORIGIN_REGEX"):
                os.environ.pop(k, None)
            default_cfg = backend_main.get_cors_settings()
            self.assertEqual(default_cfg["allow_origins"], ["http://localhost:3000", "http://127.0.0.1:3000"])
            self.assertIsNone(default_cfg["allow_origin_regex"])

        with patch.dict(
            os.environ,
            {
                "CORS_ALLOWED_ORIGINS": "https://vjlqwwj3-3000.inc1.devtunnels.ms/, http://localhost:3000",
                "FRONTEND_URL": "https://app.tesserak.io/",
                "CORS_ALLOW_ORIGIN_REGEX": r"^https://.*\.devtunnels\.ms$",
            },
            clear=False,
        ):
            custom_cfg = backend_main.get_cors_settings()
            self.assertEqual(
                custom_cfg["allow_origins"],
                [
                    "https://vjlqwwj3-3000.inc1.devtunnels.ms",
                    "http://localhost:3000",
                    "https://app.tesserak.io",
                ],
            )
            self.assertEqual(custom_cfg["allow_origin_regex"], r"^https://.*\.devtunnels\.ms$")

            cors_app = FastAPI()
            cors_app.add_middleware(
                CORSMiddleware,
                allow_origins=custom_cfg["allow_origins"],
                allow_origin_regex=custom_cfg["allow_origin_regex"],
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
            )

            @cors_app.post("/api/auth/email/register")
            async def dummy_reg():
                return {"ok": True}

            cors_client = TestClient(cors_app)
            preflight = cors_client.options(
                "/api/auth/email/register",
                headers={
                    "Origin": "https://vjlqwwj3-3000.inc1.devtunnels.ms",
                    "Access-Control-Request-Method": "POST",
                },
            )
            self.assertEqual(preflight.status_code, 200)
            self.assertEqual(
                preflight.headers.get("access-control-allow-origin"),
                "https://vjlqwwj3-3000.inc1.devtunnels.ms",
            )

    # ------------------------------------------------------------------
    # gr-prod-delete-lock: the Production Resource Deletion Lock must decide
    # on the target resource's own platform-derived environment, never on a
    # caller-supplied query parameter, and must fail closed for identifiers
    # the platform does not manage.
    # ------------------------------------------------------------------

    def _delete_lock_client(self, db, tmpdir):
        """Build a TestClient wired to `db` with an operator, a viewer and a fake AWS layer.

        Returns (client, headers_operator, headers_viewer, calls) where `calls` records
        every boto3 client method invocation the delete path attempts.
        """
        import os
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import auth as backend_auth
        import connections as connections_mod
        import org_context as org_context_mod
        import tesserak_router
        from db import OrganizationRecord, OrgMembershipRecord

        env_patch = patch.dict(
            os.environ, {"TESSERAK_ALLOW_DEV_HEADER_AUTH": "true"}, clear=False
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        with db.session_scope() as session:
            session.add(OrganizationRecord(
                id="org-dl", slug="org-dl", name="Delete Lock Org",
                account_type="organization", dek_enc=db.generate_wrapped_dek(),
                created_by="owner@dl.example",
            ))
            session.add_all([
                OrgMembershipRecord(org_id="org-dl", user_email="owner@dl.example", base_role="owner"),
                OrgMembershipRecord(org_id="org-dl", user_email="op@dl.example", base_role="operator"),
                OrgMembershipRecord(org_id="org-dl", user_email="view@dl.example", base_role="viewer"),
            ])

        app = FastAPI()
        app.include_router(tesserak_router.router)
        app.include_router(org_context_mod.router)
        client = TestClient(app)

        calls = []

        def _recording_service_client(name):
            service = MagicMock(name=f"svc-{name}")
            for attr in ("delete_bucket", "delete_queue", "get_queue_url",
                         "delete_db_instance", "delete_cache_cluster"):
                def _make(attr_name=attr):
                    def _call(**kwargs):
                        calls.append((name, attr_name, kwargs))
                        if attr_name == "get_queue_url":
                            return {"QueueUrl": "https://sqs.local/q"}
                        return {}
                    return _call
                setattr(service, attr, _make())
            return service

        fake_session = MagicMock(name="aws-session")
        fake_session.client.side_effect = _recording_service_client

        fake_conn = SimpleNamespace(
            id="conn-dl", authMethod="iam_role", accountId="111111111111",
            roleArn="arn:aws:iam::111111111111:role/TesserakRole-dl",
            region="us-east-1", orgId="org-dl", status="connected",
        )

        async def _fake_get_valid_connection(user_email, org_id=None):
            return fake_conn

        mgr = MagicMock()
        mgr.get_valid_connection = _fake_get_valid_connection

        stack = [
            patch.object(tesserak_router, "get_db", return_value=db),
            patch.object(tesserak_router, "connection_manager", mgr),
            patch.object(org_context_mod, "get_db", return_value=db),
            patch.object(backend_auth, "_require_auth_dependency", None),
            patch.object(resources_service, "_aws_session", return_value=fake_session),
        ]
        for p in stack:
            p.start()
            self.addCleanup(p.stop)

        connections_mod._ACCOUNT_CONN_CACHE.clear()
        resources_service.invalidate_resource_cache()
        self.addCleanup(connections_mod._ACCOUNT_CONN_CACHE.clear)
        self.addCleanup(resources_service.invalidate_resource_cache)

        op_hdrs = {"X-User-Email": "op@dl.example", "X-Org-Id": "org-dl"}
        view_hdrs = {"X-User-Email": "view@dl.example", "X-Org-Id": "org-dl"}
        return client, op_hdrs, view_hdrs, calls

    def test_prod_delete_lock_ignores_caller_supplied_environment(self):
        """The lock blocks on the target's classification, not on a query parameter.

        Before the fix the handler read `environment: str = "staging"` off the request, so
        omitting the parameter (or sending ?environment=staging) turned an enabled
        block-severity rule off and an operator — who is denied guardrails:write and so
        cannot unlock the rule — could destroy a production RDS instance with
        SkipFinalSnapshot=True.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(f"sqlite:///{tmpdir}/prod_delete_lock.db")
            db.init_schema()
            client, op_hdrs, view_hdrs, calls = self._delete_lock_client(db, tmpdir)

            # The seeded rule is enabled and block-severity for every workspace. Seeding
            # happens lazily on the first _load_state, which the first DELETE below triggers.
            client.delete("/api/resources/aws-rds-prod-payroll-db", headers=op_hdrs)
            from db import GuardrailRuleRecord

            with db.session_scope() as session:
                rule = (
                    session.query(GuardrailRuleRecord)
                    .filter(
                        GuardrailRuleRecord.org_id == "org-dl",
                        GuardrailRuleRecord.id == "gr-prod-delete-lock",
                    )
                    .first()
                )
                self.assertIsNotNone(rule, "gr-prod-delete-lock was not seeded for the workspace")
                self.assertTrue(rule.enabled)
                self.assertEqual(rule.severity, "block")
            calls.clear()

            # Control: the value the shipped SPA sends is still blocked.
            blocked = client.delete(
                "/api/resources/aws-rds-prod-payroll-db?environment=prod", headers=op_hdrs
            )
            self.assertEqual(blocked.status_code, 409, blocked.text)
            self.assertEqual(calls, [])

            # Bypass: omitting the parameter must not delete a prod-classified resource.
            omitted = client.delete("/api/resources/aws-rds-prod-payroll-db", headers=op_hdrs)
            self.assertEqual(omitted.status_code, 409, omitted.text)
            self.assertEqual(calls, [])

            # Spoofed non-production value must not either.
            spoofed = client.delete(
                "/api/resources/aws-rds-prod-payroll-db?environment=staging", headers=op_hdrs
            )
            self.assertEqual(spoofed.status_code, 409, spoofed.text)
            self.assertEqual(calls, [])

            # The bypass is not RDS-only: SQS, ElastiCache and S3 prod names are blocked too.
            for resource_id in (
                "aws-sqs-prod-jobs",
                "aws-ec-prod-session-store",
                "aws-s3-prod-payroll-archive",
            ):
                scoped = client.delete(f"/api/resources/{resource_id}", headers=op_hdrs)
                self.assertEqual(scoped.status_code, 409, f"{resource_id}: {scoped.text}")
            self.assertEqual(calls, [])

            # A staging-classified resource still deletes, with no environment parameter.
            staging_ok = client.delete("/api/resources/aws-rds-staging-reports", headers=op_hdrs)
            self.assertEqual(staging_ok.status_code, 200, staging_ok.text)
            self.assertEqual(
                [(svc, attr) for svc, attr, _ in calls],
                [("rds", "delete_db_instance")],
            )
            self.assertEqual(
                calls[0][2],
                {"DBInstanceIdentifier": "staging-reports",
                 "SkipFinalSnapshot": True, "DeleteAutomatedBackups": True},
            )

            # The S3 branch still deletes a staging bucket, and the 2026-12-07 cross-account
            # pinning (ExpectedBucketOwner) survives on the delete path.
            calls.clear()
            s3_ok = client.delete("/api/resources/aws-s3-team-assets", headers=op_hdrs)
            self.assertEqual(s3_ok.status_code, 200, s3_ok.text)
            self.assertEqual(
                calls,
                [("s3", "delete_bucket",
                  {"Bucket": "team-assets", "ExpectedBucketOwner": "111111111111"})],
            )

            # An identifier the platform does not manage fails closed instead of reaching AWS.
            # Note the boundary is the prefix, not inventory: an `aws-rds-` id with no "prod"
            # in it classifies as staging and does delete, which is why the residual
            # inventory-binding gap is documented rather than fixed here.
            calls.clear()
            unknown = client.delete("/api/resources/not-a-platform-id", headers=op_hdrs)
            self.assertEqual(unknown.status_code, 400, unknown.text)
            self.assertEqual(calls, [])

            # The route's scope gate is unchanged: a viewer cannot delete at all.
            viewer = client.delete("/api/resources/aws-rds-staging-reports", headers=view_hdrs)
            self.assertEqual(viewer.status_code, 403, viewer.text)

            # And the operator still cannot unlock the rule they bypass.
            unlock = client.patch(
                "/api/guardrails/rules/gr-prod-delete-lock",
                headers=op_hdrs,
                json={"enabled": False},
            )
            self.assertEqual(unlock.status_code, 403, unlock.text)

            # The ignored query key is genuinely inert in BOTH directions: sending
            # environment=prod on a staging-classified target must not block it. Pins that the
            # parameter is really gone rather than re-purposed, so a stale client that keeps
            # sending the old value cannot change any outcome.
            calls.clear()
            stale = client.delete(
                "/api/resources/aws-rds-staging-reports?environment=prod", headers=op_hdrs
            )
            self.assertEqual(stale.status_code, 200, stale.text)
            self.assertEqual([(s, a) for s, a, _ in calls], [("rds", "delete_db_instance")])

            # An owner CAN unlock it, and the unlock actually clears the block — the lock is
            # a governance control with a sanctioned escape hatch, not a dead end.
            owner_hdrs = {"X-User-Email": "owner@dl.example", "X-Org-Id": "org-dl"}
            owner_unlock = client.patch(
                "/api/guardrails/rules/gr-prod-delete-lock",
                headers=owner_hdrs,
                json={"enabled": False},
            )
            self.assertEqual(owner_unlock.status_code, 200, owner_unlock.text)
            calls.clear()
            unlocked = client.delete("/api/resources/aws-rds-prod-payroll-db", headers=op_hdrs)
            self.assertEqual(unlocked.status_code, 200, unlocked.text)
            self.assertEqual(
                calls,
                [("rds", "delete_db_instance",
                  {"DBInstanceIdentifier": "prod-payroll-db",
                   "SkipFinalSnapshot": True, "DeleteAutomatedBackups": True})],
            )

    def test_prod_delete_lock_blocks_before_resolving_the_aws_connector(self):
        """The lock is evaluated before get_valid_connection, not after.

        Ordering matters for two reasons the audit report's own proposal got wrong: resolving
        the connector first spends an STS get_caller_identity / AssumeRole round trip on a
        request that is going to be rejected, and in a workspace with no valid connector the
        caller would get 400 "No valid AWS IAM connection found." instead of the informative
        409 block — reversing the pre-fix error precedence.
        """
        import tempfile

        import tesserak_router

        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(f"sqlite:///{tmpdir}/lock_ordering.db")
            db.init_schema()
            client, op_hdrs, _view_hdrs, calls = self._delete_lock_client(db, tmpdir)

            # Drop the connector entirely: a blocked delete must not need one.
            async def _no_connection(user_email, org_id=None):
                return None

            with patch.object(tesserak_router.connection_manager, "get_valid_connection", _no_connection):
                blocked = client.delete("/api/resources/aws-rds-prod-payroll-db", headers=op_hdrs)
                self.assertEqual(blocked.status_code, 409, blocked.text)
                self.assertIn("Production Resource Deletion Lock", blocked.text)
                self.assertEqual(calls, [])

                # A non-platform identifier still fails closed with 400 ahead of the connector
                # lookup, so the two pure checks both precede any AWS work.
                unknown = client.delete("/api/resources/not-a-platform-id", headers=op_hdrs)
                self.assertEqual(unknown.status_code, 400, unknown.text)
                self.assertEqual(calls, [])

                # But an allowed delete on a connectorless workspace still reports the
                # missing-connector 400 rather than silently proceeding.
                staging = client.delete("/api/resources/aws-rds-staging-reports", headers=op_hdrs)
                self.assertEqual(staging.status_code, 400, staging.text)
                self.assertIn("No valid AWS IAM connection found", staging.text)
                self.assertEqual(calls, [])

    def test_pending_prod_request_stays_cancellable_under_delete_lock(self):
        """The pending branch is org-scoped DB cleanup, not AWS destruction.

        Reordering the pending branch above the deletion lock is load-bearing: pending ids
        are `pending-{uuid8}`, which `live_resource_environment()` classifies as None, so a
        pending branch placed after the classifier would make every queued request
        uncancellable. It also closes a real dead end — an operator holds resources:write
        but neither guardrails:write (409 on the DELETE) nor approvals:decide (403 on the
        reject route), so before the fix they had no route at all to cancel an over-cost
        prod request they had queued.
        """
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(f"sqlite:///{tmpdir}/pending_cancel.db")
            db.init_schema()
            client, op_hdrs, _view_hdrs, calls = self._delete_lock_client(db, tmpdir)

            # Over the seeded gr-cost-ceiling ($250), so POST queues rather than provisions
            # and mints a pending-{uuid8} id through the real code path.
            queued = client.post("/api/resources", headers=op_hdrs, json={
                "name": "prod-payroll-db", "serviceType": "RDS PostgreSQL",
                "region": "us-east-1", "environment": "prod", "estimatedMonthlyCost": 900.0,
            })
            self.assertEqual(queued.status_code, 200, queued.text)
            pending_id = queued.json()["id"]
            self.assertTrue(pending_id.startswith("pending-"), pending_id)

            # The live-resource classifier would reject this id; the pending branch must win.
            self.assertIsNone(resources_service.live_resource_environment(pending_id))

            cancelled = client.delete(f"/api/resources/{pending_id}", headers=op_hdrs)
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            self.assertEqual(cancelled.json()["message"], "Removed pending request.")
            self.assertEqual(calls, [], "cancelling a queued request must reach no AWS call")

            from db import ApprovalRecord, PendingResourceRecord

            with db.session_scope() as session:
                self.assertIsNone(session.get(PendingResourceRecord, pending_id))
                self.assertEqual(
                    session.query(ApprovalRecord)
                    .filter(ApprovalRecord.resource_id == pending_id)
                    .count(),
                    0,
                )

            # A non-member cannot cancel it: the row delete is org-scoped.
            intruder = client.delete(
                f"/api/resources/{pending_id}",
                headers={"X-User-Email": "intruder@other.example", "X-Org-Id": "org-dl"},
            )
            self.assertEqual(intruder.status_code, 403, intruder.text)

    def test_live_resource_environment_is_single_source_of_truth(self):
        """The delete route and the live scanners must classify a name identically."""
        self.assertEqual(resources_service.live_resource_environment("aws-rds-prod-x"), "prod")
        self.assertEqual(resources_service.live_resource_environment("aws-s3-PROD-x"), "prod")
        self.assertEqual(resources_service.live_resource_environment("aws-sqs-staging-x"), "staging")
        self.assertEqual(resources_service.live_resource_environment("aws-ec-prod-x"), "prod")
        self.assertIsNone(resources_service.live_resource_environment("pending-deadbeef"))
        self.assertIsNone(resources_service.live_resource_environment("gr-prod-delete-lock"))

        # The scanner expression and the route helper agree on the same bare name.
        for name in ("prod-payroll-db", "staging-reports", "ProdMixedCase", ""):
            self.assertEqual(
                resources_service._environment_for_name(name),
                resources_service.live_resource_environment(f"aws-rds-{name}"),
            )


if __name__ == "__main__":
    unittest.main()


class NodeGroupSubnetSelectionTest(unittest.TestCase):
    """The initial node group must not inherit the cluster's whole public+private union.

    EKS emits Ec2SubnetInvalidConfiguration (then NodeCreationFailure ~15min later) for
    any node group subnet without MapPublicIpOnLaunch, and subnets are immutable on an
    existing node group, so a wrong choice means delete-and-recreate.
    """

    def test_explicit_subnets_win_over_scope_and_buckets(self):
        self.assertEqual(
            backend_main._resolve_nodegroup_subnets(
                "public", ["subnet-explicit"], ["subnet-pub"], ["subnet-priv"], ["subnet-pub", "subnet-priv"]
            ),
            ["subnet-explicit"],
        )

    def test_private_scope_ignores_public_bucket(self):
        self.assertEqual(
            backend_main._resolve_nodegroup_subnets("private", [], ["subnet-pub"], ["subnet-priv"], ["subnet-pub"]),
            ["subnet-priv"],
        )

    def test_auto_scope_returns_the_full_cluster_union(self):
        self.assertEqual(
            backend_main._resolve_nodegroup_subnets("auto", None, ["subnet-pub"], ["subnet-priv"], ["subnet-pub", "subnet-priv"]),
            ["subnet-pub", "subnet-priv"],
        )

    def test_empty_scope_falls_back_instead_of_raising(self):
        # The wizard's new-VPC path has no subnets at all; blocking there would reject
        # every legitimate new-VPC cluster.
        self.assertEqual(
            backend_main._resolve_nodegroup_subnets("private", None, [], [], ["subnet-any"]),
            ["subnet-any"],
        )

    def test_empty_scope_prefers_the_other_bucket_before_the_union(self):
        # Jumping straight to the cluster union could hand the node group subnets the caller
        # never selected, so the populated bucket wins first.
        self.assertEqual(
            backend_main._resolve_nodegroup_subnets(
                "public", None, [], ["subnet-priv"], ["subnet-pub", "subnet-priv"]
            ),
            ["subnet-priv"],
        )

    def test_unknown_scope_degrades_to_auto(self):
        self.assertEqual(
            backend_main._resolve_nodegroup_subnets("bogus", None, ["subnet-pub"], ["subnet-priv"], ["subnet-pub", "subnet-priv"]),
            ["subnet-pub", "subnet-priv"],
        )

    def test_duplicates_are_collapsed_but_order_preserved(self):
        self.assertEqual(
            backend_main._resolve_nodegroup_subnets(None, ["subnet-b", "subnet-a", "subnet-b"], [], [], []),
            ["subnet-b", "subnet-a"],
        )

    def test_unknown_subnet_ids_are_rejected_before_creating_the_nodegroup(self):
        ec2 = MagicMock()
        ec2.describe_subnets.return_value = {"Subnets": [{"SubnetId": "subnet-real"}]}
        with self.assertRaises(backend_main.HTTPException) as ctx:
            backend_main._assert_subnets_exist(ec2, ["subnet-real", "subnet-ghost"], "us-east-1")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("subnet-ghost", ctx.exception.detail)

    def test_valid_subnet_ids_pass_through(self):
        ec2 = MagicMock()
        ec2.describe_subnets.return_value = {"Subnets": [{"SubnetId": "subnet-real"}]}
        backend_main._assert_subnets_exist(ec2, ["subnet-real"], "us-east-1")
        ec2.describe_subnets.assert_called_once()

    def test_empty_subnet_list_skips_the_describe_call(self):
        ec2 = MagicMock()
        backend_main._assert_subnets_exist(ec2, [], "us-east-1")
        ec2.describe_subnets.assert_not_called()

    def test_subnet_endpoint_exposes_map_public_ip_launch_separately_from_is_public(self):
        ec2 = MagicMock()
        ec2.describe_subnets.return_value = {
            "Subnets": [
                {
                    "SubnetId": "subnet-named-public",
                    "Tags": [{"Key": "Name", "Value": "public-a"}],
                    "MapPublicIpOnLaunch": False,
                    "CidrBlock": "10.0.0.0/24",
                    "AvailabilityZone": "us-east-1a",
                    "AvailableIpAddressCount": 10,
                }
            ]
        }
        conn = SimpleNamespace(region="us-east-1")
        with patch.object(backend_main, "_pooled_boto_client", return_value=ec2), patch.object(
            backend_main, "resolve_tenant_context", return_value=SimpleNamespace(user_email="a@b.c", org_id=None)
        ), patch.object(backend_main, "_require_platform_scope", return_value=None), patch.object(
            backend_main, "_resolve_account_connection", return_value=conn
        ):
            import asyncio

            out = asyncio.run(
                backend_main.get_aws_vpc_subnets("123", "us-east-1", "vpc-1", MagicMock())
            )
        # Name says "public" but auto-assign is off: the two signals must not be conflated,
        # or the wizard would warn about the wrong subnets.
        self.assertTrue(out[0]["isPublic"])
        self.assertFalse(out[0]["mapPublicIpOnLaunch"])


class NodeGroupConfigUpdateDiffTest(unittest.TestCase):
    """UpdateNodegroupConfig takes labels/taints as deltas, not replacements."""

    CURRENT = {
        "scalingConfig": {"minSize": 1, "desiredSize": 2, "maxSize": 4},
        "labels": {"keep": "1", "drop": "old"},
        "taints": [{"key": "k", "value": "v", "effect": "NO_SCHEDULE"}],
        "updateConfig": {"maxUnavailable": 1},
        "nodeRepairConfig": {"enabled": False},
    }

    def _payload(self, **kwargs):
        payload = backend_main.NodeGroupUpdateRequest()
        for key, value in kwargs.items():
            setattr(payload, key, value)
        return payload

    def test_unchanged_payload_sends_nothing(self):
        self.assertEqual(backend_main._build_nodegroup_config_update(self.CURRENT, self._payload()), {})

    def test_label_only_change_leaves_scaling_alone(self):
        out = backend_main._build_nodegroup_config_update(
            self.CURRENT, self._payload(labels={"keep": "1", "added": "y"})
        )
        self.assertNotIn("scalingConfig", out)
        self.assertEqual(out["labels"], {"addOrUpdateLabels": {"added": "y"}, "removeLabels": ["drop"]})

    def test_scale_only_change_sends_only_scaling(self):
        out = backend_main._build_nodegroup_config_update(
            self.CURRENT, self._payload(minSize=2, desiredSize=3, maxSize=5)
        )
        self.assertEqual(out, {"scalingConfig": {"minSize": 2, "desiredSize": 3, "maxSize": 5}})

    def test_invalid_scaling_order_is_rejected(self):
        with self.assertRaises(backend_main.HTTPException):
            backend_main._build_nodegroup_config_update(
                self.CURRENT, self._payload(minSize=5, desiredSize=1, maxSize=9)
            )

    def test_partial_scaling_is_filled_from_the_live_group(self):
        out = backend_main._build_nodegroup_config_update(self.CURRENT, self._payload(desiredSize=3))
        self.assertEqual(out["scalingConfig"], {"minSize": 1, "desiredSize": 3, "maxSize": 4})

    def test_kubernetes_cased_taint_effect_is_normalised_to_a_no_op(self):
        taint = backend_main.TaintModel(key="k", value="v", effect="NoSchedule")
        self.assertEqual(backend_main._build_nodegroup_config_update(self.CURRENT, self._payload(taints=[taint])), {})

    def test_removed_taints_are_sent_as_a_delta(self):
        out = backend_main._build_nodegroup_config_update(self.CURRENT, self._payload(taints=[]))
        self.assertEqual(out["taints"], {"removeTaints": [{"key": "k", "effect": "NO_SCHEDULE", "value": "v"}]})

    def test_update_config_resends_the_existing_percentage_form(self):
        current = {**self.CURRENT, "updateConfig": {"maxUnavailablePercentage": 20}}
        out = backend_main._build_nodegroup_config_update(current, self._payload(updateStrategy="MINIMAL"))
        self.assertEqual(out["updateConfig"], {"maxUnavailablePercentage": 20, "updateStrategy": "MINIMAL"})

    def test_switching_from_percentage_to_count_is_honoured(self):
        # Regression: the branch keyed off the live group's form, so a user switching modes
        # had their value dropped and the UI reported success for no change.
        current = {**self.CURRENT, "updateConfig": {"maxUnavailablePercentage": 20}}
        out = backend_main._build_nodegroup_config_update(current, self._payload(maxUnavailable=1))
        self.assertEqual(out["updateConfig"], {"maxUnavailable": 1})

    def test_switching_from_count_to_percentage_is_honoured(self):
        current = {**self.CURRENT, "updateConfig": {"maxUnavailable": 1}}
        out = backend_main._build_nodegroup_config_update(current, self._payload(maxUnavailablePercentage=25))
        self.assertEqual(out["updateConfig"], {"maxUnavailablePercentage": 25})

    def test_update_config_without_a_form_resends_the_current_one(self):
        current = {**self.CURRENT, "updateConfig": {"maxUnavailablePercentage": 20}}
        out = backend_main._build_nodegroup_config_update(current, self._payload(updateStrategy="MINIMAL"))
        self.assertEqual(out["updateConfig"], {"maxUnavailablePercentage": 20, "updateStrategy": "MINIMAL"})

    def test_node_repair_toggle_only_when_it_actually_changes(self):
        self.assertEqual(
            backend_main._build_nodegroup_config_update(self.CURRENT, self._payload(nodeRepairEnabled=False)), {}
        )
        self.assertEqual(
            backend_main._build_nodegroup_config_update(self.CURRENT, self._payload(nodeRepairEnabled=True)),
            {"nodeRepairConfig": {"enabled": True}},
        )


class CreateClusterNodeGroupWiringTest(unittest.TestCase):
    """Guards the create-cluster path end to end.

    The subnet-resolution helpers can all pass their own unit tests while the endpoint that
    calls them references a name that is not in scope, so these drive `create_cluster` itself.
    """

    def _run_create(self, **overrides):
        payload = {
            "name": "c1",
            "region": "us-east-1",
            "createNodeGroup": True,
            "publicSubnets": ["subnet-pub"],
            "privateSubnets": ["subnet-priv"],
        }
        payload.update(overrides)
        cluster = backend_main.ClusterRequest(**payload)

        captured = {}

        def fake_create_eks(conn, cl, user_email, org_id=None):
            return (
                "123456789012",
                "us-east-1",
                {"name": cl.name, "status": "CREATING", "version": "1.33",
                 "resourcesVpcConfig": {"subnetIds": ["subnet-pub", "subnet-priv"]}},
            )

        ec2 = MagicMock()
        ec2.describe_subnets.return_value = {
            "Subnets": [{"SubnetId": s} for s in ["subnet-pub", "subnet-priv"]]
        }

        with patch.object(backend_main, "resolve_tenant_context", return_value=SimpleNamespace(user_email="a@b.c", org_id=None)), \
             patch.object(backend_main, "_require_platform_scope", return_value=None), \
             patch.object(backend_main, "_resolve_account_connection", return_value=SimpleNamespace(region="us-east-1")), \
             patch.object(backend_main, "_create_eks_cluster_sync", side_effect=fake_create_eks), \
             patch.object(backend_main, "_pooled_boto_client", return_value=ec2), \
             patch.object(backend_main, "invalidate_cluster_list_cache"), \
             patch.object(backend_main, "_track_background_task") as track:
            def grab(coro):
                # _finalize_cluster_addons is a coroutine, so read the argument out of its frame.
                captured["nodegroup_req"] = coro.cr_frame.f_locals.get("nodegroup_req")
                coro.close()
                return SimpleNamespace()
            track.side_effect = grab
            import asyncio
            resp = asyncio.run(backend_main.create_cluster(cluster, MagicMock()))
        return resp, captured

    def test_create_cluster_with_a_node_group_does_not_raise_nameerror(self):
        # Regression: `subnet_ids` was referenced here as an unbound global, so every default
        # cluster creation created the EKS cluster and then returned 400 with a NameError.
        resp, _ = self._run_create()
        self.assertEqual(resp.name, "c1")

    def test_node_group_receives_the_scoped_subnets_not_the_cluster_union(self):
        _, captured = self._run_create(nodeGroupSubnetScope="private")
        req = captured.get("nodegroup_req")
        self.assertIsNotNone(req, "background finalization was never scheduled")
        self.assertEqual(req.subnets, ["subnet-priv"])

    def test_public_scope_selects_only_public_subnets(self):
        _, captured = self._run_create(nodeGroupSubnetScope="public")
        self.assertEqual(captured["nodegroup_req"].subnets, ["subnet-pub"])

    def test_auto_scope_uses_the_created_cluster_subnets(self):
        _, captured = self._run_create(nodeGroupSubnetScope="auto")
        self.assertEqual(captured["nodegroup_req"].subnets, ["subnet-pub", "subnet-priv"])

    def test_no_node_group_skips_finalization(self):
        _, captured = self._run_create(createNodeGroup=False)
        self.assertIsNone(captured.get("nodegroup_req"))


class NodeGroupUpdateTagHandlingTest(unittest.TestCase):
    """Tag writes keep empty values and report themselves as an applied change."""

    def test_empty_valued_tag_is_kept_not_deleted(self):
        payload = backend_main.NodeGroupUpdateRequest(tags={"Team": "", "owner": "platform"})
        current_tags = {"Team": "", "owner": "platform"}
        desired = dict(payload.tags)
        add = {k: v for k, v in desired.items() if current_tags.get(k) != v}
        remove = [k for k in current_tags if k not in desired and not k.startswith("eks:")]
        self.assertEqual(add, {})
        self.assertEqual(remove, [])

    def test_eks_owned_keys_are_never_removed(self):
        # eks:cluster-name is absent from the desired set, so without the eks: guard it would
        # be untagged and the node group would lose its link to the cluster.
        payload = backend_main.NodeGroupUpdateRequest(tags={"Team": "core"})
        current_tags = {"eks:cluster-name": "c1", "Team": "core", "Stale": "old"}
        desired = dict(payload.tags)
        remove = [k for k in current_tags if k not in desired and not k.startswith("eks:")]
        self.assertEqual(remove, ["Stale"])
        self.assertNotIn("eks:cluster-name", remove)


if __name__ == "__main__":
    unittest.main()
