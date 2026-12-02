import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"ops"))
from content import activate, compare, resolve, source


class Versions(unittest.TestCase):
    def test_history_diff_and_retention(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); db=root/"git"
            subprocess.run(["git","init","-q",db],check=True)
            def git(*args):
                return subprocess.check_output(["git","-C",db,"-c","user.name=test","-c","user.email=test@example.org",*args],text=True).strip()
            (db/"research").mkdir(); (db/"lean").mkdir()
            for n in ("gaps.json","problems.json"): (db/"research"/n).write_text("{}")
            (db/"research/ROADMAP.md").write_text("Roadmap")
            commits=[]
            for i in range(6):
                (db/"lean/Proof.lean").write_text(f"-- revision {i}\n")
                git("add",".");git("commit","-qm",str(i));c=git("rev-parse","HEAD");commits.append(c)
                git("update-ref","refs/remotes/origin/dev",c);activate(root,db,c,{},4)
            self.assertEqual(len(list((root/"snapshots").iterdir())),4)
            self.assertEqual((root/"current/revision").read_text(),commits[-1])
            self.assertEqual(source(db,commits[0],"lean/Proof.lean"),b"-- revision 0\n")
            self.assertEqual(compare(db,commits[0],"dev")["added"],1)
            self.assertIn("+-- revision 5",compare(db,commits[0],"dev","lean/Proof.lean")["patch"])
            with self.assertRaises(ValueError):source(db,"dev","../secrets")
            with self.assertRaises(ValueError):resolve(db,"HEAD~5")
