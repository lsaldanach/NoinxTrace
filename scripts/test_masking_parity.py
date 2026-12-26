"""The SDK and the server search filter recognize the same names and texts."""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sdk = load("parity_sdk_capture", "packages/sdk/noinxtrace/capture.py")
server = load("parity_server_credentials", "apps/server/app/ingest/credentials.py")

SECRET_NAMES = (
    "authorization api_key Api-Key token secret password passwd cookie credential "
    "private_key session_id pwd DB_PWD userPwd pass passphrase auth x_auth OAuth "
    "authkey signature sig dsn connection_string access_key aws_access_key_id "
    "session jwt bearer refresh otp pin PIN cvv card_number cardNumber ssn dni "
    "user_pass userPin x_session auth_type pwd_old"
).split()
PLAIN_NAMES = (
    "passage compass bypass pinned shipping signal design author sessions "
    "refreshed key code sort_key status_code content role pass_rate session_count "
    "refresh_rate pin_color otp_length sigFigs"
).split()

# Assembled here so that the source holds nothing that looks like a credential.
VALUE = "synthetic" + "-value"
TAIL = "Qv7Lm2Xw9Rt4" * 3
CARD = "4111" + "1111" * 3
SECRET_TEXTS = tuple(
    name + VALUE
    for name in (
        "password=",
        "api_key: ",
        "pwd=",
        "pwd: ",
        "password: ",
        "passphrase: ",
        "pass=",
        "passphrase=",
        "aws_secret_access_key = ",
        "AWS_ACCESS_KEY_ID=",
        "AccountKey=",
        "X-Auth: ",
        "X-Amz-Signature=",
        "https://files.test/a?sv=1&sig=",
        "https://files.test/a?signature=",
        "Cookie: sid=",
        "Set-Cookie: id=",
    )
) + (
    "https://hooks.slack.com/" + "services/T000/B000/" + TAIL,
    "gl" + "pat-" + TAIL,
    "h" + "f_" + TAIL,
    "wh" + "sec_" + TAIL,
    "gs" + "k_" + TAIL,
    "np" + "m_" + TAIL,
    "ya" + "29." + TAIL,
    CARD,
    "4111 " + "1111 " * 2 + "1111",
    "4111-" + "1111-" * 2 + "1111",
    "3782 " + "822463 " + "10005",
    "4111" + "1111" * 3 + " 12 2030",
)
PLAIN_TEXTS = (
    "compass: north",
    "Pass: " + VALUE,
    "pass: completed",
    "a passage about shipping",
    "the signature was checked",
    "Cookie: a small biscuit",
    "4111" + "1111" * 2 + "1112",
    "id" + CARD,
    "0." + CARD,
    "41111111-1111-4111-8111-111111111111",
    "17" + "00000000008",
)


class MaskingParity(unittest.TestCase):
    def test_names(self):
        for names, expected in ((SECRET_NAMES, True), (PLAIN_NAMES, False)):
            for name in names:
                with self.subTest(name=name):
                    self.assertIs(sdk._secret_key(name), expected)
                    self.assertIs(server._sensitive_key(name), expected)

    def test_texts(self):
        for texts, expected in ((SECRET_TEXTS, True), (PLAIN_TEXTS, False)):
            for text in texts:
                with self.subTest(text=text):
                    self.assertIs(sdk._has_secret(text), expected)
                    self.assertIs(server.has_credential_shape(text), expected)


if __name__ == "__main__":
    unittest.main()
