"""Huntarr's tests.

``python -m unittest discover -s tests`` does not import this package for discovery
itself, but every test run imports it before the first test starts: module runs
(``tests.test_x``) through the package, and discovery through the modules that import
``tests.support``, which it loads in full before running any of them.
``test_storage_mount_table_injection`` is one of those and checks that the guard is on.
"""
from tests.support.mountinfo import forbid_host_mount_table

forbid_host_mount_table()
