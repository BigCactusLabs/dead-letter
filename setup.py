"""Build hook only; all project metadata lives in pyproject.toml.

`skills/dead-letter/SKILL.md` is the single source of the portable Agent Skill.
The MCP server serves it from the installed package, so the wheel gets a copy.
"""
import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist
from setuptools.errors import SetupError

SKILL = "skills/dead-letter/SKILL.md"
SKILL_SOURCE = Path(__file__).resolve().parent / SKILL
PACKAGED_SKILL = "dead_letter/backend/assets/skills/dead-letter/SKILL.md"


def require_skill():
    if not SKILL_SOURCE.is_file():
        raise SetupError(f"cannot build dead-letter: {SKILL} is missing")


class BuildPyWithSkill(build_py):
    def run(self):
        super().run()
        # An editable install reads the skill from the checkout instead.
        if self.editable_mode:
            return
        require_skill()
        target = self._packaged_skill()
        self.mkpath(str(Path(target).parent))
        # Not self.copy_file(): it keeps a stale copy in a reused build directory
        # when that copy is not older than the source.
        shutil.copyfile(SKILL_SOURCE, target)

    def _packaged_skill(self):
        return str(Path(self.build_lib, PACKAGED_SKILL))

    def get_outputs(self, include_bytecode=True):
        outputs = super().get_outputs(include_bytecode)
        # In editable mode the base class already returns the mapping's keys.
        return outputs if self.editable_mode else [*outputs, self._packaged_skill()]

    def get_output_mapping(self):
        return {**super().get_output_mapping(), self._packaged_skill(): SKILL}


class SdistWithSkill(sdist):
    def run(self):
        # MANIFEST.in only warns about a missing file.
        require_skill()
        super().run()


setup(cmdclass={"build_py": BuildPyWithSkill, "sdist": SdistWithSkill})
