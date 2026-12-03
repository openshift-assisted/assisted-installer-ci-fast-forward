import subprocess
import unittest
from unittest import mock

import fast_forward


class VerifyDepsTests(unittest.TestCase):
    def setUp(self):
        self.entry = fast_forward.RepoEntry(
            "openshift", "assisted-service", "master", "backplane-5.1"
        )

    @mock.patch("fast_forward._github_api")
    def test_reuses_ready_pr_for_the_exact_commit(self, api):
        api.return_value = [
            {
                "head": {"sha": "source-sha"},
                "draft": False,
                "html_url": "https://github.com/openshift/assisted-service/pull/1",
            }
        ]

        self.assertEqual(
            fast_forward._verify_deps_pr("token", self.entry, "source-sha"),
            "https://github.com/openshift/assisted-service/pull/1",
        )
        self.assertEqual(api.call_count, 1)

    @mock.patch("fast_forward._github_api")
    def test_rejects_draft_pr_because_prow_skips_it(self, api):
        api.return_value = [
            {
                "head": {"sha": "source-sha"},
                "draft": True,
                "html_url": "https://github.com/openshift/assisted-service/pull/1",
            }
        ]

        with self.assertRaisesRegex(RuntimeError, "draft"):
            fast_forward._verify_deps_pr("token", self.entry, "source-sha")

    @mock.patch("fast_forward._github_api")
    def test_creates_ready_wip_pr_to_trigger_prow(self, api):
        api.side_effect = [
            [],
            {
                "head": {"sha": "source-sha"},
                "html_url": "https://github.com/openshift/assisted-service/pull/2",
            },
        ]

        fast_forward._verify_deps_pr("token", self.entry, "source-sha")

        create = api.call_args_list[1]
        self.assertEqual(create.args[1], "POST")
        self.assertTrue(create.kwargs["json"]["title"].startswith("WIP:"))
        self.assertEqual(create.kwargs["json"]["head"], "master")
        self.assertEqual(create.kwargs["json"]["base"], "backplane-5.1")
        self.assertNotIn("draft", create.kwargs["json"])

    @mock.patch("fast_forward.time.sleep")
    @mock.patch("fast_forward.time.monotonic", side_effect=[0, 1, 2])
    @mock.patch("fast_forward._github_api")
    def test_waits_for_backplane_job_on_source_commit(self, api, _clock, sleep):
        api.side_effect = [
            {
                "statuses": [
                    {
                        "context": fast_forward.VERIFY_DEPS_CONTEXT,
                        "state": "success",
                        "target_url": "https://prow.example/pull-ci-openshift-assisted-service-master-verify-deps/1",
                    }
                ]
            },
            {
                "statuses": [
                    {
                        "context": fast_forward.VERIFY_DEPS_CONTEXT,
                        "state": "pending",
                        "target_url": "https://prow.example/pull-ci-openshift-assisted-service-backplane-5.1-verify-deps/2",
                    }
                ]
            },
            {
                "statuses": [
                    {
                        "context": fast_forward.VERIFY_DEPS_CONTEXT,
                        "state": "success",
                        "target_url": "https://prow.example/pull-ci-openshift-assisted-service-backplane-5.1-verify-deps/2",
                    }
                ]
            },
        ]

        fast_forward._wait_for_verify_deps("token", self.entry, "source-sha")

        self.assertEqual(api.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    @mock.patch("fast_forward._wait_for_verify_deps")
    @mock.patch("fast_forward._verify_deps_pr")
    @mock.patch("fast_forward._clone")
    @mock.patch("fast_forward._run")
    def test_retries_push_only_after_verify_deps_passes(self, run, clone, pr, wait):
        clone.return_value = subprocess.CompletedProcess([], 0)
        pr.return_value = "https://github.com/openshift/assisted-service/pull/1"
        rev_parse_count = 0
        push_count = 0

        def fake_run(args, *, cwd):
            nonlocal rev_parse_count, push_count
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                rev_parse_count += 1
                return subprocess.CompletedProcess(
                    args, 0, "before\n" if rev_parse_count == 1 else "after\n"
                )
            if args[:2] == ["git", "push"]:
                push_count += 1
                if push_count == 1:
                    raise subprocess.CalledProcessError(
                        1,
                        args,
                        stderr='remote: Required status check "ci/prow/verify-deps" is expected',
                    )
            if args[:2] == ["git", "log"]:
                return subprocess.CompletedProcess(args, 0, "after commit\n")
            return subprocess.CompletedProcess(args, 0, "")

        run.side_effect = fake_run
        app = mock.Mock()
        app.get_token.return_value = "token"

        result = fast_forward.fast_forward(app, self.entry)

        self.assertEqual(result.status, fast_forward.Status.FORWARDED)
        self.assertEqual(push_count, 2)
        pr.assert_called_once_with("token", self.entry, "after")
        wait.assert_called_once_with("token", self.entry, "after")

    @mock.patch("fast_forward._verify_deps_pr")
    @mock.patch("fast_forward._clone")
    @mock.patch("fast_forward._run")
    def test_does_not_open_pr_for_unrelated_push_error(self, run, clone, pr):
        clone.return_value = subprocess.CompletedProcess([], 0)
        rev_parse_count = 0

        def fake_run(args, *, cwd):
            nonlocal rev_parse_count
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                rev_parse_count += 1
                return subprocess.CompletedProcess(
                    args, 0, "before\n" if rev_parse_count == 1 else "after\n"
                )
            if args[:2] == ["git", "push"]:
                raise subprocess.CalledProcessError(
                    1, args, stderr="remote: Permission denied"
                )
            return subprocess.CompletedProcess(args, 0, "after commit\n")

        run.side_effect = fake_run
        app = mock.Mock()
        app.get_token.return_value = "token"

        result = fast_forward.fast_forward(app, self.entry)

        self.assertEqual(result.status, fast_forward.Status.FAILED)
        self.assertIn("Permission denied", result.message)
        pr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
