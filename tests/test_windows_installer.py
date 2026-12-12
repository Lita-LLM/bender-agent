"""Установщик Windows: поиск Python и окно install.bat. PowerShell в тестовой среде может не быть, поэтому проверяем текст."""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class WindowsInstallerTest(unittest.TestCase):
    def setUp(self):
        self.ps1 = (ROOT / 'install.ps1').read_text(encoding='utf-8-sig')
        self.bat = (ROOT / 'install.bat').read_text(encoding='utf-8')

    def test_python_search_checks_every_python_on_path(self):
        # Первый python в PATH может быть заглушкой магазина, а рабочий — следующий.
        self.assertIn('Get-Command $name -All', self.ps1)

    def test_store_stub_is_not_skipped_by_path_alone(self):
        # Раньше папка WindowsApps пропускалась целиком, и Python из магазина не находился.
        self.assertNotIn('if ($cmd.Source -like "*WindowsApps*") { continue }', self.ps1)
        self.assertIn('-like "*WindowsApps*")', self.ps1)

    def test_store_candidates_are_tried_last(self):
        self.assertIn('return @(@($all | Where-Object { -not $_.Store }) + @($all | Where-Object { $_.Store }))', self.ps1)

    def test_report_lists_what_was_tried(self):
        self.assertIn('Что проверено при поиске Python', self.ps1)
        self.assertIn('$script:PythonTried', self.ps1)

    def test_batch_keeps_window_open_after_success(self):
        # Раньше при успехе окно закрывалось сразу, и итог не прочитать.
        self.assertIn('pause', self.bat)
        self.assertIn('exit /b %BENDER_RC%', self.bat)


if __name__ == '__main__':
    unittest.main()
