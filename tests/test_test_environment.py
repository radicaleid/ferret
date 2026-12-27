"""The tests' own environment: jobs under test see the system's ordinary tools but never the
host's container runtimes or scheduler commands (lxplus has apptainer in /usr/bin), so stand-ins win."""
import shutil

from helpers import HOST_PATH, HOST_TOOLS_HIDDEN


def test_the_sealed_path_has_the_ordinary_tools():
    for tool in ("bash", "env", "tar", "find"):
        assert shutil.which(tool, path=HOST_PATH), tool


def test_the_sealed_path_hides_the_hosts_runtimes_and_schedulers():
    assert {"apptainer", "singularity", "srun", "sbatch", "qsub", "mpiexec"} <= HOST_TOOLS_HIDDEN
    for tool in HOST_TOOLS_HIDDEN:
        assert shutil.which(tool, path=HOST_PATH) is None, tool
