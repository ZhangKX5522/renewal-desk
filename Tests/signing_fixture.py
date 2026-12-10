import unittest
from unittest.mock import patch

import renewal


class SigningTargetTestCase(unittest.TestCase):
    """Use an invented target independently of the Mac running the tests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        target = patch.multiple(renewal, DEVICE="FFFFFFFF-0000000000000000", TEAM="DEMO000001",
                                PILI="local.pilinara.pdemo000001")
        target.start()
        cls.addClassCleanup(target.stop)
