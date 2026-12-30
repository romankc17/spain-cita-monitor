import contextlib
import io
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import setup_monitor


class DependencySetupTest(unittest.TestCase):
    def test_install_requirements_records_requirements_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            stamp = setup_monitor.Path(temporary) / '.spain-requirements.sha256'
            with patch.object(setup_monitor, 'requirements_stamp', return_value=stamp), \
                    patch.object(setup_monitor, 'requirements_digest', return_value='digest'), \
                    patch.object(setup_monitor.subprocess, 'run') as run:
                setup_monitor.install_requirements()
            run.assert_called_once_with(
                [setup_monitor.sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
                 '--quiet', '-r', str(setup_monitor.REQUIREMENTS)], check=True)
            self.assertEqual(stamp.read_text(), 'digest')

    def test_reinstalls_requirements_after_requirements_file_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            stamp = setup_monitor.Path(temporary) / '.spain-requirements.sha256'
            stamp.write_text('old-digest')
            with patch.object(setup_monitor, 'FROZEN', False), \
                    patch.object(setup_monitor, 'requirements_stamp', return_value=stamp), \
                    patch.object(setup_monitor, 'requirements_digest', return_value='new-digest'), \
                    patch.object(setup_monitor, 'install_requirements') as install:
                setup_monitor.ensure_dependencies()
            install.assert_called_once_with()

    def test_skips_reinstall_when_requirements_digest_matches(self):
        with tempfile.TemporaryDirectory() as temporary:
            stamp = setup_monitor.Path(temporary) / '.spain-requirements.sha256'
            stamp.write_text('same-digest')
            with patch.object(setup_monitor, 'FROZEN', False), \
                    patch.object(setup_monitor, 'requirements_stamp', return_value=stamp), \
                    patch.object(setup_monitor, 'requirements_digest', return_value='same-digest'), \
                    patch.object(setup_monitor, 'install_requirements') as install:
                setup_monitor.ensure_dependencies()
            install.assert_not_called()

    def test_ignores_environment_without_an_install_stamp(self):
        with tempfile.TemporaryDirectory() as temporary:
            stamp = setup_monitor.Path(temporary) / 'missing'
            with patch.object(setup_monitor, 'FROZEN', False), \
                    patch.object(setup_monitor, 'requirements_stamp', return_value=stamp), \
                    patch.object(setup_monitor, 'install_requirements') as install:
                setup_monitor.ensure_dependencies()
            install.assert_not_called()

    def test_reports_reinstall_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            stamp = setup_monitor.Path(temporary) / '.spain-requirements.sha256'
            stamp.write_text('old-digest')
            with patch.object(setup_monitor, 'FROZEN', False), \
                    patch.object(setup_monitor, 'requirements_stamp', return_value=stamp), \
                    patch.object(setup_monitor, 'requirements_digest', return_value='new-digest'), \
                    patch.object(setup_monitor, 'install_requirements', side_effect=OSError('offline')):
                with self.assertRaisesRegex(RuntimeError, 'Required Python packages'):
                    setup_monitor.ensure_dependencies()

    def test_recreates_venv_when_pip_is_broken(self):
        with patch.object(setup_monitor, 'FROZEN', False), \
                patch.object(setup_monitor, 'VENV', setup_monitor.Path('/test-venv')), \
                patch.object(setup_monitor.sys, 'prefix', '/test-venv'), \
                patch.object(setup_monitor.Path, 'exists', return_value=True), \
                patch.object(setup_monitor.subprocess, 'run', side_effect=[
                    subprocess.CalledProcessError(1, 'pip install --help'), None,
                ]) as run, \
                patch.object(setup_monitor.os, 'execv', side_effect=SystemExit) as execv:
            with self.assertRaises(SystemExit):
                setup_monitor.install_dependencies()

        self.assertEqual(run.call_args_list, [
            call([setup_monitor.sys.executable, '-m', 'pip', 'install', '--help'], check=True,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL),
            call([setup_monitor.sys._base_executable, '-m', 'venv', '--clear', '/test-venv'], check=True),
        ])
        execv.assert_called_once_with(
            setup_monitor.Path('/test-venv/bin/python'),
            ['/test-venv/bin/python', str(setup_monitor.Path(setup_monitor.__file__)), *setup_monitor.sys.argv[1:]],
        )


class LinuxLibraryCheckTest(unittest.TestCase):
    def test_reports_missing_chrome_libraries(self):
        ldd = Mock(returncode=0, stdout='\tlibnss3.so => not found\n\tlibc.so.6 => /lib/libc.so.6\n\tlibgbm.so.1 => not found\n')
        with patch('setup_monitor.subprocess.run', return_value=ldd), \
                patch('setup_monitor.sys.platform', 'linux'), \
                patch('setup_monitor.shutil.which', side_effect=lambda name: '/usr/bin/apt-get' if name == 'apt-get' else None):
            self.assertEqual(setup_monitor.missing_shared_libraries('/chrome'), ['libgbm.so.1', 'libnss3.so'])
            output = io.StringIO()
            with contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
                setup_monitor.report_linux_libraries('/chrome')
            self.assertIn('apt-get install', output.getvalue())

    def test_ignores_non_linux_and_unavailable_ldd(self):
        with patch('setup_monitor.sys.platform', 'darwin'), patch('setup_monitor.subprocess.run') as run:
            setup_monitor.report_linux_libraries('/chrome')
            run.assert_not_called()
        with patch('setup_monitor.subprocess.run', side_effect=FileNotFoundError()):
            self.assertEqual(setup_monitor.missing_shared_libraries('/chrome'), [])


if __name__ == '__main__':
    unittest.main()
