"""Check how the host commands explain a refused sign-in."""

import unittest
from unittest.mock import patch

import local_api

PASSWORD = "synthetic password marker"


class SignInTest(unittest.TestCase):
    def refused(self, status):
        api = local_api.LocalApi(("127.0.0.1", 1))
        error = local_api.ApiError(status, retryable=False)
        account = {"username": "synthetic", "password": PASSWORD}
        with (
            patch.object(local_api, "credentials", return_value=account),
            patch.object(api, "request", side_effect=error) as request,
            self.assertRaises(local_api.CommandError) as raised,
            local_api.signed_in(api),
        ):
            self.fail("the command ran without a session")
        # Neither a retry nor a logout follows a refused sign-in.
        request.assert_called_once()
        self.assertNotIn(PASSWORD, str(raised.exception))
        return str(raised.exception)

    def test_known_refusals_are_explained(self):
        for status, reason in ((401, "incorrect"), (429, "Try again later")):
            with self.subTest(status=status):
                message = self.refused(status)
                self.assertIn(f"HTTP {status}", message)
                self.assertIn(reason, message)

    def test_other_refusals_keep_the_status(self):
        self.assertEqual(self.refused(403), "Local API returned HTTP 403.")


if __name__ == "__main__":
    unittest.main()
