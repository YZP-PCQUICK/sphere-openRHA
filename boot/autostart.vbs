Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "E:\YZP\YZP_work\PCQUICK\project\openRHA"
sh.Run """E:\YZP\YZP_work\PCQUICK\project\openRHA\.venv\Scripts\pythonw.exe"" ""E:\YZP\YZP_work\PCQUICK\project\openRHA\boot\launcher.py"" ""--watch"" >> ""E:\YZP\YZP_work\PCQUICK\project\openRHA\data\logs\launcher-stdout.log"" 2>&1", 0, False
