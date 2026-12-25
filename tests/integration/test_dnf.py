"""Integration tests for real dnf5 behavior."""

import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from .helpers import (
    TEST_PACKAGE,
    TEST_REPO,
    TEST_RPM,
    dnf_reposdir,
    remove_package,
    rpm_installed,
    run,
    run_kitup,
    sudo,
    write_bundle,
)

pytestmark = pytest.mark.integration

TEST_GROUP = "kitup-test-group"


@pytest.fixture(autouse=True)
def package_absent() -> Iterator[None]:
    remove_package()
    yield
    remove_package()


@pytest.fixture
def group_absent() -> Iterator[None]:
    run(sudo("dnf5", "group", "remove", "-y", TEST_GROUP), check=False)
    yield
    run(sudo("dnf5", "group", "remove", "-y", TEST_GROUP), check=False)


def test_install_and_remove_package(tmp_path: Path) -> None:
    install_root = write_bundle(
        tmp_path / "install",
        "dnf_install",
        """
        from kitup.modules import dnf

        @task("install fixture package")
        def install_fixture():
            dnf.packages(["kitup-test"])
        """,
    )
    assert run_kitup("apply", install_root) == 0
    assert rpm_installed()

    remove_root = write_bundle(
        tmp_path / "remove",
        "dnf_remove",
        """
        from kitup.modules import dnf

        @task("remove fixture package")
        def remove_fixture():
            dnf.packages(["kitup-test"], state="absent")
        """,
    )
    assert run_kitup("apply", remove_root) == 0
    assert not rpm_installed()


def test_install_and_remove_group_and_package(tmp_path: Path, group_absent: None) -> None:
    install_root = write_bundle(
        tmp_path / "install",
        "dnf_group_install",
        f"""
        from kitup.modules import dnf

        @task("install fixture group and package")
        def install_group():
            dnf.packages(["@{TEST_GROUP}", {TEST_PACKAGE!r}])
        """,
    )
    assert run_kitup("apply", install_root) == 0
    assert rpm_installed()
    assert TEST_GROUP in run(["dnf5", "group", "list", "--installed", "--hidden"]).stdout

    remove_root = write_bundle(
        tmp_path / "remove",
        "dnf_group_remove",
        f"""
        from kitup.modules import dnf

        @task("remove fixture group and package")
        def remove_group():
            dnf.packages(["@{TEST_GROUP}", {TEST_PACKAGE!r}], state="absent")
        """,
    )
    assert run_kitup("apply", remove_root) == 0
    assert not rpm_installed()
    assert TEST_GROUP not in run(["dnf5", "group", "list", "--installed", "--hidden"]).stdout


def test_install_and_remove_explicit_group(tmp_path: Path, group_absent: None) -> None:
    install_root = write_bundle(
        tmp_path / "install",
        "dnf_group_only_install",
        f"""
        from kitup.modules import dnf

        @task("install fixture group")
        def install_group():
            dnf.packages([{TEST_GROUP!r}], group=True)
        """,
    )
    assert run_kitup("apply", install_root) == 0
    assert rpm_installed()
    assert TEST_GROUP in run(["dnf5", "group", "list", "--installed", "--hidden"]).stdout

    remove_root = write_bundle(
        tmp_path / "remove",
        "dnf_group_only_remove",
        f"""
        from kitup.modules import dnf

        @task("remove fixture group")
        def remove_group():
            dnf.packages([{TEST_GROUP!r}], group=True, state="absent")
        """,
    )
    assert run_kitup("apply", remove_root) == 0
    assert not rpm_installed()
    assert TEST_GROUP not in run(["dnf5", "group", "list", "--installed", "--hidden"]).stdout


def test_install_local_rpm(tmp_path: Path) -> None:
    root = write_bundle(
        tmp_path,
        "dnf_rpm",
        f"""
        from kitup.modules import dnf

        @task("install local RPM")
        def install_rpm():
            result = dnf.rpm({str(TEST_RPM)!r})
            assert result.installed == [{TEST_PACKAGE!r}], result.installed
        """,
    )
    assert run_kitup("apply", root) == 0
    assert rpm_installed(TEST_PACKAGE)


def test_install_local_rpm_is_idempotent(tmp_path: Path) -> None:
    first_root = write_bundle(
        tmp_path / "first",
        "dnf_rpm_first",
        f"""
        from kitup.modules import dnf

        @task("install local RPM")
        def install_rpm():
            result = dnf.rpm({str(TEST_RPM)!r})
            assert result.installed == [{TEST_PACKAGE!r}], result.installed
        """,
    )
    assert run_kitup("apply", first_root) == 0
    assert rpm_installed(TEST_PACKAGE)

    second_root = write_bundle(
        tmp_path / "second",
        "dnf_rpm_second",
        f"""
        from kitup.modules import dnf

        @task("install local RPM")
        def install_rpm():
            result = dnf.rpm({str(TEST_RPM)!r})
            assert result.installed == [], result.installed
        """,
    )
    assert run_kitup("apply", second_root) == 0
    assert rpm_installed(TEST_PACKAGE)


