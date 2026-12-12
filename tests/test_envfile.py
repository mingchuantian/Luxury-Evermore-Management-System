import os
import tempfile
import unittest
from unittest.mock import patch

from envfile import load_env_file


class EnvFileTests(unittest.TestCase):
    def test_values_are_taken_exactly_and_existing_variables_win(self):
        text = ("# comment\n\nMONGO_URI=mongodb+srv://u:pa$$w#rd@x.mongodb.net/?retryWrites=true\n"
                "export A_QUOTED=\"hello world\"\nB_SINGLE='x=y'\nALREADY=from-file\nBROKEN LINE\n")
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, ".env")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
            with patch.dict(os.environ, {"ALREADY": "from-env"}, clear=False):
                for key in ("MONGO_URI", "A_QUOTED", "B_SINGLE"):
                    os.environ.pop(key, None)
                self.assertEqual(load_env_file(path), 3)
                self.assertEqual(os.environ["MONGO_URI"], "mongodb+srv://u:pa$$w#rd@x.mongodb.net/?retryWrites=true")
                self.assertEqual(os.environ["A_QUOTED"], "hello world")
                self.assertEqual(os.environ["B_SINGLE"], "x=y")
                self.assertEqual(os.environ["ALREADY"], "from-env")
        self.assertEqual(load_env_file("/no/such/file"), 0)
