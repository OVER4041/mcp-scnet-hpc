from pathlib import Path
import unittest

from scnet_mcp.bridge import Bridge
from scnet_mcp.config import BridgeError, Cluster, Settings
from scnet_mcp.direct import execute
from scnet_mcp.transport import Result


class CaptureSSH:
    async def run(self, cluster, script):
        self.script = script
        return Result("out", "err", 7)


class DirectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ssh = CaptureSSH()
        self.bridge = Bridge(Settings(Path.cwd(), Path.cwd(), {"scnet": Cluster("scnet", "test")}), self.ssh)

    async def test_preserves_bash_and_failure_status(self):
        command = 'printf "%s" "$USER" | head -c 10; exit 7'
        result = await execute(self.bridge, command)
        self.assertTrue(self.ssh.script.endswith(command + "\n"))
        self.assertEqual(result.returncode, 7)
        self.assertFalse(self.bridge.settings.allow_remote_commands)

    async def test_invalid_commands_and_paths_never_reach_ssh(self):
        for command in ("", " ", "a\0b", "x" * 8193):
            with self.assertRaises(BridgeError):
                await execute(self.bridge, command)
        with self.assertRaises(BridgeError):
            await execute(self.bridge, "pwd", workdir="../escape")
        with self.assertRaises(BridgeError):
            await execute(self.bridge, "pwd", cluster="missing")
        self.assertFalse(hasattr(self.ssh, "script"))
