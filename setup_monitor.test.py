import contextlib
import io
import unittest
from unittest.mock import Mock, patch

import setup_monitor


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
