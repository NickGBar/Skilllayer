from rules import proc_root


def test_proc_name():
    assert proc_root().endswith("proc")
