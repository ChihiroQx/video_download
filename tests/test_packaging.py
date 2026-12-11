import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch
import zipfile


SPEC = importlib.util.spec_from_file_location(
    'release_build', Path(__file__).resolve().parents[1] / 'packaging' / 'build.py')
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)


class PackagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in {
            'ROOT': self.root, 'DIST_DIR': self.root / 'dist',
            'BUILD_DIR': self.root / 'build', 'BROWSER_DIR': self.root / 'browsers',
            'LICENSE_DIR': self.root / 'build' / 'licenses',
        }.items():
            patcher = patch.object(build, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def app_fixture(self):
        app = build.DIST_DIR / 'Example.app'
        resources = app / 'Contents' / 'Resources'
        frameworks = app / 'Contents' / 'Frameworks'
        resources.mkdir(parents=True)
        frameworks.mkdir()
        (resources / 'payload').write_text('payload')
        (frameworks / 'payload').symlink_to('../Resources/payload')
        for name in ('RELEASE_MANIFEST.json', 'SHA256SUMS.txt'):
            (build.DIST_DIR / name).write_text('manifest')
        return app

    @staticmethod
    def mock_ditto(command, env=None):
        # Model ditto's symlink-preserving directory copy, without invoking any
        # native build/signing/archive tools on the test host.
        if command[0] == 'ditto' and command[1] != '-c':
            shutil.copytree(command[1], command[2], symlinks=True)

    def test_install_browser_checks_even_nonempty_partial_directory(self):
        build.BROWSER_DIR.mkdir()
        (build.BROWSER_DIR / 'partial-download').touch()
        with patch.object(build, 'run') as run:
            build.install_browser()
        command, env = run.call_args.args
        self.assertEqual(command, [build.sys.executable, '-m', 'playwright', 'install', 'chromium'])
        self.assertEqual(env['PLAYWRIGHT_BROWSERS_PATH'], str(build.BROWSER_DIR))

    def test_run_propagates_subprocess_failure(self):
        error = subprocess.CalledProcessError(1, ['failing-tool'])
        with patch.object(build.subprocess, 'run', side_effect=error) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                build.run(['failing-tool'])
        run.assert_called_once_with(['failing-tool'], cwd=self.root, env=None, check=True)

    def test_build_platform_branches(self):
        for system in ('Darwin', 'Windows'):
            with self.subTest(system=system), patch.object(build.platform, 'system', return_value=system), \
                    patch.object(build, 'prepare_license_directory'), patch.object(build, 'run') as run, \
                    patch.object(build, 'bundle_macos_browsers') as bundle, \
                    patch.object(build, 'create_windows_launcher') as launcher:
                app = build.build_application()
                command = run.call_args.args[0]
                browser_arg = str(build.BROWSER_DIR) + (';' if system == 'Windows' else ':') + 'browsers'
                if system == 'Darwin':
                    self.assertNotIn(browser_arg, command)
                    self.assertEqual(app.suffix, '.app')
                    bundle.assert_called_once_with(app)
                    launcher.assert_not_called()
                else:
                    self.assertIn(browser_arg, command)
                    launcher.assert_called_once_with(app)
                    bundle.assert_not_called()

    def test_bundle_preserves_browser_links_and_signs_after_copy(self):
        app = self.app_fixture()
        build.BROWSER_DIR.mkdir()
        (build.BROWSER_DIR / 'real').mkdir()
        (build.BROWSER_DIR / 'alias').symlink_to('real', target_is_directory=True)
        with patch.object(build, 'run', side_effect=self.mock_ditto) as run:
            build.bundle_macos_browsers(app)
        resources = app / 'Contents/Resources/browsers'
        link = app / 'Contents/Frameworks/browsers'
        self.assertEqual(os.readlink(link), '../Resources/browsers')
        self.assertEqual(os.readlink(resources / 'alias'), 'real')
        self.assertEqual(link.resolve(), resources.resolve())
        self.assertEqual(run.call_args_list, [
            call(['ditto', str(build.BROWSER_DIR), str(resources)]),
            call(['codesign', '--force', '--sign', '-', str(app)]),
            call(['codesign', '--verify', '--deep', '--strict', str(app)]),
        ])

    def test_bundle_failures_propagate_and_stop_later_steps(self):
        for failure_index in range(3):
            with self.subTest(failure_index=failure_index):
                app = self.root / f'Failure{failure_index}.app'
                (app / 'Contents/Frameworks').mkdir(parents=True)
                error = subprocess.CalledProcessError(1, ['tool'])
                with patch.object(build, 'run', side_effect=[None] * failure_index + [error]) as run:
                    with self.assertRaises(subprocess.CalledProcessError):
                        build.bundle_macos_browsers(app)
                self.assertEqual(run.call_count, failure_index + 1)

    def test_macos_zip_uses_ditto_and_preserves_staging_links(self):
        app = self.app_fixture()
        with patch.object(build.platform, 'system', return_value='Darwin'), \
                patch.object(build, 'run', side_effect=self.mock_ditto) as run:
            archive = build.package_portable_zip(app, '1.0')
        staging = build.BUILD_DIR / 'portable-zip'
        self.assertTrue((staging / app.name / 'Contents/Frameworks/payload').is_symlink())
        self.assertTrue((staging / 'RELEASE_MANIFEST.json').is_file())
        self.assertEqual(run.call_args_list, [
            call(['ditto', str(app), str(staging / app.name)]),
            call(['ditto', '-c', '-k', '--sequesterRsrc', str(staging), str(archive)]),
        ])

    def test_windows_zip_keeps_existing_archive_behavior(self):
        app = build.DIST_DIR / 'Example'
        app.mkdir(parents=True)
        (app / 'program.exe').write_text('program')
        for name in ('RELEASE_MANIFEST.json', 'SHA256SUMS.txt'):
            (build.DIST_DIR / name).write_text('manifest')
        with patch.object(build.platform, 'system', return_value='Windows'), patch.object(build, 'run') as run:
            archive = build.package_portable_zip(app, '1.0')
        run.assert_not_called()
        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(set(bundle.namelist()), {'Example/program.exe', 'RELEASE_MANIFEST.json', 'SHA256SUMS.txt'})

    def test_dmg_uses_ditto_and_preserves_staging_links(self):
        app = self.app_fixture()
        with patch.object(build, 'run', side_effect=self.mock_ditto) as run:
            build.package_macos(app, '1.0')
        staging = build.BUILD_DIR / 'dmg'
        self.assertTrue((staging / app.name / 'Contents/Frameworks/payload').is_symlink())
        self.assertEqual(os.readlink(staging / 'Applications'), '/Applications')
        self.assertEqual(run.call_args_list[0], call(['ditto', str(app), str(staging / app.name)]))
        self.assertEqual(run.call_args_list[1].args[0][0], 'hdiutil')

    def test_archive_failures_propagate(self):
        app = self.app_fixture()
        for package in (build.package_portable_zip, build.package_macos):
            for failure_index in range(2):
                with self.subTest(package=package.__name__, failure_index=failure_index):
                    count = 0
                    def fail_command(command, env=None):
                        nonlocal count
                        count += 1
                        if count == failure_index + 1:
                            raise subprocess.CalledProcessError(1, command)
                        self.mock_ditto(command, env)
                    with patch.object(build.platform, 'system', return_value='Darwin'), \
                            patch.object(build, 'run', side_effect=fail_command):
                        with self.assertRaises(subprocess.CalledProcessError):
                            package(app, '1.0')
                    self.assertEqual(count, failure_index + 1)

    def test_main_retains_macos_app_and_windows_cleanup(self):
        from contextlib import ExitStack
        for system in ('Darwin', 'Windows'):
            for skip in (False, True):
                with self.subTest(system=system, skip=skip), ExitStack() as stack:
                    stack.enter_context(patch.object(build.platform, 'system', return_value=system))
                    stack.enter_context(patch.object(build.sys, 'argv', ['build.py'] + (['--skip-installer'] if skip else [])))
                    mocks = {name: stack.enter_context(patch.object(build, name)) for name in (
                        'install_browser', 'build_application', 'write_manifest', 'package_portable_zip',
                        'package_macos', 'package_windows', 'remove_uncompressed_release')}
                    self.assertEqual(build.main(), 0)
                    self.assertEqual(mocks['remove_uncompressed_release'].call_count, int(system == 'Windows'))
                    self.assertEqual(mocks['package_macos'].call_count, int(system == 'Darwin' and not skip))
                    self.assertEqual(mocks['package_windows'].call_count, int(system == 'Windows' and not skip))


if __name__ == '__main__':
    unittest.main()
