"""Import this where a process forks itself (BUG-733)."""
import gc
import os


def _keep_what_the_parent_left() -> None:
    gc.freeze()
    gc.enable()


# A forked child has the parent's objects but none of its threads. When the child's collector found a
# DuckDB connection that the parent had dropped, its destructor waited forever for the connection's
# worker threads. So the collector is off during the fork and never looks at the parent's objects.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=gc.disable, after_in_parent=gc.enable, after_in_child=_keep_what_the_parent_left)
