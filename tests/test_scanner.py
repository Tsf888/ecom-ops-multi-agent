import importlib.util
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_worktree_and_staged_secret_checks_use_the_correct_contents(tmp_path):
    scanner = load_script("check_secrets")
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    sample = tmp_path / "sample.txt"
    sample.write_text("\n".join(["sk-" + "a" * 28, "/" + "Users/" + "demo/a", "mock-host." + "trycloudflare.com",
                                 "buyer" + "@" + "private.example", "api_key=" + "Q" * 24]))
    count, found = scanner.scan(tmp_path)
    assert count == 1 and len({label for _, _, label in found}) == 5
    subprocess.run(["git", "-C", tmp_path, "add", "sample.txt"], check=True)
    sample.write_text("public demo\n")
    assert scanner.scan(tmp_path) == (1, [])
    assert scanner.scan(tmp_path, staged=True) == (1, found)


def test_installed_hook_rejects_an_indexed_finding_without_echoing_it(tmp_path):
    subprocess.run(["git", "init", "-q", tmp_path], check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "check_secrets.py").write_bytes((ROOT / "scripts/check_secrets.py").read_bytes())
    load_script("install_git_hooks").install(tmp_path)
    hook = tmp_path / ".git/hooks/pre-commit"
    value = "sk-" + "X" * 27
    (tmp_path / "note").write_text(value)
    subprocess.run(["git", "-C", tmp_path, "add", "note"], check=True)
    result = subprocess.run([hook], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1 and "密钥格式" in result.stdout and value not in result.stdout
    (tmp_path / "note").write_text("sample\n")
    subprocess.run(["git", "-C", tmp_path, "add", "note"], check=True)
    assert subprocess.run([hook], cwd=tmp_path, capture_output=True).returncode == 0


def test_private_inputs_and_runtime_files_stay_ignored():
    names = [".env", ".env.local", ".state/a", ".venv/pkg", "work/tmp", "benchmarks/live/report",
             "data/raw/orders.csv", "facts.sqlite3-wal", "facts.db", "demo.log", ".DS_Store"]
    result = subprocess.run(["git", "check-ignore", "--no-index", *names], cwd=ROOT, capture_output=True, text=True)
    assert set(result.stdout.splitlines()) == set(names)
    assert subprocess.run(["git", "check-ignore", "--no-index", ".env.example"], cwd=ROOT).returncode == 1
