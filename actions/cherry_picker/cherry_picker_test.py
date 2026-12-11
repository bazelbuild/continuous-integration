import importlib
import os
import runpy
import sys
import unittest
from unittest import mock

import requests

CHERRY_PICKER_DIR = os.path.dirname(os.path.abspath(__file__))
if CHERRY_PICKER_DIR not in sys.path:
    sys.path.insert(0, CHERRY_PICKER_DIR)


def _mock_response(payload, status_code=200):
    resp = mock.Mock(spec=requests.Response)
    resp.status_code = status_code
    resp.json.return_value = payload
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(
            f"{status_code} Client Error"
        )
    else:
        resp.raise_for_status.return_value = None
    return resp


class CherryPickerAuthTest(unittest.TestCase):

    def _reload_modules(self, gh_token="test-token", is_prod="true"):
        env = {"GH_TOKEN": gh_token, "INPUT_IS_PROD": is_prod}
        with mock.patch.dict(os.environ, env, clear=False):
            import vars as cp_vars
            import functions as cp_functions

            cp_vars = importlib.reload(cp_vars)
            cp_functions = importlib.reload(cp_functions)
            return cp_vars, cp_functions

    def test_headers_include_bearer_token(self):
        cp_vars, _ = self._reload_modules(gh_token="secret-tok")
        self.assertEqual(cp_vars.headers["Authorization"], "Bearer secret-tok")
        self.assertEqual(cp_vars.headers["X-GitHub-Api-Version"], "2022-11-28")
        self.assertEqual(
            cp_vars.headers["Accept"], "application/vnd.github+json"
        )

    def test_headers_omit_authorization_when_token_empty(self):
        cp_vars, _ = self._reload_modules(gh_token="")
        self.assertNotIn("Authorization", cp_vars.headers)

    def test_functions_send_auth_header(self):
        cp_vars, cp_functions = self._reload_modules(gh_token="secret-tok")

        with mock.patch.object(cp_functions.requests, "get") as mock_get:
            mock_get.return_value = _mock_response(
                [
                    {
                        "actor": {"login": "copybara-service[bot]"},
                        "commit_id": "abc1234",
                        "event": "closed",
                    }
                ]
            )
            commit_id = cp_functions.get_commit_id(
                "32913", {"copybara-service[bot]"}, "closed", "bazelbuild/bazel"
            )
            self.assertEqual(commit_id, "abc1234")
            self.assertEqual(
                mock_get.call_args.kwargs["headers"], cp_vars.headers
            )

        with mock.patch.object(cp_functions.requests, "get") as mock_get:
            mock_get.return_value = _mock_response(
                [{"state": "APPROVED", "user": {"login": "reviewer1"}}]
            )
            reviewers = cp_functions.get_reviewers(
                "32913", "bazelbuild/bazel", {"pull_request": {}}
            )
            self.assertEqual(reviewers, ["reviewer1"])
            self.assertEqual(
                mock_get.call_args.kwargs["headers"], cp_vars.headers
            )

        with mock.patch.object(cp_functions.requests, "get") as mock_get:
            mock_get.side_effect = [
                _mock_response(
                    [{"title": "10.0.0 release blockers", "number": 109}]
                ),
                _mock_response(
                    [
                        {
                            "body": "Forked from #32913",
                            "state": "open",
                            "number": 32915,
                        }
                    ]
                ),
            ]
            data = cp_functions.extract_release_numbers_data(
                "32913", "bazelbuild/bazel"
            )
            self.assertEqual(data, {"10.0.0": 32915})
            self.assertEqual(mock_get.call_count, 2)
            for call in mock_get.call_args_list:
                self.assertEqual(call.kwargs["headers"], cp_vars.headers)

        with mock.patch.object(cp_functions.requests, "get") as mock_get:
            mock_get.return_value = _mock_response([{"number": 99999}])
            pr_num = cp_functions.get_cherry_picked_pr_number(
                "bazel-io:cp32913", "release-10.0.0"
            )
            self.assertEqual(pr_num, 99999)
            self.assertEqual(
                mock_get.call_args.kwargs["headers"], cp_vars.headers
            )

        with mock.patch.object(cp_functions.requests, "get") as mock_get:
            mock_get.return_value = _mock_response([{"name": "team-Core"}])
            labels = cp_functions.get_labels("32913", "bazelbuild/bazel")
            self.assertEqual(labels, ["team-Core", "awaiting-review"])
            self.assertEqual(
                mock_get.call_args.kwargs["headers"], cp_vars.headers
            )

        with mock.patch.object(cp_functions.requests, "get") as mock_get:
            mock_get.return_value = _mock_response(
                {"commit": {"message": "Title\n\nBody text"}}
            )
            info = cp_functions.get_pr_title_body("abc1234", "bazelbuild/bazel")
            self.assertEqual(info["title"], "Title")
            self.assertIn("Body text", info["body"])
            self.assertEqual(
                mock_get.call_args.kwargs["headers"], cp_vars.headers
            )

    def test_functions_raise_on_http_error(self):
        _, cp_functions = self._reload_modules(gh_token="secret-tok")
        err_resp = _mock_response(
            {"message": "API rate limit exceeded"}, status_code=403
        )

        cases = [
            lambda: cp_functions.get_commit_id(
                "32913", {"copybara-service[bot]"}, "closed", "bazelbuild/bazel"
            ),
            lambda: cp_functions.get_reviewers(
                "32913", "bazelbuild/bazel", {"pull_request": {}}
            ),
            lambda: cp_functions.extract_release_numbers_data(
                "32913", "bazelbuild/bazel"
            ),
            lambda: cp_functions.get_cherry_picked_pr_number(
                "bazel-io:cp32913", "release-10.0.0"
            ),
            lambda: cp_functions.get_labels("32913", "bazelbuild/bazel"),
            lambda: cp_functions.get_pr_title_body(
                "abc1234", "bazelbuild/bazel"
            ),
        ]
        for call in cases:
            with mock.patch.object(
                cp_functions.requests, "get", return_value=err_resp
            ):
                with self.assertRaises(requests.HTTPError):
                    call()

    def test_cherrypick_with_milestones_raises_http_error_on_rate_limit(self):
        self._reload_modules(gh_token="secret-tok")
        err_resp = _mock_response(
            {"message": "API rate limit exceeded"}, status_code=403
        )
        env = {
            "GH_TOKEN": "secret-tok",
            "INPUT_IS_PROD": "true",
            "INPUT_TRIGGERED_ON": "commented",
            "INPUT_PR_NUMBER": "Forked from #32913",
            "INPUT_MILESTONE_TITLE": "10.0.0 release blockers",
            "INPUT_MILESTONED_ISSUE_NUMBER": "32915",
        }
        script_path = os.path.join(
            CHERRY_PICKER_DIR, "cherrypick_with_milestones.py"
        )
        with mock.patch.dict(os.environ, env, clear=False):
            with mock.patch("requests.get", return_value=err_resp) as mock_get:
                with self.assertRaises(requests.HTTPError):
                    runpy.run_path(script_path, run_name="__main__")
                self.assertEqual(
                    mock_get.call_args.kwargs["headers"]["Authorization"],
                    "Bearer secret-tok",
                )


if __name__ == "__main__":
    unittest.main()
