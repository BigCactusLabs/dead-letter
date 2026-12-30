"""Regressions for the installed-package probe and its offline conversion guard."""
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import package_probe as probe


class CliProbeTests(unittest.TestCase):
    def test_output_destination_is_explicit_and_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "synthetic.eml"
            fixture.write_text("Subject: a different name\n\n" + probe.BODY)
            def command(args, **kwargs):
                if args[-1] == "--help":
                    return subprocess.CompletedProcess(args, 0, stdout="convert watch")
                self.assertEqual(args[1:4], ["convert", str(fixture), "--output"])
                self.assertEqual(args[4], str(fixture.with_suffix(".md")))
                self.assertTrue(kwargs["check"])
                Path(args[4]).write_text(probe.BODY)
                return subprocess.CompletedProcess(args, 0)
            with patch.object(probe.subprocess, "run", side_effect=command) as run:
                probe.cli_probe(fixture)
            self.assertEqual(run.call_count, 3)

    def test_success_exit_without_output_cannot_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "synthetic.eml"
            with patch.object(probe.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="convert watch")):
                with self.assertRaises(FileNotFoundError):
                    probe.cli_probe(fixture)

    def test_stale_output_cannot_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / "synthetic.eml"
            fixture.with_suffix(".md").write_text(probe.BODY)
            with patch.object(probe.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="convert watch")) as run:
                with self.assertRaisesRegex(RuntimeError, "fresh"):
                    probe.cli_probe(fixture)
            self.assertEqual(run.call_count, 2)

    def test_help_must_not_list_the_removed_analyze_command(self):
        listing = subprocess.CompletedProcess([], 0, stdout="convert watch analyze")
        with patch.object(probe.subprocess, "run", return_value=listing) as run:
            with self.assertRaisesRegex(RuntimeError, "still lists analyze"):
                probe.cli_probe(Path("synthetic.eml"))
        self.assertEqual(run.call_count, 1)


class OfflineConversionProbeTests(unittest.TestCase):
    ENTRY_POINTS = {
        "socket": lambda: socket.socket(),
        "create_connection": lambda: socket.create_connection(("example.invalid", 443)),
        "getaddrinfo": lambda: socket.getaddrinfo("example.invalid", 443),
    }

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = Path(temporary.name) / "synthetic.eml"
        self.fixture.write_text("From: sender@example.invalid\nSubject: Offline\n\n" + probe.BODY + "\n")

    def test_conversion_passes_offline_and_restores_the_socket_module(self):
        names = ("socket", "create_connection", "getaddrinfo")
        before = [getattr(socket, name) for name in names]
        methods = [getattr(socket.socket, name) for name in ("connect", "connect_ex", "sendto")]
        probe.offline_conversion_probe(self.fixture)
        self.assertEqual([getattr(socket, name) for name in names], before)
        self.assertEqual([getattr(socket.socket, name) for name in ("connect", "connect_ex", "sendto")], methods)

    def test_any_socket_entry_point_fails_the_probe(self):
        import dead_letter
        for name, call in self.ENTRY_POINTS.items():
            with self.subTest(name=name), patch.object(dead_letter, "convert_bytes", side_effect=lambda *a, _call=call, **k: _call()):
                with self.assertRaisesRegex(RuntimeError, "attempted network access"):
                    probe.offline_conversion_probe(self.fixture)

    def test_methods_of_an_existing_socket_fail_the_probe(self):
        import dead_letter
        with socket.socket() as existing:
            for name, args in (("connect", (("127.0.0.1", 9),)), ("connect_ex", (("127.0.0.1", 9),)),
                               ("sendto", (b"x", ("127.0.0.1", 9)))):
                def call(*_args, _name=name, _values=args, **_kwargs):
                    return getattr(existing, _name)(*_values)
                with self.subTest(name=name), patch.object(dead_letter, "convert_bytes", side_effect=call):
                    with self.assertRaisesRegex(RuntimeError, "attempted network access"):
                        probe.offline_conversion_probe(self.fixture)

    def test_a_socket_error_swallowed_by_the_conversion_still_fails(self):
        import dead_letter
        real = dead_letter.convert_bytes

        def fetch_then_convert(raw, **kwargs):
            try:
                socket.create_connection(("example.invalid", 443))
            except RuntimeError:
                pass
            return real(raw, **kwargs)

        with patch.object(dead_letter, "convert_bytes", side_effect=fetch_then_convert):
            with self.assertRaisesRegex(RuntimeError, "attempted network access"):
                probe.offline_conversion_probe(self.fixture)

    def test_failed_or_empty_conversion_cannot_pass(self):
        self.fixture.write_bytes(b"")
        with self.assertRaisesRegex(RuntimeError, "offline conversion failed"):
            probe.offline_conversion_probe(self.fixture)
        self.fixture.write_text("Subject: Offline\n\nAnother body\n")
        with self.assertRaisesRegex(RuntimeError, "lost the body"):
            probe.offline_conversion_probe(self.fixture)


if __name__ == "__main__":
    unittest.main()
