from factory.smoke import run_smoke


def test_smoke_end_to_end(tmp_path):
    r = run_smoke(tmp_path)
    assert r["merged_sha"] and r["retro_issue"]