def test_repository_add_and_remove(tmp_path: Path) -> None:
    repository_name = f"kitup-integration-{uuid.uuid4().hex[:8]}.repo"
    repository_file = tmp_path / repository_name
    repository_file.write_text(
        "[kitup-integration-test]\n"
        "name=kitup integration fixture\n"
        f"baseurl=file://{TEST_REPO}\n"
        "enabled=1\n"
        "gpgcheck=0\n",
        encoding="utf-8",
    )
    installed_path = dnf_reposdir() / repository_name
    run(sudo("rm", "-f", str(installed_path)), check=False)

    add_root = write_bundle(
        tmp_path / "add",
        "dnf_repository_add",
        f"""
        from kitup.modules import dnf

        @task("add repository")
        def add_repository():
            dnf.repository({str(repository_file)!r})
        """,
    )
    assert run_kitup("apply", add_root) == 0
    assert installed_path.is_file()

    remove_root = write_bundle(
        tmp_path / "remove",
        "dnf_repository_remove",
        f"""
        from kitup.modules import dnf

        @task("remove repository")
        def remove_repository():
            dnf.repository(state="absent", name={repository_name!r})
        """,
    )
    assert run_kitup("apply", remove_root) == 0
    assert not installed_path.exists()


def test_install_with_refresh_after_adding_repository(tmp_path: Path) -> None:
    repo_source = tmp_path / "kitup-test.repo"
    repo_source.write_text(
        f"[kitup-test]\nname=kitup test fixture\nbaseurl=file://{TEST_REPO}\nenabled=1\ngpgcheck=0\n",
        encoding="utf-8",
    )
    installed_repo = dnf_reposdir() / "kitup-test.repo"
    backup = tmp_path / "kitup-test.repo.backup"
    run(sudo("cp", str(installed_repo), str(backup)))
    run(sudo("rm", "-f", str(installed_repo)))
    try:
        root = write_bundle(
            tmp_path / "refresh",
            "dnf_refresh_install",
            f"""
            from kitup.modules import dnf

            @task("add repository and install with refresh")
            def install_refreshed():
                dnf.repository({str(repo_source)!r})
                dnf.packages([{TEST_PACKAGE!r}], refresh=True)
            """,
        )
        assert run_kitup("apply", root) == 0
        assert rpm_installed()
        assert installed_repo.is_file()
    finally:
        run(sudo("cp", str(backup), str(installed_repo)), check=False)


def test_install_with_repo_selection(tmp_path: Path) -> None:
    root = write_bundle(
        tmp_path,
        "dnf_repo_selection",
        f"""
        from kitup.modules import dnf

        @task("install from the fixture repository only")
        def install_selected():
            dnf.packages(
                [{TEST_PACKAGE!r}],
                allowerasing=True,
                disablerepo="*",
                enablerepo=["kitup-test"],
            )
        """,
    )
    assert run_kitup("apply", root) == 0
    assert rpm_installed()


def test_repository_from_bundle_files(tmp_path: Path) -> None:
    root = write_bundle(
        tmp_path,
        "dnf_repo_files",
        """
        from kitup.modules import dnf

        @task("add repository from bundle files")
        def add_repository():
            dnf.repository("kitup-extra.repo")
        """,
    )
    files_dir = root / "bundles" / "dnf_repo_files" / "files"
    files_dir.mkdir()
    (files_dir / "kitup-extra.repo").write_text(
        f"[kitup-extra]\nname=kitup extra fixture\nbaseurl=file://{TEST_REPO}\nenabled=1\ngpgcheck=0\n",
        encoding="utf-8",
    )
    installed = dnf_reposdir() / "kitup-extra.repo"
    run(sudo("rm", "-f", str(installed)), check=False)
    try:
        assert run_kitup("apply", root) == 0
        assert installed.is_file()
    finally:
        run(sudo("rm", "-f", str(installed)), check=False)


def test_rpm_from_bundle_files(tmp_path: Path) -> None:
    root = write_bundle(
        tmp_path,
        "dnf_rpm_files",
        f"""
        from kitup.modules import dnf

        @task("install RPM from bundle files")
        def install_rpm():
            dnf.rpm({TEST_RPM.name!r})
        """,
    )
    files_dir = root / "bundles" / "dnf_rpm_files" / "files"
    files_dir.mkdir()
    shutil.copy(TEST_RPM, files_dir / TEST_RPM.name)
    assert run_kitup("apply", root) == 0
    assert rpm_installed()
