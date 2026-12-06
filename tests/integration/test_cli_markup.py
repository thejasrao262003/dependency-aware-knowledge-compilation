"""Square brackets in documents, paths and errors are printed as written: the CLI's console
reads "[...]" as style markup unless it is escaped, and "[/b]" in a sentence used to crash it."""

from typer.testing import CliRunner

from dakc.cli import app

from tests.conftest import write_files

runner = CliRunner()
TEXT = "PostgreSQL stores [2018] 10 SCC 1 values. PostgreSQL accepts [/b] markers in [emphasis supplied] text."


def run(*args, code=0):
    r = runner.invoke(app, [str(a) for a in args])
    assert r.exit_code == code, r.output
    return r.output


def test_brackets_in_documents_and_paths(tmp_path):
    write_files(tmp_path / "knowledge", {"[draft]/pg.md": f"# PostgreSQL\n\n{TEXT}\n"})
    run("init", "-w", tmp_path)
    assert "+ [draft]/pg.md" in run("check", "-w", tmp_path)
    run("compile", "-w", tmp_path)
    out = run("trace", "page:postgresql", "-w", tmp_path)
    assert "[2018] 10 SCC 1" in out and "accepts [/b] markers in [emphasis supplied] text" in out
    assert "[/b]" in run("graph", "-w", tmp_path, "--source", "[draft]/pg.md")
    assert "[draft]/pg.md" in run("explain", "page:postgresql", "-w", tmp_path)


def test_brackets_in_errors(tmp_path):
    write_files(tmp_path / "knowledge", {"a.md": "# A\n\nA is a letter.\n"})
    (tmp_path / "dakc.toml").write_text('[dakc]\nsource_dir = "knowledge"\nprovider = "openrouter"\n', encoding="utf-8")
    out = run("compile", "-w", tmp_path, code=2)  # a clean error, not a traceback
    assert "[provider.openrouter] needs a model" in out
