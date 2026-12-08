"""
The tests from ``tests/unit/test_dataset_leak_scan.py`` that
start real processes (``git``, ``bash``, a shell). A unit test may not start
one, so they live here, where CI runs them on every pull request
(painted-porch/marcus#1020).

Tests for the Tow dataset leak scanner.

The scanner guards the repository against any copy of the Tow Center's
protected excerpts or their ground-truth URLs, in plain text, split
across string literals, or hidden in an encoded payload. Every test
uses an invented dataset written to ``tmp_path``; no real excerpt
appears here.
"""

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from citation_verifier.dataset_leak_scan import (
    DatasetFacts,
    load_dataset,
    main,
    scan_ref,
)

pytestmark = [pytest.mark.integration, pytest.mark.internal]


FAKE_EXCERPT = "The lighthouse keeper counted eleven boats before the fog rolled in"


FAKE_URL = (
    "https://www.coastalledger.example/2024/05/02/harbor/lighthouse-keeper-count/"
)


FAKE_LABEL = "Coastal Ledger Perplexity"  # what the dataset's first column really holds


@pytest.fixture(autouse=True)
def no_real_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the default runs folder at an empty one, so no test reads real run records."""
    monkeypatch.setenv("TOW_RUNS", str(tmp_path / "no-runs"))


@pytest.fixture
def dataset_csv(tmp_path: Path) -> Path:
    """Write a one-row invented dataset in the Tow CSV column layout."""
    csv_path = tmp_path / "dataset.csv"
    header = "Column 19,Tech Platform,Publication,Source URL,Prompt\n"
    row = f'"{FAKE_LABEL}",Perplexity,Coastal Ledger,{FAKE_URL},"{FAKE_EXCERPT}"\n'
    csv_path.write_text(header + row, encoding="utf-8")
    return csv_path


@pytest.fixture
def facts(dataset_csv: Path) -> DatasetFacts:
    """Load the invented dataset."""
    return load_dataset(str(dataset_csv))


class TestScanRef:
    """Test suite for scanning a git tree."""

    def _repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "repo"
        repo.mkdir()
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
        (repo / "On the Record.md").write_text(
            f"quote: {FAKE_EXCERPT}\n", encoding="utf-8"
        )
        (repo / "clean.md").write_text("nothing here\n", encoding="utf-8")
        (repo / "blob.bin").write_bytes(b"\x00\x01" + FAKE_EXCERPT.encode())
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-q",
                "-m",
                "x",
            ],
            check=True,
            env=env,
        )
        return repo

    def test_ref_scan_finds_the_leak_in_a_path_with_spaces(
        self, facts: DatasetFacts, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Paths with spaces are read whole, and binary blobs are skipped."""
        repo = self._repo(tmp_path)

        leaking = scan_ref("HEAD", facts, repo=repo)

        out = capsys.readouterr().out
        assert leaking == 1
        assert "On the Record.md" in out
        assert FAKE_EXCERPT not in out

    def test_ref_scan_does_not_fetch_blobs_with_binary_suffixes(
        self, facts: DatasetFacts, tmp_path: Path
    ) -> None:
        """Known binary suffixes are skipped before ``git show`` (Codex on PR #762)."""
        repo = self._repo(tmp_path)
        (repo / "big.sqlite3").write_bytes(b"\x00" * 16)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-q",
                "-m",
                "y",
            ],
            check=True,
        )
        import citation_verifier.dataset_leak_scan as module

        shown: list = []
        real_git = module._git

        def counting_git(args: list, repo_path: object) -> bytes:
            if args and args[0] == "show":
                shown.append(args[1])
            return real_git(args, repo_path)

        with patch.object(module, "_git", side_effect=counting_git):
            scan_ref("HEAD", facts, repo=repo)

        assert not any(s.endswith("big.sqlite3") for s in shown)


class TestScanHistory:
    """``--history`` reads every version of every file and every message."""

    ENV = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }

    def _commit(self, repo: Path, message: str) -> None:
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=self.ENV)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", message],
            check=True,
            env=self.ENV,
        )

    @pytest.fixture
    def repo(self, tmp_path: Path) -> Path:
        """A repository whose first commit held the excerpt and whose second removed it."""
        repo = tmp_path / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=self.ENV)
        (repo / "fixture.py").write_text(f'X = "{FAKE_EXCERPT}"\n', encoding="utf-8")
        self._commit(repo, "add a fixture")
        (repo / "fixture.py").write_text('X = "invented"\n', encoding="utf-8")
        self._commit(repo, "replace the fixture")
        return repo

    def test_an_old_version_is_found_though_the_tip_is_clean(
        self, repo: Path, dataset_csv: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A leak removed by a later commit is still in the history, and is reported."""
        code = main(["--dataset", str(dataset_csv), "--history", str(repo)])
        out = capsys.readouterr().out
        assert (code, "fixture.py" in out, FAKE_EXCERPT in out) == (1, True, False)

    def test_a_commit_message_is_found(
        self, repo: Path, dataset_csv: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A message is as public as a file."""
        (repo / "fixture.py").unlink()
        self._commit(repo, f"note: {FAKE_EXCERPT}")
        main(["--dataset", str(dataset_csv), "--history", str(repo)])
        assert "commit message" in capsys.readouterr().out

    def test_a_shallow_clone_is_refused(
        self, repo: Path, dataset_csv: Path, tmp_path: Path
    ) -> None:
        """A clone missing history cannot be called clean."""
        shallow = tmp_path / "shallow"
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow)],
            check=True,
            env=self.ENV,
        )
        assert main(["--dataset", str(dataset_csv), "--history", str(shallow)]) == 2

    def test_a_text_file_later_renamed_to_an_image_is_still_scanned(
        self, repo: Path, dataset_csv: Path
    ) -> None:
        """Codex on PR #3: a later ``.png`` name must not hide the older text version."""
        (repo / "fixture.py").write_text(f'X = "{FAKE_EXCERPT}"\n', encoding="utf-8")
        self._commit(repo, "the leak again")
        subprocess.run(
            ["git", "-C", str(repo), "mv", "fixture.py", "picture.png"],
            check=True,
            env=self.ENV,
        )
        self._commit(repo, "rename")
        (repo / "fixture.py").write_text('X = "invented"\n', encoding="utf-8")
        assert main(["--dataset", str(dataset_csv), "--history", str(repo)]) == 1

    def test_history_from_a_subfolder_covers_the_whole_tree(
        self, repo: Path, dataset_csv: Path
    ) -> None:
        """Codex on PR #3: run from a subfolder, the scan still reads the whole tree."""
        sub = repo / "docs"
        sub.mkdir()
        (sub / "note.md").write_text("clean\n", encoding="utf-8")
        self._commit(repo, "a subfolder")
        assert main(["--dataset", str(dataset_csv), "--history", str(sub)]) == 1
