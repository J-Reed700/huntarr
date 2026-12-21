"""Music Scout's tests. Run them as CI does: ``python -m unittest discover -s tests -t .``

With the repo root as the top-level directory, discovery imports this package before any
test module, as module runs (``python -m unittest tests.test_x``) do, so the guard below is
on in every run, single-module ``-p`` runs included. Plain ``discover -s tests`` imports it
only through modules that import ``tests.support``.
``test_storage_mount_table_injection`` checks that the guard is on.
"""
from tests.support.mountinfo import forbid_host_mount_table

forbid_host_mount_table()
