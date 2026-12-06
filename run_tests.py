#!/usr/bin/env python3
"""一键复跑全部测试（仅依赖 Python 标准库）。"""
import os
import sys
import unittest

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromNames(
        ["tests.test_archive", "tests.test_exhibition", "tests.test_deaccession",
         "tests.test_collaboration"]
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
